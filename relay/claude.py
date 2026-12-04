"""Construct a restricted Claude CLI call and validate its terminal response.

This module never starts a process, reads credentials, or changes CLI settings.
"""

from __future__ import annotations

import copy
import json
import math
import uuid
from typing import Any


class ClaudeProtocolError(ValueError):
    """Claude output cannot establish a valid, complete review."""

    def __init__(self, message: str, *, code: str = "invalid_response") -> None:
        super().__init__(message)
        self.code = code


def _session_id(value: Any, *, field: str) -> str:
    if not isinstance(value, str):
        raise ClaudeProtocolError(f"{field} must be a UUID string", code="session_mismatch")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ClaudeProtocolError(f"{field} is not a UUID", code="session_mismatch") from exc
    # Only the ordinary hyphenated spelling is accepted (case is immaterial).
    if str(parsed) != value.lower():
        raise ClaudeProtocolError(f"{field} must be a canonical UUID", code="session_mismatch")
    return str(parsed)


def build_command(
    binary: str,
    session_id: str,
    schema: dict,
    model: str | None = None,
) -> list[str]:
    """Return argv for a fresh, restricted review session; prompt comes via stdin."""
    if not isinstance(binary, str) or not binary.strip() or "\x00" in binary:
        raise ValueError("binary must be a non-empty executable name or path")
    session = _session_id(session_id, field="session_id")
    if not isinstance(schema, dict):
        raise ValueError("schema must be a JSON object")
    schema_json = json.dumps(schema, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if model is not None and (
        not isinstance(model, str)
        or not model
        or model.startswith("-")
        or model != model.strip()
        or "\x00" in model
    ):
        raise ValueError("model must be a non-empty model identifier or None")
    command = [
        binary,
        "-p",
        "--output-format", "stream-json",
        "--verbose",
        "--session-id", session,
        "--safe-mode",
        "--tools", "Read,Glob,Grep",
        "--allowedTools", "Read,Glob,Grep",
        "--permission-mode", "dontAsk",
        "--no-chrome",
        "--prompt-suggestions", "false",
        "--json-schema", schema_json,
    ]
    if model is not None:
        command.extend(["--model", model])
    return command


def _object(value: Any, *, field: str, keys: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        raise ClaudeProtocolError(f"{field} must be an object", code="invalid_schema")
    if keys is not None and set(value) != keys:
        raise ClaudeProtocolError(f"{field} has missing or unexpected fields", code="invalid_schema")
    return value


def _string(value: Any, *, field: str) -> str:
    if not isinstance(value, str):
        raise ClaudeProtocolError(f"{field} must be a string", code="invalid_schema")
    return value


def _nonempty_string(value: Any, *, field: str) -> str:
    text = _string(value, field=field)
    if not text.strip():
        raise ClaudeProtocolError(f"{field} must not be empty", code="invalid_schema")
    return text


def _enum(value: Any, choices: set[str], *, field: str) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ClaudeProtocolError(f"{field} has an invalid value", code="invalid_schema")
    return value


def _array(value: Any, *, field: str) -> list:
    if not isinstance(value, list):
        raise ClaudeProtocolError(f"{field} must be an array", code="invalid_schema")
    return value


def _validate_review(value: Any) -> dict:
    review = _object(value, field="structured_output", keys={"verdict", "summary", "findings", "checks"})
    verdict = _enum(review["verdict"], {"PASS", "NEEDS_CHANGES", "INCOMPLETE"}, field="verdict")
    _nonempty_string(review["summary"], field="summary")
    findings = _array(review["findings"], field="findings")
    for index, item in enumerate(findings):
        path = f"findings[{index}]"
        item = _object(item, field=path, keys={"severity", "file", "line", "issue", "recommendation"})
        _enum(item["severity"], {"P0", "P1", "P2", "P3"}, field=f"{path}.severity")
        for field in ("file", "issue", "recommendation"):
            _nonempty_string(item[field], field=f"{path}.{field}")
        if type(item["line"]) is not int or item["line"] < 1:
            raise ClaudeProtocolError(f"{path}.line must be an integer >= 1", code="invalid_schema")
    checks = _array(review["checks"], field="checks")
    if not checks:
        raise ClaudeProtocolError("checks must contain at least one evidenced check", code="invalid_schema")
    for index, item in enumerate(checks):
        path = f"checks[{index}]"
        item = _object(item, field=path, keys={"name", "status", "evidence"})
        _enum(item["status"], {"PASS", "FAIL", "NOT_RUN"}, field=f"{path}.status")
        for field in ("name", "evidence"):
            _nonempty_string(item[field], field=f"{path}.{field}")
    if verdict == "PASS" and (findings or any(check["status"] != "PASS" for check in checks)):
        raise ClaudeProtocolError("PASS conflicts with findings or incomplete/failed checks", code="contradictory_verdict")
    return review


def parse_events(events: list[dict], expected_session_id: str) -> dict:
    """Validate a complete stream before exposing its structured review.

    A successful process exit alone is insufficient: missing, failed, mixed-session,
    incomplete, or contradictory terminal results are rejected.
    """
    expected = _session_id(expected_session_id, field="expected_session_id")
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise ClaudeProtocolError("events must be an array of objects")
    result_positions = [index for index, event in enumerate(events) if event.get("type") == "result"]
    if len(result_positions) != 1:
        raise ClaudeProtocolError("stream must contain exactly one terminal result", code="missing_or_duplicate_result")
    if result_positions[0] != len(events) - 1:
        raise ClaudeProtocolError("terminal result must be the final event", code="nonterminal_result")
    model = None
    for event in events:
        if "session_id" in event and _session_id(event["session_id"], field="event.session_id") != expected:
            raise ClaudeProtocolError("event belongs to a different session", code="session_mismatch")
        if event.get("type") == "system" and event.get("subtype") == "init":
            candidate = event.get("model")
            if candidate is not None and (not isinstance(candidate, str) or not candidate):
                raise ClaudeProtocolError("system init model must be a non-empty string")
            if model is not None and candidate is not None and candidate != model:
                raise ClaudeProtocolError("system init events disagree on model")
            if candidate is not None:
                model = candidate
    result = events[-1]
    if _session_id(result.get("session_id"), field="result.session_id") != expected:
        raise ClaudeProtocolError("terminal result belongs to a different session", code="session_mismatch")
    if result.get("is_error") is not False or result.get("subtype") != "success":
        raise ClaudeProtocolError("Claude did not report a successful terminal result", code="claude_error")
    if result.get("permission_denials"):
        raise ClaudeProtocolError("Claude reported denied tool permissions", code="permission_denied")
    if "structured_output" not in result:
        raise ClaudeProtocolError("terminal result has no structured_output", code="invalid_schema")
    review = _validate_review(result["structured_output"])
    usage = result.get("usage")
    if usage is None:
        usage = {}
    _object(usage, field="result.usage")
    cost = result.get("total_cost_usd")
    if cost is not None and (
        type(cost) not in (int, float) or cost < 0 or (isinstance(cost, float) and not math.isfinite(cost))
    ):
        raise ClaudeProtocolError("total_cost_usd must be a finite non-negative number")
    return {
        "review": copy.deepcopy(review),
        "session_id": expected,
        "model": model,
        "usage": copy.deepcopy(usage),
        "estimated_cost_usd": cost,
    }
