"""Machine-readable output for ``dagwick check``: GitHub Actions annotations and SARIF.

Standard library only. Each problem is a :class:`dagwick.lint.Diagnostic`, so it
points at the same file, line and column as the text output, and ``# noqa``
comments silence it here too.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dagwick import __version__
from dagwick.lint import Diagnostic, Locator, diagnostics, selected

LEVEL = {"fail": "error", "warn": "warning"}
HINT = {"safe": " [dagwick fix]", "unsafe": " [dagwick fix --unsafe-fixes]"}

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
INFORMATION_URI = "https://github.com/dagwick/dagwick"
CHECK_REFERENCE = "https://github.com/dagwick/dagwick/blob/main/docs/checks.md#"
IMPORT_ERROR = "import_error"
# What a static run (dagwick check --static) adds to annotation titles and SARIF runs.
STATIC_TITLE = ", static mode"
STATIC_NOTE = (
    "dagwick check --static read the DAG files without importing them: checks the "
    "source can't answer were skipped, so a static grade is not a full one."
)


@dataclass(frozen=True)
class Problem:
    """One diagnostic with the check result it comes from."""

    diagnostic: Diagnostic
    check: dict[str, Any]

    @property
    def level(self) -> str:
        return LEVEL[self.check["status"]]

    @property
    def text(self) -> str:
        d = self.diagnostic
        lines = [f"{d.dag_id}: {d.message}"]
        if self.check.get("fix"):
            lines.append(f"Fix: {self.check['fix']}{HINT.get(d.fix, '')}")
        return "\n".join(lines)


def locators(reports: Sequence[dict[str, Any]]) -> dict[str, Locator]:
    """A :class:`Locator` for each DAG file in ``reports`` (read, never run)."""
    found: dict[str, Locator] = {}
    for report in reports:
        path = report.get("file", "")
        if path not in found:
            try:
                source: str | None = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                source = None
            found[path] = Locator(source)
    return found


def problems(
    reports: Sequence[dict[str, Any]], locs: dict[str, Locator], fixable: dict[str, str]
) -> list[Problem]:
    """Every failed or warning check as diagnostics, minus ``# noqa`` lines, sorted."""
    checks = {(r["dag_id"], c["id"]): c for r in reports for c in r["checks"]}
    found: list[Diagnostic] = []
    for report in reports:
        loc = locs.get(report.get("file", "")) or Locator(None)
        found.extend(diagnostics(report, loc, fixable))
    return [Problem(d, checks[d.dag_id, d.check_id]) for d in selected(found, locators=locs)]


def relative_path(file: str, root: Path) -> str | None:
    """``file`` relative to ``root`` with forward slashes, or None when it is outside."""
    try:
        rel = Path(os.path.abspath(file)).relative_to(os.path.abspath(root))
    except ValueError:
        return None
    return rel.as_posix()


def _import_error_message(error: str) -> str:
    return error.strip().splitlines()[-1] if error.strip() else "import error"


# GitHub Actions workflow commands ------------------------------------------------


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def _command(level: str, props: dict[str, str | int], text: str) -> str:
    joined = ",".join(f"{k}={_escape_property(str(v))}" for k, v in props.items())
    return f"::{level} {joined}::{_escape_data(text)}"


def github(
    found: Sequence[Problem], errors: dict[str, str], root: Path, *, static: bool = False
) -> str:
    """One workflow command per problem, so it shows inline on the pull request.

    With ``static``, each title says the problem was found in static mode.
    """
    mode = STATIC_TITLE if static else ""
    out = []
    for file, error in sorted(errors.items()):
        props: dict[str, str | int] = {"file": relative_path(file, root) or file}
        props["title"] = f"Dagwick: import error{mode}"
        out.append(_command("error", props, _import_error_message(error)))
    for p in found:
        d = p.diagnostic
        props = {"file": relative_path(d.path, root) or d.path, "line": d.line, "col": d.col}
        props["title"] = f"Dagwick {d.code} ({d.check_id}){mode}"
        out.append(_command(p.level, props, p.text))
    return "".join(line + "\n" for line in out)


def github_notice(title: str, text: str) -> str:
    """A notice in the run's summary, about no file in particular."""
    return _command("notice", {"title": title}, text) + "\n"


