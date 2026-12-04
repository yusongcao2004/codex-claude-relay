"""End-to-end runner checks using only an explicitly injected local fake CLI."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid
from contextlib import redirect_stdout


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts" / "relay.py"
FIXTURE = Path(__file__).parent / "fixtures" / "fake_claude.py"
sys.path.insert(0, str(ROOT))
from relay import runner
ENTRY_SPEC = importlib.util.spec_from_file_location("relay_cli_under_test", ENTRY)
CLI = importlib.util.module_from_spec(ENTRY_SPEC)
ENTRY_SPEC.loader.exec_module(CLI)


class RunnerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="relay-runner-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "app.py").write_text("print('review me')\n", encoding="utf-8")
        self.handoff = self.root / "handoff.md"
        self.handoff.write_text("Review app.py and return original findings.\n", encoding="utf-8")
        self.run_dir = self.root / "review-run"
        self.fake = self.root / "fake-claude"
        shutil.copyfile(FIXTURE, self.fake)
        self.fake.chmod(0o700)
        self.calls_file = self.root / "fixture-calls.jsonl"
        self.thread_id = str(uuid.uuid4())
        # Do not inherit account credentials, CLI settings, or the real calling task.
        self.env = {"PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
                    "PYTHONDONTWRITEBYTECODE": "1", "CODEX_THREAD_ID": self.thread_id,
                    "FAKE_CLAUDE_CALLS": str(self.calls_file), "FAKE_CLAUDE_SCENARIO": "pass"}

    def calls(self):
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines() if line]

    def review_args(self, timeout=5, run_dir=None, thread_id=None, desktop="off", desktop_timeout=None):
        args = ["review", "--project", str(self.project), "--handoff", str(self.handoff),
                "--run-dir", str(run_dir or self.run_dir), "--thread-id", thread_id or self.thread_id,
                "--rounds", "1", "--timeout", str(timeout), "--claude-bin", str(self.fake),
                "--desktop", desktop]
        if desktop_timeout is not None:
            args.extend(["--desktop-timeout", str(desktop_timeout)])
        return args

    def command(self, args, env=None, timeout=10):
        completed = subprocess.run([sys.executable, str(ENTRY), *args], cwd=self.root,
                                   env=env or self.env, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(completed.stderr, "", completed.stderr)
        return completed.returncode, json.loads(completed.stdout)

    def review(self, scenario="pass", **kwargs):
        self.env["FAKE_CLAUDE_SCENARIO"] = scenario
        return self.command(self.review_args(**kwargs))

    def assert_one_review(self):
        reviews = [call for call in self.calls() if "-p" in call["args"]]
        self.assertEqual(len(reviews), 1, "A single review must not be automatically replayed")
        return reviews[0]

    def assert_persisted(self, result):
        run = Path(result["run_dir"])
        for name in ("state.json", "result.json"):
            self.assertEqual(json.loads((run / name).read_text()), result)
        self.assertIn(self.thread_id, (run / "report.md").read_text())

    def test_one_round_returns_full_review_to_original_call_and_persists_identity(self):
        code, result = self.review()
        self.assertEqual(code, 0)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["thread_id"], self.thread_id)
        self.assertEqual(result["return_channel"], "calling_tool_result")
        self.assertEqual((result["round"], result["rounds"]), (1, 1))
        self.assertEqual(result["review"]["summary"], "Keep the reviewer’s original findings.")
        self.assertEqual(result["review"]["verdict"], "PASS")
        self.assertEqual(result["desktop"]["state"], "DISABLED")
        self.assertEqual(result["model"], "fixture-model")
        call = self.assert_one_review()
        self.assertEqual(call["cwd"], result["snapshot_path"])
        self.assertEqual(call["args"][call["args"].index("--session-id") + 1], result["claude_session_id"])
        self.assertIn(self.thread_id, (self.run_dir / "review-prompt.md").read_text())
        self.assert_persisted(result)
        read_code, readback = self.command(["result", "--run-dir", str(self.run_dir)])
        self.assertEqual((read_code, readback), (code, result))

    def test_needs_changes_preserves_findings_and_returns_nonpass_exit_code(self):
        code, result = self.review("needs_changes")
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["review"]["verdict"], "NEEDS_CHANGES")
        self.assertEqual(result["review"]["findings"][0]["issue"], "Fixture found a reproducible defect.")
        self.assert_one_review()
        self.assert_persisted(result)

    def test_incomplete_review_is_never_pass(self):
        code, result = self.review("incomplete")
        self.assertEqual(code, 2)
        self.assertEqual(result["review"]["verdict"], "INCOMPLETE")
        self.assertEqual(result["review"]["checks"][0]["status"], "NOT_RUN")

    def test_original_thread_binding_blocks_mismatched_start_and_readback(self):
        other = str(uuid.uuid4())
        code, result = self.command(self.review_args(thread_id=other))
        self.assertEqual(code, 3)
        self.assertIn("differs from the calling Codex task", result["error"])
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.run_dir.exists())
        self.review()
        other_env = dict(self.env, CODEX_THREAD_ID=other)
        for action in ("status", "result", "cancel"):
            with self.subTest(action=action):
                code, result = self.command([action, "--run-dir", str(self.run_dir)], env=other_env)
                self.assertEqual(code, 3)
                self.assertIn("different Codex task", result["error"])
        self.assertFalse((self.run_dir / "cancel.requested").exists())

    def test_auth_refusal_blocks_before_review_and_preserves_record(self):
        code, result = self.review("auth_denied")
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "BLOCKED_AUTH")
        self.assertIsNone(result["review"])
        self.assertEqual([call["args"] for call in self.calls()], [["auth", "status"]])
        self.assert_persisted(result)

    def test_unreadable_auth_status_is_an_authentication_failure(self):
        code, result = self.review("unreadable_auth")
        self.assertEqual((code, result["state"]), (3, "BLOCKED_AUTH"))
        self.assertEqual(len(self.calls()), 1)

    def test_unresolvable_run_path_still_returns_json(self):
        code, result = self.command(["status", "--run-dir", "~relay-no-such-local-account/run"])
        self.assertEqual((code, result["state"]), (3, "FAILED"))

    def test_empty_path_argument_does_not_select_working_directory(self):
        for action, option in (("review", "--project"), ("review", "--handoff"),
                               ("review", "--run-dir"), ("status", "--run-dir")):
            args = self.review_args() if action == "review" else ["status", "--run-dir", "unused"]
            args[args.index(option) + 1] = ""
            completed = subprocess.run([sys.executable, str(ENTRY), *args], cwd=self.root,
                                       env=self.env, capture_output=True, timeout=5)
            self.assertEqual(completed.returncode, 2, option)
        self.assertEqual(self.calls(), [])

    def test_ascii_only_stdout_still_returns_the_original_unicode_result(self):
        self.env["PYTHONIOENCODING"] = "ascii"
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertIn("reviewer’s", result["review"]["summary"])

    def test_ambiguous_or_unserializable_events_cannot_establish_a_verdict(self):
        for scenario in ("ambiguous_result", "invalid_usage", "invalid_unicode"):
            with self.subTest(scenario=scenario):
                code, result = self.review(scenario, run_dir=self.root / scenario)
                self.assertEqual((code, result["state"], result["review"]), (3, "FAILED", None))
                self.assertIn("protocol_error", result)
                self.assert_persisted(result)

    def test_fast_exit_cannot_hide_oversized_stderr(self):
        self.env["FAKE_CLAUDE_SCENARIO"] = "stderr_burst"
        with mock.patch.object(runner, "MAX_OUTPUT_BYTES", 4096):
            code, result = self.invoke_in_process(self.review_args())
        self.assertEqual((code, result["state"]), (3, "FAILED"))
        self.assertIn("size limit", result["error"])

    def test_handoff_rejects_empty_non_utf8_and_oversized_files(self):
        for data in (b" \n", "\ufeff".encode(), bytes([255]), b"x" * (128 * 1024 + 1)):
            self.handoff.write_bytes(data)
            code, result = self.review()
            self.assertEqual((code, result["state"]), (3, "FAILED"))
            self.assertEqual(self.calls(), [])
            self.assertFalse(self.run_dir.exists())

    def test_handoff_limit_applies_to_bytes_read(self):
        self.handoff.write_bytes(b"x" * (128 * 1024 + 1))
        original_stat = Path.stat

        def initial_size(path, **kwargs):
            info = original_stat(path, **kwargs)
            if path == self.handoff:
                fields = list(info)
                fields[6] = 1  # Size when the caller first inspected the file.
                return os.stat_result(fields)
            return info

        with mock.patch.object(Path, "stat", initial_size):
            code, result = self.invoke_in_process(self.review_args())
        self.assertEqual((code, result["state"]), (3, "FAILED"))
        self.assertEqual(self.calls(), [])

    def test_dangling_run_path_is_not_a_new_directory(self):
        target = self.root / "missing"
        self.run_dir.symlink_to(target, target_is_directory=True)
        code, result = self.review()
        self.assertEqual((code, result["state"]), (3, "FAILED"))
        self.assertFalse(target.exists())
        self.assertEqual(self.calls(), [])

    def test_snapshot_opens_candidate_files_without_waiting_for_a_writer(self):
        original_open = os.open
        checked = []

        def check_flags(path, flags, *args, **kwargs):
            if path == "app.py" and "dir_fd" in kwargs:
                self.assertTrue(flags & os.O_NONBLOCK)
                checked.append(path)
            return original_open(path, flags, *args, **kwargs)

        with mock.patch.object(runner.os, "open", side_effect=check_flags):
            runner.snapshot_project(self.project, self.root / "copy", self.run_dir)
        self.assertEqual(checked, ["app.py", "app.py"])

    def test_api_auth_environment_is_blocked_without_exposing_value_or_starting_cli(self):
        self.env["ANTHROPIC_API_KEY"] = "test-value-that-must-not-be-emitted"
        code, result = self.review()
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "BLOCKED_AUTH")
        self.assertNotIn(self.env["ANTHROPIC_API_KEY"], json.dumps(result))
        self.assertEqual(self.calls(), [])

    def test_timeout_preserves_partial_output_and_never_retries(self):
        code, result = self.review("hang", timeout=0.4)
        self.assertEqual(code, 124, result)
        self.assertEqual(result["state"], "TIMED_OUT")
        self.assertIsNone(result["review"])
        self.assertNotEqual(result["claude_exit_code"], 0)
        self.assertGreater(Path(result["events_path"]).stat().st_size, 0)
        self.assertIn("fixture waiting", Path(result["stderr_path"]).read_text())
        self.assert_one_review()
        self.assert_persisted(result)

    def test_cancel_stops_running_review_and_keeps_partial_records(self):
        self.env["FAKE_CLAUDE_SCENARIO"] = "hang"
        process = subprocess.Popen([sys.executable, str(ENTRY), *self.review_args(timeout=10)],
                                   cwd=self.root, env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.calls_file.exists() and any("-p" in call["args"] for call in self.calls()):
                    break
                if process.poll() is not None:
                    self.fail("Review exited before cancellation")
                time.sleep(0.025)
            else:
                self.fail("Fixture review did not start")
            code, acknowledgement = self.command(["cancel", "--run-dir", str(self.run_dir)])
            self.assertEqual(code, 0)
            self.assertTrue(acknowledgement["cancel_requested"])
            stdout, stderr = process.communicate(timeout=7)
            self.assertEqual(stderr, "")
            result = json.loads(stdout)
            self.assertEqual(process.returncode, 130)
            self.assertEqual(result["state"], "CANCELLED")
            self.assertIsNone(result["review"])
            self.assertGreater(Path(result["events_path"]).stat().st_size, 0)
            self.assert_one_review()
            self.assert_persisted(result)
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=7)

    def test_reusing_run_directory_refuses_to_replay_or_overwrite(self):
        _, first = self.review()
        original = (self.run_dir / "result.json").read_bytes()
        code, second = self.review()
        self.assertEqual(code, 3)
        self.assertIn("already exists", second["error"])
        self.assertEqual((self.run_dir / "result.json").read_bytes(), original)
        self.assert_one_review()
        self.assert_persisted(first)

    def test_snapshot_skips_runtime_recursion_symlinks_and_credentials(self):
        secret_dir = self.root / "outside"
        secret_dir.mkdir()
        (secret_dir / "secret.txt").write_text("must not be reviewed")
        (self.project / "linked-file").symlink_to(secret_dir / "secret.txt")
        (self.project / "linked-directory").symlink_to(secret_dir, target_is_directory=True)
        (self.project / "loop").symlink_to(self.project, target_is_directory=True)
        (self.project / ".env.production").write_text("fixture data")
        (self.project / ".git").write_text("gitdir: ../test-worktree-metadata")
        (self.project / ".relay").mkdir()
        (self.project / ".relay" / "old-result.txt").write_text("old runtime data")
        nested_run = self.project / "custom-runs" / "current"
        code, result = self.review(run_dir=nested_run)
        self.assertEqual(code, 0)
        manifest = json.loads((nested_run / "manifest.json").read_text())
        self.assertEqual([item["path"] for item in manifest["files"]], ["app.py"])
        exclusions = {item["path"]: item["reason"] for item in manifest["excluded"]}
        for excluded in ("linked-file", "linked-directory", "loop", ".env.production", ".git", ".relay", "custom-runs/current"):
            self.assertIn(excluded, exclusions)
        snapshot_file = Path(result["snapshot_path"]) / "app.py"
        self.assertEqual(manifest["files"][0]["sha256"], hashlib.sha256(snapshot_file.read_bytes()).hexdigest())
        self.assertFalse(any(path.is_symlink() for path in Path(result["snapshot_path"]).rglob("*")))
        self.assertFalse((Path(result["snapshot_path"]) / "custom-runs" / "current").exists())

    def test_snapshot_skips_a_run_directory_reached_by_another_path(self):
        run = self.project / "current"
        run.mkdir()
        (run / "runtime.txt").write_text("fixture")
        alias = self.root / "alias"
        alias.symlink_to(run, target_is_directory=True)
        manifest = runner.snapshot_project(self.project, self.root / "copy", alias)
        self.assertEqual([item["path"] for item in manifest["files"]], ["app.py"])

    def test_run_directory_cannot_contain_source_project(self):
        code, result = self.command(self.review_args(run_dir=self.root))
        self.assertEqual(code, 3)
        self.assertIn("must not contain", result["error"])
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.root / "state.json").exists())

    def test_bad_stream_model_error_and_wrong_session_cannot_produce_acceptance(self):
        for scenario in ("bad_json", "model_error", "exit_error", "wrong_session"):
            with self.subTest(scenario=scenario):
                run_dir = self.root / scenario
                code, result = self.review(scenario, run_dir=run_dir)
                self.assertEqual(code, 3)
                self.assertEqual(result["state"], "FAILED")
                self.assertIsNone(result["review"])
                self.assertGreater(Path(result["events_path"]).stat().st_size, 0)
                self.assert_persisted(result)
        self.assertEqual(len([call for call in self.calls() if "-p" in call["args"]]), 4)

    def test_snapshot_rejects_content_change_between_inventory_passes(self):
        original_listdir = os.listdir
        source = self.project / "app.py"
        original_stat = source.stat()
        calls = 0

        def change_before_verification(directory):
            nonlocal calls
            calls += 1
            if calls == 2:
                # Same size and restored mtime: the second content hash still
                # must detect that the fixed snapshot no longer matches source.
                source.write_bytes(source.read_bytes().replace(b"review me", b"changed!!"))
                os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            return original_listdir(directory)

        destination = self.root / "changed-snapshot"
        with mock.patch.object(runner.os, "listdir", side_effect=change_before_verification):
            with self.assertRaisesRegex(runner.RelayError, "changed during snapshot"):
                runner.snapshot_project(self.project, destination, self.run_dir)
        self.assertEqual((destination / "app.py").read_bytes(), b"print('review me')\n")
        self.assertEqual(source.read_bytes(), b"print('changed!!')\n")

    def test_snapshot_rejects_directory_replaced_by_symlink_before_open(self):
        nested = self.project / "nested"
        nested.mkdir()
        (nested / "included.txt").write_text("ordinary source")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside data must not be copied")
        original_open = os.open
        swapped = False

        def replace_directory(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == "nested" and flags & os.O_DIRECTORY and kwargs.get("dir_fd") is not None:
                self.assertFalse(swapped)
                swapped = True
                nested.rename(self.root / "moved-original")
                nested.symlink_to(outside, target_is_directory=True)
            return original_open(path, flags, *args, **kwargs)

        destination = self.root / "raced-snapshot"
        with mock.patch.object(runner.os, "open", side_effect=replace_directory):
            with self.assertRaises((runner.RelayError, OSError)):
                runner.snapshot_project(self.project, destination, self.run_dir)
        self.assertTrue(swapped)
        self.assertFalse(any(path.name == "secret.txt" for path in destination.rglob("*")))

    def test_snapshot_detects_replaced_root_and_removed_empty_directory(self):
        list_entries = os.listdir
        for change in ("root", "empty"):
            source = self.root / change
            source.mkdir()
            (source / "file").write_bytes(b"fixture")
            empty = source / "empty"
            empty.mkdir()
            root_visits = 0
            root_inode = source.stat().st_ino

            def change_on_second_pass(fd):
                nonlocal root_visits
                if os.fstat(fd).st_ino == root_inode:
                    root_visits += 1
                    if root_visits == 2:
                        if change == "root":
                            source.rename(self.root / "old-root")
                            source.mkdir()
                        else:
                            empty.rmdir()
                return list_entries(fd)

            with self.subTest(change=change), mock.patch.object(runner.os, "listdir", side_effect=change_on_second_pass):
                with self.assertRaisesRegex(runner.RelayError, "changed during snapshot"):
                    runner.snapshot_project(source, self.root / (change + "-copy"), self.run_dir)

    def test_valid_explicit_thread_overrides_malformed_environment_identity(self):
        self.env["CODEX_THREAD_ID"] = "invalid-inherited-task"
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["thread_id"], self.thread_id)
        self.assertEqual(result["state"], "COMPLETED")
        self.assert_one_review()

    def test_malformed_inherited_thread_without_explicit_identity_is_clear_error(self):
        self.env["CODEX_THREAD_ID"] = "invalid-inherited-task"
        args = self.review_args()
        position = args.index("--thread-id")
        del args[position:position + 2]
        code, result = self.command(args)
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "FAILED")
        self.assertIn("CODEX_THREAD_ID", result["error"])
        self.assertIn("UUID", result["error"])
        self.assertEqual(self.calls(), [])

    def test_contradictory_pass_fails_but_preserves_full_rejected_review_and_report(self):
        code, result = self.review("contradictory_pass")
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "FAILED")
        self.assertIsNone(result["review"])
        events = [json.loads(line) for line in Path(result["events_path"]).read_text().splitlines()]
        original = events[-1]["structured_output"]
        self.assertEqual(original["verdict"], "PASS")
        self.assertTrue(original["findings"])
        self.assertEqual(result["rejected_review"], original)
        report = Path(result["report_path"]).read_text()
        self.assertIn("Fixture found a reproducible defect.", report)
        self.assertIn("Fix before acceptance.", report)
        self.assertIn("FAILED", report)
        self.assert_one_review()
        self.assert_persisted(result)

    def test_missing_required_cli_capabilities_block_before_review(self):
        # Use --print, the documented long name of the invoked -p option, and
        # every other argv capability. Permission values are checked as well.
        options = ["--print", "--output-format", "--verbose", "--session-id", "--safe-mode",
                   "--tools", "--allowedTools", "--permission-mode", "--no-chrome",
                   "--prompt-suggestions", "--json-schema", "--model", "dontAsk"]
        for index, option in enumerate(options):
            with self.subTest(missing=option):
                previous_calls = len(self.calls())
                self.env["FAKE_CLAUDE_MISSING_FLAG"] = option
                args = self.review_args(run_dir=self.root / f"unsupported-{index}")
                args.extend(["--model", "fixture-model"])
                code, result = self.command(args)
                self.assertEqual(code, 3, result)
                self.assertEqual(result["state"], "FAILED")
                self.assertIsNone(result["review"])
                self.assertFalse(any("-p" in call["args"] for call in self.calls()[previous_calls:]))

    def test_killed_supervisor_becomes_stale_without_cancel_or_result_replay(self):
        self.env.update(FAKE_CLAUDE_SCENARIO="hang", FAKE_CLAUDE_EXIT_ON_PARENT_CHANGE="1",
                        FAKE_CLAUDE_LIFETIME_SECONDS="5")
        process = subprocess.Popen([sys.executable, str(ENTRY), *self.review_args(timeout=10)],
                                   cwd=self.root, env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.calls_file.exists() and any("-p" in call["args"] for call in self.calls()):
                    break
                if process.poll() is not None:
                    self.fail("Supervisor exited before the interruption test")
                time.sleep(0.025)
            else:
                self.fail("Fixture review did not start")
            process.kill()
            process.communicate(timeout=5)
            code, status = self.command(["status", "--run-dir", str(self.run_dir)])
            self.assertEqual(code, 0)
            self.assertEqual(status["state"], "STALE")
            self.assertEqual(status["run_dir"], str(self.run_dir))
            self.assertEqual(status["thread_id"], self.thread_id)
            self.assertTrue(Path(status["events_path"]).exists())
            cancel_code, cancellation = self.command(["cancel", "--run-dir", str(self.run_dir)])
            self.assertEqual(cancel_code, 0)
            self.assertEqual(cancellation["state"], "STALE")
            self.assertFalse(cancellation["cancel_requested"])
            self.assertFalse((self.run_dir / "cancel.requested").exists())
            result_code, result = self.command(["result", "--run-dir", str(self.run_dir)])
            self.assertEqual(result_code, 3)
            self.assertEqual(result["state"], "STALE")
            self.assertEqual(result["run_dir"], str(self.run_dir))
            self.assertTrue(Path(result["events_path"]).exists())
            self.assert_one_review()
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_unexpected_exception_still_returns_json_with_preserved_run_location(self):
        captured = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
             mock.patch.object(runner, "subscription_preflight", return_value={"version": "fixture"}), \
             mock.patch.object(runner, "snapshot_project", side_effect=RuntimeError("unexpected-fixture-failure")), \
             redirect_stdout(captured):
            code = CLI.main(self.review_args())
        result = json.loads(captured.getvalue())
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual(result["run_dir"], str(self.run_dir))
        self.assertIn("unexpected-fixture-failure", json.dumps(result))
        self.assertTrue((self.run_dir / "handoff.md").exists())
        self.assertEqual(self.calls(), [])

    def test_final_persistence_failure_still_returns_json_with_run_location(self):
        original_atomic = runner.atomic_json

        def fail_final_result(path, value):
            if path.name == "result.json":
                raise OSError("fixture-final-write-failure")
            return original_atomic(path, value)

        captured = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
             mock.patch.object(runner, "atomic_json", side_effect=fail_final_result), \
             redirect_stdout(captured):
            code = CLI.main(self.review_args())
        result = json.loads(captured.getvalue())
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["review"]["verdict"], "PASS")
        self.assertIn("fixture-final-write-failure", result["persistence_error"])
        self.assertEqual(result["run_dir"], str(self.run_dir))
        self.assertIn("fixture-final-write-failure", json.dumps(result))
        self.assertTrue(Path(result["events_path"]).exists())
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(runner.read_run(self.run_dir, self.thread_id, final=True), result)
        self.assert_one_review()

    def invoke_in_process(self, args, env=None):
        """Capture the same JSON callback while allowing a mocked UI adapter."""
        captured = io.StringIO()
        with mock.patch.dict(os.environ, env or self.env, clear=True), redirect_stdout(captured):
            code = CLI.main(args)
        return code, json.loads(captured.getvalue())

    def test_cli_defaults_to_desktop_on_with_forty_five_second_timeout(self):
        # The default parser is exercised without launching a reviewer or UI.
        args = self.review_args()
        position = args.index("--desktop")
        del args[position:position + 2]
        result = {"state": "COMPLETED", "review": {"verdict": "PASS"},
                  "desktop": {"state": "REQUESTED"}}
        with mock.patch.object(CLI, "run_review", return_value=result) as review:
            code, callback = self.invoke_in_process(args)
        self.assertEqual(code, 0)
        request = review.call_args.args[0]
        self.assertEqual(request.desktop, "on")
        self.assertEqual(request.desktop_timeout, 45)
        self.assertEqual(callback, result)
        self.assertEqual(self.calls(), [])

    def test_desktop_off_never_calls_transfer_adapter(self):
        with mock.patch.object(runner, "transfer_to_desktop") as transfer:
            code, result = self.invoke_in_process(self.review_args(desktop="off"))
        self.assertEqual(code, 0)
        self.assertEqual(result["desktop"]["state"], "DISABLED")
        transfer.assert_not_called()
        self.assert_one_review()

    def test_desktop_on_transfers_same_session_only_after_review_is_saved(self):
        observed = {}

        def receive(binary, session_id, cwd, run_dir, name, timeout=45, env=None, cancelled=None):
            saved = json.loads((Path(run_dir) / "result.json").read_text())
            self.assertEqual(saved["state"], "COMPLETED")
            self.assertEqual(saved["review"]["verdict"], "PASS")
            self.assertEqual(saved["thread_id"], self.thread_id)
            self.assertEqual(str(cwd), saved["snapshot_path"])
            self.assertEqual(session_id, saved["claude_session_id"])
            self.assertEqual(str(binary), str(self.fake))
            self.assertTrue(name)
            self.assertEqual(timeout, 2)
            observed.update(saved=saved, session_id=session_id)
            return {"state": "REQUESTED", "session_id": session_id,
                    "gui_confirmed": False, "evidence": "Fixture official CLI transfer acknowledgement."}

        with mock.patch.object(runner, "transfer_to_desktop", side_effect=receive) as transfer:
            code, result = self.invoke_in_process(self.review_args(desktop="on", desktop_timeout=2))
        self.assertEqual(code, 0, result)
        transfer.assert_called_once()
        self.assertEqual(result["review"], observed["saved"]["review"])
        self.assertEqual(result["claude_session_id"], observed["session_id"])
        self.assertEqual(result["desktop"]["state"], "REQUESTED")
        self.assertFalse(result["desktop"].get("gui_confirmed", False))
        self.assert_one_review()
        self.assert_persisted(result)

    def test_desktop_failure_or_timeout_preserves_accepted_review_with_exit_four(self):
        for index, state in enumerate(("FAILED", "TIMED_OUT", "NEEDS_ATTENTION", "UNSUPPORTED")):
            with self.subTest(desktop_state=state):
                args = self.review_args(desktop="on", run_dir=self.root / f"desktop-{index}")
                receipt = {"state": state, "error": "Fixture transfer was not completed."}
                with mock.patch.object(runner, "transfer_to_desktop", return_value=receipt) as transfer:
                    code, result = self.invoke_in_process(args)
                self.assertEqual(code, 4, result)
                self.assertEqual(result["state"], "COMPLETED")
                self.assertEqual(result["review"]["verdict"], "PASS")
                self.assertEqual(result["review"]["summary"], "Keep the reviewer’s original findings.")
                self.assertEqual(result["desktop"]["state"], state)
                transfer.assert_called_once()
                self.assert_persisted(result)

    def test_desktop_is_not_started_when_auth_blocks_before_review(self):
        self.env["FAKE_CLAUDE_SCENARIO"] = "auth_denied"
        with mock.patch.object(runner, "transfer_to_desktop") as transfer:
            code, result = self.invoke_in_process(self.review_args(desktop="on"))
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "BLOCKED_AUTH")
        self.assertEqual(result["desktop"]["state"], "NOT_STARTED")
        transfer.assert_not_called()
        self.assertFalse(any("-p" in call["args"] for call in self.calls()))

    def test_desktop_adapter_exception_does_not_discard_finished_review(self):
        with mock.patch.object(runner, "transfer_to_desktop", side_effect=RuntimeError("fixture-transfer-failure")):
            code, result = self.invoke_in_process(self.review_args(desktop="on"))
        self.assertEqual(code, 4, result)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["review"]["verdict"], "PASS")
        self.assertEqual(result["desktop"]["state"], "FAILED")
        self.assertIn("fixture-transfer-failure", json.dumps(result["desktop"]))
        self.assert_one_review()
        self.assert_persisted(result)

    def test_review_protocol_failure_keeps_original_exit_code_if_desktop_also_fails(self):
        self.env["FAKE_CLAUDE_SCENARIO"] = "contradictory_pass"
        with mock.patch.object(runner, "transfer_to_desktop", return_value={"state": "FAILED"}) as transfer:
            code, result = self.invoke_in_process(self.review_args(desktop="on"))
        self.assertEqual(code, 3)
        self.assertEqual(result["state"], "FAILED")
        self.assertIsNone(result["review"])
        self.assertTrue(result["rejected_review"]["findings"])
        self.assertEqual(result["desktop"]["state"], "FAILED")
        transfer.assert_called_once()
        self.assert_one_review()

    def test_manual_desktop_transfer_reuses_saved_session_without_another_review(self):
        _, original = self.review()
        args = ["desktop", "--run-dir", str(self.run_dir), "--desktop-timeout", "2"]

        def receive(binary, session_id, cwd, run_dir, name, timeout=45, env=None, cancelled=None):
            self.assertEqual(str(binary), original["runtime"]["binary"])
            self.assertEqual(session_id, original["claude_session_id"])
            self.assertEqual(str(cwd), original["snapshot_path"])
            self.assertEqual(str(run_dir), str(self.run_dir))
            self.assertEqual(timeout, 2)
            return {"state": "REQUESTED", "gui_confirmed": False}

        with mock.patch.object(runner, "transfer_to_desktop", side_effect=receive) as transfer:
            code, result = self.invoke_in_process(args)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["claude_session_id"], original["claude_session_id"])
        self.assertEqual(result["review"], original["review"])
        self.assertEqual(result["thread_id"], self.thread_id)
        self.assertEqual(result["desktop"]["state"], "REQUESTED")
        transfer.assert_called_once()
        self.assert_one_review()
        self.assert_persisted(result)

    def test_manual_desktop_transfer_from_other_thread_is_rejected_before_adapter(self):
        self.review()
        other_env = dict(self.env, CODEX_THREAD_ID=str(uuid.uuid4()))
        with mock.patch.object(runner, "transfer_to_desktop") as transfer:
            code, result = self.invoke_in_process(["desktop", "--run-dir", str(self.run_dir)], env=other_env)
        self.assertEqual(code, 3)
        self.assertIn("different Codex task", result["error"])
        transfer.assert_not_called()
        self.assert_one_review()


if __name__ == "__main__":
    unittest.main()
