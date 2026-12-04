"""Protocol boundary tests without invoking Claude or accessing authentication."""

import copy
import json
from pathlib import Path
import sys
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay.claude import ClaudeProtocolError, build_command, parse_events


SESSION = str(uuid.UUID(int=1))
OTHER_SESSION = str(uuid.UUID(int=2))


def review(verdict="PASS"):
    return {
        "verdict": verdict,
        "summary": "Examined the supplied snapshot.",
        "findings": [],
        "checks": [{"name": "Source inspection", "status": "PASS", "evidence": "Reviewed source and supplied test output."}],
    }


def stream(verdict="PASS"):
    return [
        {"type": "system", "subtype": "init", "session_id": SESSION, "model": "account-selected-model"},
        {"type": "assistant", "session_id": SESSION, "message": {"content": []}},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": SESSION,
         "structured_output": review(verdict), "usage": {"input_tokens": 250}, "total_cost_usd": 0.001},
    ]


class CommandTests(unittest.TestCase):
    def test_command_is_restricted_and_preserves_default_model(self):
        schema = {"type": "object", "description": "Read-only review: quoted “text” \" $()"}
        command = build_command("/Applications/Claude CLI/claude", SESSION, schema)
        self.assertEqual(command[0], "/Applications/Claude CLI/claude")
        self.assertIn("--safe-mode", command)
        self.assertIn("--no-chrome", command)
        self.assertEqual(command[command.index("--prompt-suggestions") + 1], "false")
        self.assertEqual(command[command.index("--permission-mode") + 1], "dontAsk")
        for option in ("--tools", "--allowedTools"):
            self.assertEqual(command[command.index(option) + 1], "Read,Glob,Grep")
        self.assertEqual(json.loads(command[command.index("--json-schema") + 1]), schema)
        for forbidden in ("--model", "--bare", "--resume", "--dangerously-skip-permissions"):
            self.assertNotIn(forbidden, command)

    def test_explicit_model_preserved_without_substitution(self):
        command = build_command("claude", SESSION, {}, model="exact-account-model")
        self.assertEqual(command[command.index("--model") + 1], "exact-account-model")

    def test_invalid_session_rejected_before_a_command_can_launch(self):
        for invalid in ("not-a-session", SESSION.replace("-", ""), None):
            with self.subTest(invalid=invalid), self.assertRaises(ClaudeProtocolError):
                build_command("claude", invalid, {})

    def test_invalid_model_and_non_json_schema_rejected(self):
        for model in ("", "  model ", "--verbose", 12):
            with self.subTest(model=model), self.assertRaises(ValueError):
                build_command("claude", SESSION, {}, model=model)
        with self.assertRaises(ValueError):
            build_command("claude", SESSION, {"default": float("nan")})


