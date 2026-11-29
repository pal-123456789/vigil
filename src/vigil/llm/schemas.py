"""The JSON schemas sent to the provider for structured output, keyed by schema id.

Until 29 Nov the provider sent ``{"type": "object"}`` with ``strict: true`` for every schema id: a
"constrained" request that constrained nothing, so the findings' shape rested on the prompt, the
tolerant parser and the grounding gate alone. The analyze schema below is the shape the prompt asks
for and ``AnalyzePhase._to_findings`` reads, written in the strict-mode subset (every property
required, ``additionalProperties: false``), so a provider that honours it cannot return a finding
with a missing quote or a string where the line number belongs.

Two rules keep this honest:

* An id with no schema here gets plain JSON mode (``{"type": "json_object"}``), never a stub schema
  dressed up as strict.
* The schema is a CONSTRAINT, not a substitute for checking. The parser stays tolerant and the
  grounding gate still decides what reaches a pull request: a schema-valid finding can still quote a
  line that is not in the diff.

Cassette keys use the schema ID, not this body, so recorded replays are unaffected by its content.
"""

from __future__ import annotations

import copy
from typing import Any, Final

#: The severities the analyze prompt offers. ``info`` is accepted by the parser but not offered.
ANALYZE_SEVERITIES: Final[tuple[str, ...]] = ("critical", "high", "medium", "low")

_FINDING: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "path",
        "line",
        "severity",
        "category",
        "title",
        "rationale",
        "evidence_quote",
        "confidence",
    ],
    "properties": {
        "path": {"type": "string", "description": "file path as it appears in the diff"},
        "line": {"type": "integer", "description": "line number in the NEW file"},
        "severity": {"type": "string", "enum": list(ANALYZE_SEVERITIES)},
        # A string, not an enum: the closed category set lives in the analyze phase (a higher
        # layer), is named in the prompt, and is mapped by `_category`, so a near-miss word is
        # translated rather than refused.
        "category": {"type": "string"},
        "title": {"type": "string"},
        "rationale": {"type": "string"},
        "evidence_quote": {"type": "string", "description": "the offending ADDED line, verbatim"},
        "confidence": {"type": "number"},
    },
}

#: Schema id -> JSON schema. The id is what the gateway, the cassettes and the trace name.
SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    "analyze.v1": {
        "type": "object",
        "additionalProperties": False,
        "required": ["findings"],
        "properties": {"findings": {"type": "array", "items": _FINDING}},
    },
}


def response_format_for(schema_id: str | None) -> dict[str, Any] | None:
    """The OpenAI-compatible ``response_format`` for a schema id, or ``None`` when none was asked.

    A known id -> strict ``json_schema`` with the real schema (a deep copy, so a caller cannot mutate
    the table). An unknown id -> JSON mode, which promises valid JSON and nothing more, and says so.
    """
    if not schema_id:
        return None
    schema = SCHEMAS.get(str(schema_id))
    if schema is None:
        return {"type": "json_object"}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": str(schema_id).replace(".", "_"),
            "strict": True,
            "schema": copy.deepcopy(schema),
        },
    }


__all__ = ["ANALYZE_SEVERITIES", "SCHEMAS", "response_format_for"]
