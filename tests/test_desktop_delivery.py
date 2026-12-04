"""Desktop delivery lifecycle tests; every Claude invocation is mocked."""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from relay import runner


class DesktopDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="relay-delivery-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "app.py").write_text("print('fixture')\n", encoding="utf-8")
        self.handoff = self.root / "handoff.md"
        self.handoff.write_text("Review the fixture and preserve the finding.", encoding="utf-8")
        self.binary = self.root / "mock-claude"
        self.binary.write_text("This file is hashed but never executed.\n", encoding="utf-8")
        self.binary.chmod(0o700)
        self.runtime = {"binary": str(self.binary), "binary_sha256": runner.digest_file(self.binary)}
        self.run_dir = self.root / "run"
        self.thread_id = str(uuid.uuid4())
        self.review = {
            "verdict": "NEEDS_CHANGES", "summary": "Keep this original finding.",
            "findings": [{"severity": "P2", "file": "app.py", "line": 1,
                          "issue": "Fixture finding.", "recommendation": "Fix the fixture."}],
            "checks": [{"name": "Tests", "status": "NOT_RUN", "evidence": "Read-only review."}],
        }
        environment = mock.patch.dict(os.environ, {"CODEX_THREAD_ID": self.thread_id}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def seed(self, desktop_state="DISABLED"):
        self.run_dir.mkdir()
        (self.run_dir / "snapshot").mkdir()
        result = {
            "schema_version": 1, "run_id": "saved-fixture", "run_dir": str(self.run_dir),
            "state": "COMPLETED", "thread_id": self.thread_id, "project": str(self.project),
            "round": 1, "rounds": 1, "claude_session_id": str(uuid.uuid4()),
            "claude_started_at": "fixture", "claude_exit_code": 0,
            "snapshot_path": str(self.run_dir / "snapshot"), "runtime": self.runtime,
            "events_path": str(self.run_dir / "events.jsonl"),
            "result_path": str(self.run_dir / "result.json"),
            "report_path": str(self.run_dir / "report.md"),
            "review": self.review, "desktop": {"state": desktop_state},
        }
        for name in ("result.json", "state.json"):
            runner.atomic_json(self.run_dir / name, result)
        return result

    def run_mock_review(self, transfer, parsed=None):
        # Popen, observation, cleanup and parsing are all isolated from real CLI
        # processes. Filesystem snapshot and persistence remain real.
        process = SimpleNamespace(pid=123456, returncode=0)
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(runner, "subscription_preflight", return_value=self.runtime))
            stack.enter_context(mock.patch.object(runner.subprocess, "Popen", return_value=process))
            stack.enter_context(mock.patch.object(runner, "child_exited", return_value=True))
            stack.enter_context(mock.patch.object(runner, "terminate_group", return_value=0))
            stack.enter_context(mock.patch.object(runner, "load_events", return_value=[]))
            if parsed is None:
                stack.enter_context(mock.patch.object(runner, "parse_events", return_value={"review": self.review}))
            else:
                stack.enter_context(mock.patch.object(runner, "parse_events", side_effect=parsed))
            stack.enter_context(mock.patch.object(runner, "transfer_to_desktop", side_effect=transfer))
            return runner.run_review(runner.ReviewRequest(
                project=self.project, handoff=self.handoff, thread_id=self.thread_id,
                run_dir=self.run_dir, claude_bin=str(self.binary), desktop="on"))

    def assert_review_preserved(self, result):
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["review"], self.review)

    def test_automatic_transfer_exposes_activity_and_consumes_cancel(self):
        def transfer(**kwargs):
            saved = json.loads((self.run_dir / "result.json").read_text())
            self.assert_review_preserved(saved)
            for final in (False, True):
                active = runner.read_run(self.run_dir, self.thread_id, final=final)
                self.assert_review_preserved(active)
                self.assertEqual(active["desktop"]["state"], "TRANSFERRING")
                self.assertTrue(active["desktop"]["supervisor_alive"])
            self.assertFalse(kwargs["cancelled"]())
            acknowledgement = runner.cancel_run(self.run_dir, self.thread_id)
            self.assertTrue(acknowledgement["cancel_requested"])
            self.assert_review_preserved(acknowledgement)
            self.assertTrue(kwargs["cancelled"]())
            return {"state": "CANCELLED", "error": "Fixture delivery cancellation."}

        result = self.run_mock_review(transfer)
        self.assert_review_preserved(result)
        self.assertEqual(result["desktop"]["state"], "CANCELLED")
        self.assertEqual(runner.exit_code(result), 4)
        self.assertEqual(json.loads((self.run_dir / "result.json").read_text()), result)

    def test_automatic_transfer_does_not_clear_existing_cancellation(self):
        def parsed(*_):
            runner.write_private(self.run_dir / "cancel.requested", "cancel-after-review\n")
            return {"review": self.review}

        def transfer(**kwargs):
            self.assertTrue(kwargs["cancelled"]())
            return {"state": "CANCELLED"}

        result = self.run_mock_review(transfer, parsed=parsed)
        self.assert_review_preserved(result)
        self.assertEqual((self.run_dir / "cancel.requested").read_text(), "cancel-after-review\n")

    def test_explicit_supplement_resets_old_marker_then_accepts_new_cancel(self):
        self.seed()
        marker = self.run_dir / "cancel.requested"
        runner.write_private(marker, "old-attempt\n")

        def transfer(**kwargs):
            self.assertFalse(marker.exists())
            self.assertFalse(kwargs["cancelled"]())
            status = runner.read_run(self.run_dir, self.thread_id)
            self.assertEqual(status["desktop"]["state"], "TRANSFERRING")
            self.assertTrue(status["desktop"]["supervisor_alive"])
            self.assertTrue(runner.cancel_run(self.run_dir, self.thread_id)["cancel_requested"])
            self.assertTrue(kwargs["cancelled"]())
            return {"state": "CANCELLED"}

        with mock.patch.object(runner, "transfer_to_desktop", side_effect=transfer) as adapter:
            result = runner.desktop_run(self.run_dir, self.thread_id)
        adapter.assert_called_once()
        self.assert_review_preserved(result)
        self.assertEqual(result["desktop"]["state"], "CANCELLED")
        self.assertNotEqual(marker.read_text(), "old-attempt\n")

    def test_lost_desktop_supervisor_keeps_review_and_does_not_claim_cancellation(self):
        self.seed("TRANSFERRING")
        for final in (False, True):
            result = runner.read_run(self.run_dir, self.thread_id, final=final)
            self.assert_review_preserved(result)
            self.assertEqual(result["desktop"]["state"], "NEEDS_ATTENTION")
            self.assertFalse(result["desktop"]["supervisor_alive"])
            self.assertEqual(result["desktop"]["recorded_state"], "TRANSFERRING")
        acknowledgement = runner.cancel_run(self.run_dir, self.thread_id)
        self.assertFalse(acknowledgement["cancel_requested"])
        self.assertFalse((self.run_dir / "cancel.requested").exists())

    def test_status_prefers_new_result_when_state_file_lags_delivery_start(self):
        result = self.seed()
        result["desktop"] = {"state": "TRANSFERRING"}
        runner.atomic_json(self.run_dir / "result.json", result)
        with (self.run_dir / ".supervisor.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status = runner.read_run(self.run_dir, self.thread_id)
            self.assertEqual(status["desktop"]["state"], "TRANSFERRING")
            self.assertTrue(status["desktop"]["supervisor_alive"])
            self.assertTrue(runner.cancel_run(self.run_dir, self.thread_id)["cancel_requested"])

    def test_completion_between_read_and_lock_check_is_not_reported_as_lost(self):
        saved = self.seed("TRANSFERRING")

        def finish(_):
            saved["desktop"] = {"state": "REQUESTED"}
            runner.atomic_json(self.run_dir / "result.json", saved)
            return False

        with mock.patch.object(runner, "supervisor_alive", side_effect=finish):
            self.assertEqual(runner.read_run(self.run_dir, self.thread_id)["desktop"]["state"], "REQUESTED")

    def test_status_can_read_final_result_when_status_file_is_missing_or_damaged(self):
        saved = self.seed()
        state = self.run_dir / "state.json"
        state.unlink()
        self.assertEqual(runner.read_run(self.run_dir, self.thread_id), saved)
        state.write_bytes(b"{")
        self.assertEqual(runner.read_run(self.run_dir, self.thread_id, final=True), saved)

    def test_concurrent_supplement_does_not_reset_active_cancellation(self):
        self.seed("TRANSFERRING")
        marker = self.run_dir / "cancel.requested"
        runner.write_private(marker, "active-attempt\n")
        with (self.run_dir / ".supervisor.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(runner, "transfer_to_desktop") as adapter:
                with self.assertRaisesRegex(runner.RelayError, "still active"):
                    runner.desktop_run(self.run_dir, self.thread_id)
        adapter.assert_not_called()
        self.assertEqual(marker.read_text(), "active-attempt\n")

    def test_supplement_checks_current_auth_overrides_before_launch(self):
        self.seed()
        with mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "fixture"}), \
                mock.patch.object(runner, "transfer_to_desktop") as transfer:
            result = runner.desktop_run(self.run_dir, self.thread_id)
        transfer.assert_not_called()
        self.assert_review_preserved(result)
        self.assertEqual(result["desktop"]["state"], "FAILED")
        self.assertNotIn("fixture", result["desktop"]["error"])

    def test_supplement_rejects_nonregular_recorded_executable(self):
        self.seed()
        self.binary.unlink()
        self.binary.mkdir()
        with mock.patch.object(runner, "transfer_to_desktop") as transfer:
            result = runner.desktop_run(self.run_dir, self.thread_id)
        transfer.assert_not_called()
        self.assert_review_preserved(result)
        self.assertIn("regular file", result["desktop"]["error"])

    def test_supplement_persistence_failure_returns_original_review_and_delivery(self):
        self.seed()
        original_atomic = runner.atomic_json
        transferred = False

        def transfer(**_):
            nonlocal transferred
            transferred = True
            return {"state": "REQUESTED", "output": "Opening Claude Desktop…"}

        def fail_final_result(path, value):
            if transferred and path.name == "result.json":
                raise OSError("fixture storage failure")
            return original_atomic(path, value)

        with mock.patch.object(runner, "transfer_to_desktop", side_effect=transfer), \
                mock.patch.object(runner, "atomic_json", side_effect=fail_final_result):
            result = runner.desktop_run(self.run_dir, self.thread_id)
        self.assert_review_preserved(result)
        self.assertEqual(result["desktop"]["state"], "REQUESTED")
        self.assertIn("fixture storage failure", result["persistence_error"])
        self.assertEqual(runner.exit_code(result), 3)
        self.assert_review_preserved(json.loads((self.run_dir / "result.json").read_text()))

    def test_supplement_failure_before_delivery_keeps_result_without_starting_cli(self):
        self.seed()
        with mock.patch.object(runner, "atomic_json", side_effect=OSError("fixture cannot start delivery")), \
                mock.patch.object(runner, "transfer_to_desktop") as adapter:
            result = runner.desktop_run(self.run_dir, self.thread_id)
        adapter.assert_not_called()
        self.assert_review_preserved(result)
        self.assertEqual(result["desktop"]["state"], "NEEDS_ATTENTION")
        self.assertEqual(runner.exit_code(result), 3)

    def test_successful_supplement_archives_old_persistence_error(self):
        saved = self.seed()
        saved["persistence_error"] = "previous attempt could not save its report"
        saved["project"] = str(self.root / ("p" * 220 + "\n"))
        for name in ("result.json", "state.json"):
            runner.atomic_json(self.run_dir / name, saved)

        def transfer(**kwargs):
            self.assertLessEqual(len(kwargs["name"]), 200)
            self.assertTrue(kwargs["name"].isprintable())
            self.assertTrue(kwargs["name"].endswith(saved["run_id"]))
            return {"state": "REQUESTED"}

        with mock.patch.object(runner, "transfer_to_desktop", side_effect=transfer):
            result = runner.desktop_run(self.run_dir, self.thread_id)
        self.assert_review_preserved(result)
        self.assertNotIn("persistence_error", result)
        self.assertEqual(result["previous_persistence_error"], saved["persistence_error"])
        self.assertEqual(runner.exit_code(result), 2)

    def test_automatic_report_failure_does_not_replace_completed_review(self):
        original_write = runner.write_private

        def fail_report(path, value):
            if path.name == "report.md":
                raise OSError("fixture report unavailable")
            return original_write(path, value)

        with mock.patch.object(runner, "write_private", side_effect=fail_report):
            result = self.run_mock_review(lambda **_: {"state": "REQUESTED"})
        self.assert_review_preserved(result)
        self.assertEqual(result["desktop"]["state"], "REQUESTED")
        self.assertIn("fixture report unavailable", result["persistence_error"])
        self.assertEqual(runner.exit_code(result), 3)
        for final in (True, False):
            self.assertEqual(runner.read_run(self.run_dir, self.thread_id, final=final), result)


if __name__ == "__main__":
    unittest.main()
