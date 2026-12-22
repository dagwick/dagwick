"""HTTP API served inside the Airflow api-server under ``/dagwick``."""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

from dagwick import __version__, settings, themes
from dagwick.checks._sensors import sensor_task_ids
from dagwick.checks.performance import SLOW_POKE_SECONDS, parse_status
from dagwick.checks.reliability import LONG_RUN_SECONDS
from dagwick.core import (
    STATUS_FILTERS,
    Context,
    dag_has_status,
    only_statuses,
    parse_statuses,
    registered_checks,
    score_dag,
)

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
FLEET_LIMIT = 2000


# What each endpoint reads, as Airflow's DAG sub-permissions (DagAccessEntity names).
# Core Airflow asks for the same ones before it shows this data: CODE for DAG source,
# VERSION for DAG versions, RUN and TASK_INSTANCE for runs and their task instances.
NEEDS = {
    "score": ("CODE", "TASK_INSTANCE"),  # checks read the source; sensor checks read TIs
    "history": ("CODE", "VERSION"),  # scores each stored version from its source
    "health": ("RUN", "TASK_INSTANCE"),
    "reliability": ("RUN", "TASK_INSTANCE"),  # same data as health, per try (#167)
    "fleet": ("CODE", "RUN", "TASK_INSTANCE"),  # scores and run health for every DAG
}


def _require_dag_read(*entities: str, dag: bool = True) -> list[Any]:
    """Reuse Airflow's own DAG permission checks (same rules as the REST API).

    ``dag`` asks for read access to the DAG itself; each name in ``entities`` adds the
    DAG sub-permission core Airflow requires for that data (for example "DAG Code" with
    the FAB auth manager). A name this Airflow version doesn't know is skipped.
    """
    from airflow.api_fastapi.auth.managers.models.resource_details import DagAccessEntity
    from airflow.api_fastapi.core_api.security import requires_access_dag

    checks = [requires_access_dag(method="GET")] if dag else []
    for name in entities:
        entity = DagAccessEntity.__members__.get(name)
        if entity is not None:
            checks.append(requires_access_dag(method="GET", access_entity=entity))
    return [Depends(check) for check in checks]


def _require_login() -> Any:
    from airflow.api_fastapi.core_api.security import requires_authenticated

    return Depends(requires_authenticated())


def _user() -> Any:
    """Airflow's own user resolver: Bearer header, OAuth token, or the UI cookie."""
    from airflow.api_fastapi.core_api.security import get_user

    return Depends(get_user)


MISSING = object()  # nothing remembered yet (None already means "sensors not known")