# SARIF 2.1.0 ----------------------------------------------------------------------


def _location(file: str, root: Path, line: int | None = None, col: int | None = None) -> dict:
    rel = relative_path(file, root)
    artifact = (
        {"uri": rel, "uriBaseId": "%SRCROOT%"} if rel is not None else {"uri": Path(file).as_uri()}
    )
    physical: dict[str, Any] = {"artifactLocation": artifact}
    if line is not None:
        physical["region"] = {"startLine": line, "startColumn": col or 1}
    return {"physicalLocation": physical}


def _rule(check: dict[str, Any], specs: dict[str, Any]) -> dict[str, Any]:
    check_id = check["id"]
    rule: dict[str, Any] = {
        "id": check.get("code") or check_id,
        "name": check_id,
        "shortDescription": {"text": check["title"]},
    }
    spec = specs.get(check_id)
    if spec is None:
        return rule
    if spec.why:
        rule["fullDescription"] = {"text": spec.why}
    if spec.fix:
        rule["help"] = {"text": spec.fix}
    if spec.pack == "dagwick":
        rule["helpUri"] = CHECK_REFERENCE + check_id
    rule["properties"] = {"category": spec.category.value, "pack": spec.pack}
    return rule


def sarif(
    reports: Sequence[dict[str, Any]],
    found: Sequence[Problem],
    errors: dict[str, str],
    root: Path,
    specs: dict[str, Any],
    *,
    static: bool = False,
) -> dict[str, Any]:
    """A SARIF 2.1.0 log that github/codeql-action/upload-sarif accepts.

    With ``static``, the run's properties say it was a static run; rule ids and
    fingerprints are the same as in a full run.
    """
    rules_by_id: dict[str, dict[str, Any]] = {}
    for report in reports:
        for check in report["checks"]:
            rule = _rule(check, specs)
            rules_by_id.setdefault(rule["id"], rule)
    if errors:
        rules_by_id[IMPORT_ERROR] = {
            "id": IMPORT_ERROR,
            "name": IMPORT_ERROR,
            "shortDescription": {"text": "DAG file loads without errors"},
            "help": {"text": "Fix the error so Airflow can load the file and check its DAGs."},
        }
    rule_ids = sorted(rules_by_id)
    index = {rule_id: i for i, rule_id in enumerate(rule_ids)}

    results = []
    for file, error in sorted(errors.items()):
        results.append(
            {
                "ruleId": IMPORT_ERROR,
                "ruleIndex": index[IMPORT_ERROR],
                "level": "error",
                "message": {"text": _import_error_message(error)},
                "locations": [_location(file, root)],
            }
        )
    seen: dict[str, int] = {}
    for p in found:
        d = p.diagnostic
        # Built from what the problem is about, not the message, which can hold measured
        # values ("takes 31.2 s to parse") or line numbers. A changed fingerprint makes
        # code scanning close the alert and open a new one, losing its history.
        fingerprint = f"{d.dag_id}/{d.code}/{d.subject}"
        seen[fingerprint] = seen.get(fingerprint, 0) + 1
        if seen[fingerprint] > 1:  # the same code on two identical lines
            fingerprint += f"/{seen[fingerprint]}"
        results.append(
            {
                "ruleId": d.code,
                "ruleIndex": index[d.code],
                "level": p.level,
                "message": {"text": p.text},
                "locations": [_location(d.path, root, d.line, d.col)],
                # Stable across runs when lines move; several DAGs can share a file.
                "partialFingerprints": {"dagwickFinding/v1": fingerprint},
                "properties": {"dag_id": d.dag_id, "check": d.check_id},
            }
        )
    run: dict[str, Any] = {
        "tool": {
            "driver": {
                "name": "dagwick",
                "version": __version__,
                "informationUri": INFORMATION_URI,
                "rules": [rules_by_id[rule_id] for rule_id in rule_ids],
            }
        },
        "results": results,
    }
    if static:
        run["properties"] = {"mode": "static", "note": STATIC_NOTE}
    return {"$schema": SARIF_SCHEMA, "version": "2.1.0", "runs": [run]}