class ProtocolTests(unittest.TestCase):
    def assert_invalid(self, events):
        with self.assertRaises(ClaudeProtocolError):
            parse_events(events, SESSION)

    def test_success_returns_verified_fields_and_detaches_mutable_input(self):
        events = stream()
        parsed = parse_events(events, SESSION)
        self.assertEqual(parsed["session_id"], SESSION)
        self.assertEqual(parsed["model"], "account-selected-model")
        self.assertEqual(parsed["usage"], {"input_tokens": 250})
        self.assertEqual(parsed["estimated_cost_usd"], 0.001)
        parsed["review"]["findings"].append({})
        self.assertEqual(events[-1]["structured_output"]["findings"], [])

    def test_false_like_error_values_do_not_count_as_explicit_success(self):
        for flag in (True, None, 0, "false"):
            events = stream()
            events[-1]["is_error"] = flag
            with self.subTest(flag=flag):
                self.assert_invalid(events)
        events = stream()
        del events[-1]["is_error"]
        self.assert_invalid(events)

    def test_error_subtype_rejected_even_with_plausible_pass_payload(self):
        for subtype in ("error_max_turns", "error_during_execution", None):
            events = stream()
            events[-1]["subtype"] = subtype
            with self.subTest(subtype=subtype):
                self.assert_invalid(events)

    def test_no_duplicate_or_nonterminal_results(self):
        for events in ([], stream()[:-1], stream() + [stream()[-1]], stream() + [{"type": "assistant"}]):
            with self.subTest(events=events):
                self.assert_invalid(events)

    def test_session_mismatch_in_init_or_result_is_rejected(self):
        for index in (0, 1, 2):
            events = stream()
            events[index]["session_id"] = OTHER_SESSION
            with self.subTest(index=index):
                self.assert_invalid(events)
        events = stream()
        del events[-1]["session_id"]
        self.assert_invalid(events)

    def test_unstructured_prose_is_not_accepted_as_a_review(self):
        events = stream()
        del events[-1]["structured_output"]
        events[-1]["result"] = "PASS: Everything is fine."
        self.assert_invalid(events)
        for value in (None, "{\"verdict\":\"PASS\"}", [], {"verdict": "PASS"}):
            events = stream()
            events[-1]["structured_output"] = value
            with self.subTest(value=value):
                self.assert_invalid(events)

    def test_pass_cannot_hide_findings_or_unexecuted_checks(self):
        events = stream()
        events[-1]["structured_output"]["findings"] = [
            {"severity": "P3", "file": "module.py", "line": 3, "issue": "Regression", "recommendation": "Correct the boundary."}
        ]
        self.assert_invalid(events)
        for status in ("FAIL", "NOT_RUN"):
            events = stream()
            events[-1]["structured_output"]["checks"][0]["status"] = status
            with self.subTest(status=status):
                self.assert_invalid(events)

    def test_nonpass_verdicts_are_preserved_without_findings(self):
        for verdict in ("NEEDS_CHANGES", "INCOMPLETE"):
            events = stream(verdict)
            events[-1]["structured_output"]["checks"][0]["status"] = "NOT_RUN"
            with self.subTest(verdict=verdict):
                self.assertEqual(parse_events(events, SESSION)["review"]["verdict"], verdict)

    def test_finding_schema_rejects_bool_lines_bad_severity_and_missing_fields(self):
        finding = {"severity": "P1", "file": "module.py", "line": 3, "issue": "Regression", "recommendation": "Fix."}
        for field, invalid in (("line", True), ("line", 0), ("line", 1.0), ("severity", "CRITICAL"), ("issue", None)):
            events = stream("NEEDS_CHANGES")
            item = copy.deepcopy(finding)
            item[field] = invalid
            events[-1]["structured_output"]["findings"] = [item]
            with self.subTest(field=field, invalid=invalid):
                self.assert_invalid(events)
        events = stream("NEEDS_CHANGES")
        events[-1]["structured_output"]["findings"] = [dict(finding, extra="unexpected")]
        self.assert_invalid(events)

    def test_bad_review_fields_and_checks_are_rejected(self):
        for field, invalid in (("summary", None), ("verdict", "APPROVED"), ("findings", {}), ("checks", {})):
            events = stream()
            events[-1]["structured_output"][field] = invalid
            with self.subTest(field=field):
                self.assert_invalid(events)
        for check in ({"name": "Test", "status": "PASS"}, {"name": "Test", "status": "PASS", "evidence": None}):
            events = stream()
            events[-1]["structured_output"]["checks"] = [check]
            self.assert_invalid(events)

    def test_empty_or_blank_evidence_cannot_establish_acceptance(self):
        for blank in ("", " \n\t"):
            events = stream()
            events[-1]["structured_output"]["summary"] = blank
            with self.subTest(field="summary", blank=blank):
                self.assert_invalid(events)
            for field in ("name", "evidence"):
                events = stream()
                events[-1]["structured_output"]["checks"][0][field] = blank
                with self.subTest(field=field, blank=blank):
                    self.assert_invalid(events)
        for verdict in ("PASS", "NEEDS_CHANGES", "INCOMPLETE"):
            events = stream(verdict)
            events[-1]["structured_output"]["checks"] = []
            with self.subTest(verdict=verdict):
                self.assert_invalid(events)

    def test_findings_require_a_location_and_actionable_text(self):
        finding = {"severity": "P1", "file": "module.py", "line": 3, "issue": "Regression", "recommendation": "Fix."}
        for field in ("file", "issue", "recommendation"):
            for blank in ("", " \n\t"):
                events = stream("NEEDS_CHANGES")
                item = copy.deepcopy(finding)
                item[field] = blank
                events[-1]["structured_output"]["findings"] = [item]
                with self.subTest(field=field, blank=blank):
                    self.assert_invalid(events)

    def test_permission_denials_fail_even_when_result_claims_success(self):
        events = stream()
        events[-1]["permission_denials"] = [{"tool_name": "Read", "tool_use_id": "denied-read"}]
        self.assert_invalid(events)

    def test_optional_metadata_does_not_invent_model_usage_or_cost(self):
        events = [stream()[-1]]
        del events[-1]["usage"]
        del events[-1]["total_cost_usd"]
        parsed = parse_events(events, SESSION)
        self.assertIsNone(parsed["model"])
        self.assertEqual(parsed["usage"], {})
        self.assertIsNone(parsed["estimated_cost_usd"])

    def test_invalid_cost_or_conflicting_model_is_rejected(self):
        events = stream()
        events[-1]["total_cost_usd"] = 10 ** 400
        self.assertEqual(parse_events(events, SESSION)["estimated_cost_usd"], 10 ** 400)
        for cost in (True, "0.1", -1, float("inf"), float("nan")):
            events = stream()
            events[-1]["total_cost_usd"] = cost
            with self.subTest(cost=cost):
                self.assert_invalid(events)
        events = stream()
        events.insert(1, dict(events[0], model="other-model"))
        self.assert_invalid(events)


if __name__ == "__main__":
    unittest.main()