class _ScoreCache:
    """Scores keyed by (dag_id, dag_hash): a DAG is re-scored only when its code changes."""

    def __init__(self, max_entries: int = 5000) -> None:
        self._data: dict[str, tuple[str, dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._max = max_entries
        # dag_id -> (dag_hash, sensor task ids, version facts): a version's sensors,
        # task graph and schedule never change, so a cache lookup does not need to
        # load the DAG just to find them. The fleet page reads the facts (#176).
        self._sensors: dict[str, tuple[str, tuple[str, ...] | None, Any]] = {}

    def get(self, dag_id: str, dag_hash: str) -> dict[str, Any] | None:
        with self._lock:
            hit = self._data.get(dag_id)
        return hit[1] if hit and hit[0] == dag_hash else None

    def put(self, dag_id: str, dag_hash: str, report: dict[str, Any]) -> None:
        with self._lock:
            if dag_id not in self._data and len(self._data) >= self._max:
                self._data.pop(next(iter(self._data)))
            self._data[dag_id] = (dag_hash, report)

    def sensors(self, dag_id: str, dag_hash: str) -> tuple[str, ...] | object | None:
        """The sensor task ids remembered for this version, or ``MISSING``."""
        with self._lock:
            hit = self._sensors.get(dag_id)
        return hit[1] if hit and hit[0] == dag_hash else MISSING

    def put_sensors(
        self, dag_id: str, dag_hash: str, sensors: tuple[str, ...] | None, facts: Any = None
    ) -> None:
        with self._lock:
            if dag_id not in self._sensors and len(self._sensors) >= self._max:
                self._sensors.pop(next(iter(self._sensors)))
            self._sensors[dag_id] = (dag_hash, sensors, facts)

    def facts(self, dag_id: str) -> Any:
        """The ``reliability.VersionFacts`` of the DAG's version scored last, or None."""
        with self._lock:
            hit = self._sensors.get(dag_id)
        return hit[2] if hit else None


_cache = _ScoreCache()


def _dags_per_file(filelocs: list[str] | None = None) -> dict[str, int]:
    """How many active DAGs each file defines (one grouped query)."""
    from airflow.models.dag import DagModel
    from airflow.utils.session import create_session
    from sqlalchemy import func, select

    query = select(DagModel.fileloc, func.count()).where(DagModel.is_stale.is_(False))
    if filelocs is not None:
        query = query.where(DagModel.fileloc.in_(filelocs))
    with create_session() as session:
        return dict(session.execute(query.group_by(DagModel.fileloc)).all())


FileFacts = tuple[str | None, float | None]


def _file_facts(dag_ids: list[str]) -> dict[str, FileFacts]:
    from airflow.models.dag import DagModel
    from airflow.models.dagcode import DagCode
    from airflow.utils.session import create_session
    from sqlalchemy import select

    facts: dict[str, FileFacts] = {}
    try:
        with create_session() as session:
            parse_seconds = dict(
                session.execute(
                    select(DagModel.dag_id, DagModel.last_parse_duration).where(
                        DagModel.dag_id.in_(dag_ids)
                    )
                ).all()
            )
            # Ordered oldest first, so the newest row for a DAG wins.
            hashes: dict[str, str] = dict(
                session.execute(
                    select(DagCode.dag_id, DagCode.source_code_hash)
                    .where(DagCode.dag_id.in_(dag_ids))
                    .order_by(DagCode.last_updated)
                ).all()
            )
    except Exception:
        log.exception("dagwick: could not read source hashes and parse times")
        return {}
    for dag_id in dag_ids:
        facts[dag_id] = (hashes.get(dag_id), parse_seconds.get(dag_id))
    return facts


def _source(dag_id: str) -> str | None:
    from airflow.models.dagcode import DagCode

    try:
        return DagCode.code(dag_id)
    except Exception:
        log.exception("dagwick: could not read the source of DAG %s", dag_id)
        return None


SENSOR_WINDOW_DAYS = 30
SensorRuns = dict[str, tuple[float | None, bool]]


def _sensor_runs(dag_id: str, task_ids: tuple[str, ...]) -> SensorRuns:
    import statistics
    from datetime import datetime, timedelta, timezone

    from airflow.models.taskinstance import TaskInstance
    from airflow.models.taskreschedule import TaskReschedule
    from airflow.utils.session import create_session
    from sqlalchemy import select

    if not task_ids:
        return {}
    since = datetime.now(timezone.utc) - timedelta(days=SENSOR_WINDOW_DAYS)
    durations: dict[str, list[float]] = {}
    try:
        with create_session() as session:
            for task_id, duration in session.execute(
                select(TaskInstance.task_id, TaskInstance.duration).where(
                    TaskInstance.dag_id == dag_id,
                    TaskInstance.task_id.in_(task_ids),
                    TaskInstance.state == "success",
                    TaskInstance.end_date >= since,
                )
            ).all():
                if duration is not None:
                    durations.setdefault(task_id, []).append(float(duration))
            rescheduled = set(
                session.scalars(
                    select(TaskInstance.task_id)
                    .join(TaskReschedule, TaskReschedule.ti_id == TaskInstance.id)
                    .where(TaskInstance.dag_id == dag_id, TaskInstance.task_id.in_(task_ids))
                    .distinct()
                ).all()
            )
    except Exception:
        log.exception("dagwick: could not read sensor history for DAG %s", dag_id)
        return {}
    return {
        t: (statistics.median(durations[t]) if t in durations else None, t in rescheduled)
        for t in task_ids
    }


def _fleet_sensor_runs(sensors: dict[str, tuple[str, ...]]) -> dict[str, SensorRuns]:
    """:func:`_sensor_runs` for many DAGs in two queries; {} when they cannot be read,
    so each DAG then reads its own."""
    import statistics
    from datetime import datetime, timedelta, timezone

    from airflow.models.taskinstance import TaskInstance
    from airflow.models.taskreschedule import TaskReschedule
    from airflow.utils.session import create_session
    from sqlalchemy import select

    wanted = {(dag_id, t) for dag_id, task_ids in sensors.items() for t in task_ids}
    if not wanted:
        return {}
    dag_ids = sorted(sensors)
    task_ids = sorted({t for _, t in wanted})
    since = datetime.now(timezone.utc) - timedelta(days=SENSOR_WINDOW_DAYS)
    durations: dict[tuple[str, str], list[float]] = {}
    try:
        with create_session() as session:
            for dag_id, task_id, duration in session.execute(
                select(TaskInstance.dag_id, TaskInstance.task_id, TaskInstance.duration).where(
                    TaskInstance.dag_id.in_(dag_ids),
                    TaskInstance.task_id.in_(task_ids),
                    TaskInstance.state == "success",
                    TaskInstance.end_date >= since,
                )
            ).all():
                if duration is not None and (dag_id, task_id) in wanted:
                    durations.setdefault((dag_id, task_id), []).append(float(duration))
            rescheduled = set(
                session.execute(
                    select(TaskInstance.dag_id, TaskInstance.task_id)
                    .join(TaskReschedule, TaskReschedule.ti_id == TaskInstance.id)
                    .where(TaskInstance.dag_id.in_(dag_ids), TaskInstance.task_id.in_(task_ids))
                    .distinct()
                ).all()
            )
        return {
            dag_id: {
                t: (
                    statistics.median(durations[(dag_id, t)]) if (dag_id, t) in durations else None,
                    (dag_id, t) in rescheduled,
                )
                for t in task_ids
            }
            for dag_id, task_ids in sensors.items()
        }
    except Exception:
        log.exception("dagwick: could not read sensor history for the fleet")
        return {}


def _default_deferrable() -> bool:
    from airflow.configuration import conf

    try:
        return conf.getboolean("operators", "default_deferrable", fallback=False)
    except Exception:
        return False


def _sensor_band(runs: SensorRuns) -> str:
    return ",".join(
        f"{t}:{int(r)}{'-' if w is None else int(w >= SLOW_POKE_SECONDS)}"
        for t, (w, r) in sorted(runs.items())
    )


def _version_facts(dag_id: str, data: Any) -> Any:
    """A version's task graph and schedule for the fleet page (#176); None when they
    cannot be read, so a DAG the fleet can't read never breaks its score."""
    from dagwick.reliability import version_facts

    try:
        return version_facts(data)
    except Exception:
        log.debug("dagwick: could not read the schedule and tasks of %s", dag_id, exc_info=True)
        return None


def _typical_runs(dag_ids: list[str]) -> dict[str, float]:
    """dag_id -> median seconds of its recent successful runs; {} when unknown."""
    from dagwick.health import typical_run_seconds

    try:
        return typical_run_seconds(dag_ids)
    except Exception:
        log.exception("dagwick: could not read run times")
        return {}


def _run_band(seconds: float | None) -> str:
    """The part of the cache key that run times change: long, short or unknown."""
    return "-" if seconds is None else str(int(seconds >= LONG_RUN_SECONDS))


def _latest_dag_hash(dag_id: str) -> str | None:
    """The hash of the DAG's latest serialized version, read without its data blob.

    None when the DAG has no serialized version or the lookup fails; the caller then
    falls back to loading the full row.
    """
    from airflow.models.dag_version import DagVersion
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.utils.session import create_session
    from sqlalchemy import select

    try:
        with create_session() as session:
            return session.scalar(
                select(SerializedDagModel.dag_hash)
                .join(DagVersion, SerializedDagModel.dag_version_id == DagVersion.id)
                .where(SerializedDagModel.dag_id == dag_id)
                .order_by(DagVersion.version_number.desc())
                .limit(1)
            )
    except Exception:
        log.debug("dagwick: could not read the DAG hash of %s", dag_id, exc_info=True)
        return None


def _latest_dag_hashes(dag_ids: list[str]) -> dict[str, str]:
    """:func:`_latest_dag_hash` for many DAGs in one query; a DAG left out (or {} when
    the query fails) is looked up on its own."""
    from airflow.models.dag_version import DagVersion
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.utils.session import create_session
    from sqlalchemy import and_, func, select

    if not dag_ids:
        return {}
    newest = (
        select(DagVersion.dag_id, func.max(DagVersion.version_number).label("number"))
        .join(SerializedDagModel, SerializedDagModel.dag_version_id == DagVersion.id)
        .where(DagVersion.dag_id.in_(dag_ids))
        .group_by(DagVersion.dag_id)
        .subquery()
    )
    try:
        with create_session() as session:
            rows = session.execute(
                select(SerializedDagModel.dag_id, SerializedDagModel.dag_hash)
                .join(DagVersion, SerializedDagModel.dag_version_id == DagVersion.id)
                .join(
                    newest,
                    and_(
                        DagVersion.dag_id == newest.c.dag_id,
                        DagVersion.version_number == newest.c.number,
                    ),
                )
            ).all()
        return {dag_id: dag_hash for dag_id, dag_hash in rows if dag_hash}
    except Exception:
        log.debug("dagwick: could not read the DAG hashes of the fleet", exc_info=True)
        return {}


@dataclass
class _FleetReads:
    """What the fleet page reads once for all its DAGs instead of once per DAG."""

    hashes: dict[str, str]
    sensor_runs: dict[str, SensorRuns]  # for the sensors cached for each DAG's hash
    default_deferrable: bool
    scoring: Any
    sources: dict[str, str] = field(default_factory=dict)  # source hash -> source


def _score_by_id(
    dag_id: str,
    dags_in_file: int | None = None,
    facts: FileFacts | None = None,
    run_seconds: float | object | None = MISSING,
    reads: _FleetReads | None = None,
) -> dict[str, Any] | None:
    from airflow.models.serialized_dag import SerializedDagModel

    # Build the cache key from cheap lookups first. Loading and deserializing the DAG
    # is the expensive part, and the fleet page would otherwise pay it for every DAG
    # on every request, even when every score is already cached.
    sdm = None
    if dags_in_file is None:
        dag_hash = None
    elif reads is not None and dag_id in reads.hashes:
        dag_hash = reads.hashes[dag_id]
    else:
        dag_hash = _latest_dag_hash(dag_id)
    sensors = _cache.sensors(dag_id, dag_hash) if dag_hash else MISSING
    if sensors is MISSING:
        sdm = SerializedDagModel.get(dag_id)
        if sdm is None:
            return None
        dag_hash = sdm.dag_hash
        data = getattr(sdm, "data", None)
        sensors = sensor_task_ids(data)
        _cache.put_sensors(dag_id, dag_hash, sensors, _version_facts(dag_id, data))
    if dags_in_file is None and sdm is not None and getattr(sdm.dag, "fileloc", None):
        dags_in_file = _dags_per_file([sdm.dag.fileloc]).get(sdm.dag.fileloc)
    if facts is None:
        facts = _file_facts([dag_id]).get(dag_id, (None, None))
    source_hash, parse_seconds = facts
    parse_band = parse_status(parse_seconds).value
    if reads is not None and sdm is None and dag_id in reads.sensor_runs:
        sensor_runs = reads.sensor_runs[dag_id]  # read for the sensors cached for dag_hash
    else:
        sensor_runs = _sensor_runs(dag_id, sensors) if sensors else {}
    if run_seconds is MISSING:
        run_seconds = _typical_runs([dag_id]).get(dag_id)
    if reads is not None:
        default_deferrable, scoring = reads.default_deferrable, reads.scoring
    else:
        default_deferrable, scoring = _default_deferrable(), settings.scoring()

    def cache_key() -> str:
        return (
            f"{dag_hash}:{dags_in_file}:{source_hash}:{parse_band}:"
            f"{_sensor_band(sensor_runs)}:{_run_band(run_seconds)}:{int(default_deferrable)}:"
            f"{scoring.key}"
        )

    key = cache_key()
    cached = _cache.get(dag_id, key)
    if cached is not None:
        return cached
    if sdm is None or sdm.dag_hash != dag_hash:
        sdm = SerializedDagModel.get(dag_id)
        if sdm is None:
            return None
        if sdm.dag_hash != dag_hash:
            # A new version landed between the two reads. Its sensors may differ, so
            # read them from the version that is scored; caching the new hash with the
            # old version's sensors would keep a wrong score until the code changes again.
            dag_hash = sdm.dag_hash
            data = getattr(sdm, "data", None)
            sensors = sensor_task_ids(data)
            _cache.put_sensors(dag_id, dag_hash, sensors, _version_facts(dag_id, data))
            sensor_runs = _sensor_runs(dag_id, sensors) if sensors else {}
            key = cache_key()
            cached = _cache.get(dag_id, key)
            if cached is not None:
                return cached
    source = None
    if source_hash:
        source = reads.sources.get(source_hash) if reads is not None else None
        if source is None:
            source = _source(dag_id)
            if reads is not None and source is not None:
                reads.sources[source_hash] = source  # the file's other DAGs share it
    context = Context(
        dags_in_file=dags_in_file,
        source=source,
        parse_seconds=parse_seconds,
        sensor_tasks=sensors,
        sensor_runs=sensor_runs,
        default_deferrable=default_deferrable,
        typical_run_seconds=run_seconds,
    )
    report = score_dag(sdm.dag, context, scoring)
    _cache.put(dag_id, key, report)
    return report


def _dag_exists(dag_id: str) -> bool:
    from airflow.models.serialized_dag import SerializedDagModel

    return SerializedDagModel.has_dag(dag_id)


NOT_FOUND = "DAG not found or not parsed yet."


def _server_error(what: str, exc: BaseException) -> HTTPException:
    ref = uuid.uuid4().hex[:12]
    log.error("dagwick: %s (ref %s)", what, ref, exc_info=exc)
    return HTTPException(status_code=500, detail=f"Something went wrong (ref {ref}).")


app = FastAPI(title="Dagwick", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)


# Allowlist of the files the UI loads: URL name -> (fixed path, media type).
# The path is never built from the request, only looked up here.
STATIC_FILES: dict[str, tuple[Path, str]] = {
    "dagwick.js": (STATIC_DIR / "dagwick.js", "application/javascript"),
    "icon.svg": (STATIC_DIR / "icon.svg", "image/svg+xml"),
    "icon-dark.svg": (STATIC_DIR / "icon-dark.svg", "image/svg+xml"),
}


@app.get("/static/{name}", include_in_schema=False)
def static(name: str) -> FileResponse:
    entry = STATIC_FILES.get(name)
    if entry is None:
        raise HTTPException(status_code=404)
    path, media_type = entry
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})


