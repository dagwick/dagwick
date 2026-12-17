"""The UI's types for the Run reliability response match its schema (#173).

``ui/src/types.ts`` is written by hand; ``tests/schemas/reliability.json`` is what the
backend is checked against. This reads the field names of each TypeScript interface
and compares them with the schema's properties, so a renamed or misspelt field fails
here rather than leaving a section blank in the browser.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
TYPES = ROOT / "ui" / "src" / "types.ts"
SCHEMA = json.loads((ROOT / "tests" / "schemas" / "reliability.json").read_text("utf-8"))

# interface -> (where its properties are in the schema, "same" or "subset"). "subset":
# the UI reads only some fields of that section, so it declares only those.
INTERFACES = {
    "Reliability": ((), "same"),
    "ReliabilityWindow": (("window",), "same"),
    "ReliabilityLevel": (("level",), "same"),
    "ReliabilitySummary": (("summary",), "same"),
    "CriticalPath": (("critical_path",), "same"),
    "CriticalPathTask": (("critical_path", "tasks", "items"), "same"),
    "RetryOutcomes": (("retries",), "same"),
    "RetryTask": (("retry_task",), "same"),
    "RetryMark": (("retry_task", "marks", "items"), "same"),
    "TimeLost": (("time_lost",), "subset"),
}


def interfaces(source: str) -> dict[str, set[str]]:
    """Each ``export interface`` and the names of its own (top-level) fields."""
    found: dict[str, set[str]] = {}
    for match in re.finditer(r"export interface (\w+) \{", source):
        fields, depth = set(), 1
        for line in source[match.end() :].split("\n"):
            if depth == 1 and (name := re.match(r"\s*(\w+)\??:", line)):
                fields.add(name.group(1))
            depth += line.count("{") + line.count("(") - line.count("}") - line.count(")")
            if depth <= 0:
                break
        found[match.group(1)] = fields
    return found


def schema_properties(path: tuple[str, ...]) -> set[str]:
    node = SCHEMA if not path else SCHEMA["$defs"][path[0]]
    for key in path[1:]:
        node = node["properties"][key] if key != "items" else node["items"]
    if "$ref" in node:
        node = SCHEMA["$defs"][node["$ref"].rsplit("/", 1)[-1]]
    return set(node["properties"])


def test_the_parser_reads_top_level_fields_only():
    found = interfaces(
        "export interface A {\n  a: number;\n  /** doc */\n  b?: { inner: string };\n"
        "  c: (x: { y: number }) => void;\n}\n"
    )
    assert found == {"A": {"a", "b", "c"}}


@pytest.mark.parametrize("name", sorted(INTERFACES))
def test_ui_types_match_the_schema(name):
    path, mode = INTERFACES[name]
    declared = interfaces(TYPES.read_text("utf-8"))[name]
    expected = schema_properties(path)
    assert declared <= expected, f"{name} has fields the response doesn't: {declared - expected}"
    if mode == "same":
        assert declared == expected, f"{name} misses fields: {expected - declared}"