@app.get("/api/health", dependencies=_require_dag_read(*NEEDS["health"]))
def health(dag_id: str = Query(..., min_length=1, max_length=250)) -> dict[str, Any]:
    from dagwick.health import dag_health

    try:
        found = _dag_exists(dag_id)
        result = dag_health(dag_id) if found else None
    except Exception as exc:
        raise _server_error(f"failed to read run health for DAG {dag_id}", exc) from None
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return result


@app.get("/api/reliability", dependencies=_require_dag_read(*NEEDS["reliability"]))
def reliability(dag_id: str = Query(..., min_length=1, max_length=250)) -> dict[str, Any]:
    from dagwick.reliability import fetch_reliability

    try:
        found = _dag_exists(dag_id)
        result = fetch_reliability(dag_id) if found else None
    except Exception as exc:
        raise _server_error(f"failed to read run reliability for DAG {dag_id}", exc) from None
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return result


def _fleet_tags(dag_ids: list[str]) -> dict[str, list[str]]:
    """Every DAG's tags in one query; empty when they cannot be read."""
    from airflow.models.dag import DagTag
    from airflow.utils.session import create_session
    from sqlalchemy import select

    tags: dict[str, list[str]] = {}
    try:
        with create_session() as session:
            for dag_id, name in session.execute(
                select(DagTag.dag_id, DagTag.name).where(DagTag.dag_id.in_(dag_ids))
            ).all():
                tags.setdefault(dag_id, []).append(name)
    except Exception:
        log.exception("dagwick: could not read DAG tags for the fleet")
        return {}
    return tags


FACTS_BATCH = 100  # serialized DAGs held in memory at once while reading their facts


def _load_missing_facts(dag_ids: list[str]) -> None:
    """Cache the version facts of the DAGs this process hasn't scored in their latest
    version. Scoring caches them, but another worker may have scored the fleet: without
    them a DAG would never be stale and its time lost would be unknown."""
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.utils.session import create_session
    from sqlalchemy import select

    hashes = _latest_dag_hashes(dag_ids)
    missing = [d for d, dag_hash in hashes.items() if _cache.sensors(d, dag_hash) is MISSING]
    sdm = SerializedDagModel
    for i in range(0, len(missing), FACTS_BATCH):
        batch = missing[i : i + FACTS_BATCH]
        with create_session() as session:
            for row in session.scalars(
                select(sdm).where(
                    sdm.dag_id.in_(batch), sdm.dag_hash.in_({hashes[d] for d in batch})
                )
            ):
                if row.dag_hash == hashes[row.dag_id]:
                    data = row.data
                    facts = _version_facts(row.dag_id, data)
                    _cache.put_sensors(row.dag_id, row.dag_hash, sensor_task_ids(data), facts)


def _read_fleet_reliability(dag_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Every DAG's reliability level and time lost (#176), from the version facts cached."""
    from dagwick.reliability import fleet_reliability

    return fleet_reliability(
        dag_ids,
        {dag_id: _cache.facts(dag_id) for dag_id in dag_ids},
        settings=settings.reliability(),
        cache_seconds=settings.reliability_cache_seconds(),
    )


def _fleet_reliability(dag_ids: list[str]) -> dict[str, dict[str, Any]]:
    """The same, empty when it cannot be read, so the rest of the fleet still works."""
    try:
        return _read_fleet_reliability(dag_ids)
    except Exception:
        log.exception("dagwick: could not read run reliability for the fleet")
        return {}


def _fleet_health(dag_ids: list[str]) -> dict[str, dict[str, Any]]:
    from dagwick.health import fleet_success

    try:
        return fleet_success(dag_ids)
    except Exception:
        log.exception("dagwick: could not read run health for the fleet")
        return {}


@app.get("/api/history", dependencies=_require_dag_read(*NEEDS["history"]))
def history(dag_id: str = Query(..., min_length=1, max_length=250)) -> dict[str, Any]:
    from dagwick.history import dag_history

    try:
        found = _dag_exists(dag_id)
        result = dag_history(dag_id) if found else None
    except Exception as exc:
        raise _server_error(f"failed to read score history for DAG {dag_id}", exc) from None
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return result


STATUS_HELP = (
    f"Only checks with one of these statuses: {', '.join(STATUS_FILTERS)}. Repeat the "
    "parameter or separate them with commas. ack_expired is a check whose ack has ended."
)
StatusFilter = Annotated[list[str] | None, Query(description=STATUS_HELP)]
BAD_STATUS = f"Unknown status. Use one or more of: {', '.join(STATUS_FILTERS)}."


def _statuses(status: list[str] | None) -> frozenset[str]:
    """The ``status`` query parameter, read; 422 naming the statuses it accepts."""
    try:
        if status and len(status) > len(STATUS_FILTERS):
            raise ValueError("too many status values")
        return parse_statuses(status)
    except ValueError:
        raise HTTPException(status_code=422, detail=BAD_STATUS) from None


@app.get("/api/score", dependencies=_require_dag_read(*NEEDS["score"]))
def score(
    dag_id: str = Query(..., min_length=1, max_length=250), status: StatusFilter = None
) -> dict[str, Any]:
    """A DAG's score and checks. ``status`` keeps only the checks with those statuses
    (for example ``ack,ack_expired``); the score and counts are unchanged."""
    wanted = _statuses(status)
    try:
        report = _score_by_id(dag_id)
    except Exception as exc:
        raise _server_error(f"failed to score DAG {dag_id}", exc) from None
    if report is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return only_statuses(report, wanted)


def fleet_entry(
    dag_id: str,
    is_paused: bool,
    owners: str,
    report: dict[str, Any],
    health: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    reliability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compact per-DAG summary for the fleet page; issues sorted worst first.
    ``reliability`` is left out when it couldn't be read."""
    issues = [
        {
            "id": c["id"],
            "title": c["title"],
            "status": c["status"],
            "gain": round(c["weight"] - c["points"], 1),
        }
        for c in report["checks"]
        if c["status"] in ("fail", "warn")
    ]
    issues.sort(key=lambda i: (i["status"] != "fail", -i["gain"]))
    entry = {
        "dag_id": dag_id,
        "score": report["score"],
        "grade": report["grade"],
        "counts": report["counts"],
        "expired_acks": report.get("expired_acks", 0),
        "is_paused": bool(is_paused),
        "owners": owners or "",
        "tags": sorted(tags or []),
        "issues": issues,
        "health": health or {"runs": 0, "success_rate": None},
    }
    if reliability is not None:
        entry["reliability"] = reliability
    return entry


def _fleet_reads(dag_ids: list[str]) -> _FleetReads:
    hashes = _latest_dag_hashes(dag_ids)
    sensors = {}
    for dag_id, dag_hash in hashes.items():
        cached = _cache.sensors(dag_id, dag_hash)
        if cached is not MISSING and cached:
            sensors[dag_id] = cached
    return _FleetReads(
        hashes=hashes,
        sensor_runs=_fleet_sensor_runs(sensors),
        default_deferrable=_default_deferrable(),
        scoring=settings.scoring(),
    )


def _fleet_dags(user: Any) -> list[Any]:
    """(dag_id, is_paused, owners, fileloc) of the active DAGs the user may read, by id."""
    from airflow.api_fastapi.app import get_auth_manager
    from airflow.models.dag import DagModel
    from airflow.utils.session import create_session
    from sqlalchemy import select

    allowed = get_auth_manager().get_authorized_dag_ids(user=user, method="GET")
    with create_session() as session:
        return session.execute(
            select(DagModel.dag_id, DagModel.is_paused, DagModel.owners, DagModel.fileloc)
            .where(DagModel.is_stale.is_(False), DagModel.dag_id.in_(allowed))
            .order_by(DagModel.dag_id)
            .limit(FLEET_LIMIT)
        ).all()


# Like Airflow's own DAG list: the sub-permissions are checked once for the page, and
# get_authorized_dag_ids (in _fleet_dags) narrows the list to the DAGs this user may read.
@app.get("/api/fleet", dependencies=_require_dag_read(*NEEDS["fleet"], dag=False))
def fleet(
    user: Annotated[Any, _user()],
    status: StatusFilter = None,
    with_reliability: Annotated[bool, Query(alias="reliability")] = True,
) -> dict[str, Any]:
    """Scores for every active DAG the current user may read.

    ``status`` keeps only the DAGs with at least one check of those statuses (for
    example ``ack`` for the DAGs that acknowledge a check). ``reliability=false`` leaves
    out each DAG's run reliability, the slowest part: the fleet page reads it from
    ``/api/fleet/reliability``, so the scores don't wait for it.
    """
    wanted = _statuses(status)

    try:
        rows = _fleet_dags(user)
        per_file = _dags_per_file()
        dag_ids = [row[0] for row in rows]
        facts = _file_facts(dag_ids)
        health = _fleet_health(dag_ids)
        tags = _fleet_tags(dag_ids)
        runs = _typical_runs(dag_ids)
        reads = _fleet_reads(dag_ids)
        scored = []
        for dag_id, is_paused, owners, fileloc in rows:
            report = _score_by_id(
                dag_id,
                per_file.get(fileloc),
                facts.get(dag_id, (None, None)),
                runs.get(dag_id),
                reads,
            )
            if report is not None:
                scored.append((dag_id, is_paused, owners, report))
        dags = [
            fleet_entry(
                dag_id,
                is_paused,
                owners,
                report,
                health.get(dag_id),
                tags.get(dag_id),
            )
            for dag_id, is_paused, owners, report in scored
        ]
        if wanted:
            dags = [d for d in dags if dag_has_status(d, wanted)]
        if with_reliability:  # after scoring: each DAG's version facts are cached by then
            found = _fleet_reliability([d["dag_id"] for d in dags])
            for d in dags:
                if d["dag_id"] in found:
                    d["reliability"] = found[d["dag_id"]]
    except Exception as exc:
        raise _server_error("failed to build fleet view", exc) from None
    return {"dags": dags, "truncated": len(rows) >= FLEET_LIMIT}


# The same permissions as the fleet, and the same DAGs.
@app.get("/api/fleet/reliability", dependencies=_require_dag_read(*NEEDS["fleet"], dag=False))
def fleet_run_reliability(user: Annotated[Any, _user()]) -> dict[str, Any]:
    """``dags``: dag_id -> its ``reliability`` in ``/api/fleet``, for the same DAGs."""
    try:
        dag_ids = [row[0] for row in _fleet_dags(user)]
        _load_missing_facts(dag_ids)
        return {"dags": _read_fleet_reliability(dag_ids)}
    except Exception as exc:
        raise _server_error("failed to read the fleet's run reliability", exc) from None


@app.get("/api/config", dependencies=[_require_login()])
def config() -> dict[str, Any]:
    """Non-secret UI settings."""
    return {
        "seasonal_moods": settings.seasonal_moods(),
        "grades": dict(settings.scoring().grades),
    }


@app.get("/api/themes", dependencies=[_require_login()])
def list_themes() -> list[dict[str, Any]]:
    """Seasonal themes, their dates, and which are in season today (server date)."""
    today = date.today()
    return [t.info(today) for t in themes.THEMES]


@app.get("/api/themes/{theme_id}/css", dependencies=[_require_login()])
def theme_stylesheets(theme_id: str) -> dict[str, str]:
    """A theme as stylesheets, so the Themes page can apply or remove it without a reload."""
    if theme_id not in themes.BY_ID:
        raise HTTPException(status_code=404, detail="Unknown theme")
    return themes.theme_sheets(theme_id)


@app.get("/api/checks", dependencies=[_require_login()])
def checks() -> list[dict[str, Any]]:
    scoring = settings.scoring()
    return [
        {
            "id": c.id,
            "title": c.title,
            "category": c.category.value,
            "weight": scoring.weights.get(c.id, c.weight),
            "default_weight": c.weight,
            "enabled": c.id not in scoring.disabled,
            "fix": c.fix,
            "acknowledgeable": c.acknowledgeable,
            "ack_hint": c.ack_hint,
            "pack": c.pack,
            "why": c.why,
        }
        for c in registered_checks()
    ]


@app.exception_handler(Exception)
async def _unhandled(_request: Any, exc: Exception) -> JSONResponse:
    ref = uuid.uuid4().hex[:12]
    log.error("dagwick: unhandled error (ref %s)", ref, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": f"Internal error (ref {ref})."})
