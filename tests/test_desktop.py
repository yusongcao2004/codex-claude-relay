"""Desktop handoff protocol tests using only a local fake PTY executable."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay.desktop import MAX_LOG_BYTES, _DesktopTerminal, _progress, _prior_receipt, transfer_to_desktop


SESSION = str(uuid.UUID(int=1))
OTHER_SESSION = str(uuid.UUID(int=2))
FAKE_PROGRAM = r'''
import json, os, sys, time
from pathlib import Path
mode = os.environ.get("FAKE_DESKTOP_MODE", "success")
audit = Path(os.environ["FAKE_DESKTOP_AUDIT"])
with audit.open("a") as out:
    out.write(json.dumps({"argv": sys.argv[1:], "tty": [sys.stdin.isatty(), sys.stdout.isatty(), sys.stderr.isatty()]}) + "\n")
if mode in ("trust", "repeat_trust", "partial_trust", "different_path", "later_prompt"):
    path = str(Path.cwd())
    if mode == "different_path":
        path += "-other"
    print("\x1b[2GAccessing\x1b[12Gworkspace:", flush=True)
    print(path[:45] + "\n" + path[45:], flush=True)
    print("Quick safety check: Is this a project you created or one you trust?", flush=True)
    print("Claude Code’ll be able to read, edit, and execute files here.", flush=True)
    print("Security guide\n❯ 1. Yes, I trust this folder", flush=True)
    if mode != "partial_trust":
        print("  2. No, exit", flush=True)
    print("Enter to confirm · Esc to cancel", flush=True)
    if mode == "later_prompt":
        print("Continue (y/n)", flush=True)
    typed = sys.stdin.readline()
    with audit.open("a") as out: out.write(json.dumps({"input": typed}) + "\n")
    if typed != "\n": sys.exit(31)
    if mode == "repeat_trust":
        print("Enter to confirm · Esc to cancel", flush=True)
        sys.stdin.readline()
        sys.exit(32)
elif mode == "unknown_prompt":
    print("Do you want to sign in with another account? [y/n]", flush=True)
    typed = sys.stdin.readline()
    with audit.open("a") as out: out.write(json.dumps({"input": typed}) + "\n")
    sys.exit(33)
elif mode == "hang":
    print("Checking for Claude Desktop…", flush=True)
    time.sleep(30)
elif mode == "overflow":
    os.write(1, b"x" * (1024 * 1024 + 4096))
    time.sleep(30)
elif mode == "missing_session":
    print("No conversation found with session ID: " + sys.argv[2], flush=True)
    sys.exit(0)
elif mode == "auth_error":
    print("Authentication error: login required", flush=True)
    sys.exit(0)
elif mode in ("history", "quoted_progress"):
    print("Error: this is a quoted finding from the previous review.", flush=True)
    print("Would you like to fix this?", flush=True)
    print("Documentation: /desktop displays 'Checking for Claude Desktop…' then 'Opening Claude Desktop…'.", flush=True)
    print("The source contains the text Unknown slash command: desktop.", flush=True)
    if mode == "quoted_progress": sys.exit(0)
    time.sleep(0.3)
if mode == "ansi_spinner":
    print("\x1b[2G✳\x1b[5GChecking for Claude Desktop…", flush=True)
    print("\x1b[1A\x1b[2K\x1b[2G✻\x1b[5GOpening Claude Desktop…", flush=True)
    print("\x1b[2G✽", flush=True)
    sys.exit(0)
if mode == "ansi_incremental":
    # Construct two status frames. Reuse the e at column three in the second.
    sys.stdout.write("\x1b[3;1HChecking for Claude Desktop…\x1b[K"
                     "\rOp\x1b[4Gning Claude Desktop…\x1b[K\x1b[?1049l")
    sys.stdout.flush()
    sys.exit(0)
print("Checking for Claude Desktop…", flush=True)
if mode != "no_open_signal":
    print("Opening Claude Desktop…", flush=True)
if mode == "unknown_command":
    print("Unknown slash command: desktop", flush=True)
print("PRIVATE TRANSCRIPT CONTENT", flush=True)
sys.exit(9 if mode == "nonzero" else 0)
'''


@unittest.skipUnless(os.name == "posix", "requires local POSIX PTYs")
class DesktopTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="relay-desktop-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.run_dir = self.base / "run with spaces"
        self.cwd = self.run_dir / "snapshot"
        self.cwd.mkdir(parents=True)
        self.binary = self.base / "fake desktop"
        self.binary.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(FAKE_PROGRAM), encoding="utf-8")
        self.binary.chmod(0o700)
        self.audit = self.base / "audit.jsonl"
        self.environment = {"PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
                            "PYTHONDONTWRITEBYTECODE": "1", "FAKE_DESKTOP_AUDIT": str(self.audit)}
        patcher = mock.patch("relay.processes._GRACE_SECONDS", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    def transfer(self, mode="success", **overrides):
        options = dict(binary=str(self.binary), session_id=SESSION, cwd=self.cwd,
                       run_dir=self.run_dir, name="Claude’s review for this round", timeout=3,
                       env={**self.environment, "FAKE_DESKTOP_MODE": mode})
        options.update(overrides)
        # These tests launch only the fake executable, including on POSIX CI.
        with mock.patch("relay.desktop.sys.platform", "darwin"):
            return transfer_to_desktop(**options)

    def audit_rows(self):
        return [json.loads(line) for line in self.audit.read_text().splitlines()]

    def test_success_requires_official_open_signal_and_records_no_gui_claim(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = self.transfer()
        self.assertEqual(result["state"], "REQUESTED")
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["open_signal_observed"])
        self.assertFalse(result["gui_verified"])
        self.assertEqual(output.getvalue(), "")
        rows = self.audit_rows()
        self.assertEqual(rows[0]["tty"], [True, True, True])
        args = rows[0]["argv"]
        self.assertNotIn("-p", args)
        self.assertNotIn("--print", args)
        self.assertEqual(args[-1], "/desktop")
        self.assertEqual(args[args.index("--resume") + 1], SESSION)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertNotIn("--ax-screen-reader", args)
        self.assertEqual(args[args.index("--name") + 1], "Claude’s review for this round")
        for path in (Path(result["log_path"]), Path(result["receipt_path"])):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn("PRIVATE TRANSCRIPT", Path(result["log_path"]).read_text())

    def test_complete_official_prompt_confirms_only_own_snapshot_once(self):
        result = self.transfer("trust")
        self.assertEqual(result["state"], "REQUESTED", result)
        self.assertTrue(result["trust_confirmed"])
        inputs = [row["input"] for row in self.audit_rows() if "input" in row]
        self.assertEqual(inputs, ["\n"])

    def test_fixture_runs_with_the_selected_python_in_a_path_with_spaces(self):
        executable_dir = self.base / "python with spaces"
        executable_dir.mkdir()
        launcher = executable_dir / "python3"
        launcher.write_text('#!/bin/sh\n: > "$SELECTION_MARKER"\nexec "$TEST_PYTHON" "$@"\n')
        launcher.chmod(0o700)
        marker = self.base / "selected"
        env = {**self.environment, "PATH": str(executable_dir) + os.pathsep + os.defpath,
               "TEST_PYTHON": sys.executable, "SELECTION_MARKER": str(marker)}
        self.assertEqual(self.transfer(env=env)["state"], "REQUESTED")
        self.assertTrue(marker.is_file())

    def test_partial_trust_prompt_never_receives_enter(self):
        result = self.transfer("partial_trust")
        self.assertEqual(result["state"], "NEEDS_ATTENTION")
        self.assertFalse(result["trust_confirmed"])
        self.assertFalse(any("input" in row for row in self.audit_rows()))

    def test_known_prompt_for_another_directory_is_not_automatically_approved(self):
        outside = self.base / "original-project"
        outside.mkdir()
        result = self.transfer("trust", cwd=outside)
        self.assertEqual(result["state"], "NEEDS_ATTENTION")
        self.assertFalse(result["trust_confirmed"])
        self.assertFalse(any("input" in row for row in self.audit_rows()))

    def test_unknown_or_repeated_prompt_never_receives_another_confirmation(self):
        for mode in ("unknown_prompt", "repeat_trust"):
            with self.subTest(mode=mode):
                self.audit.unlink(missing_ok=True)
                result = self.transfer(mode)
                self.assertEqual(result["state"], "NEEDS_ATTENTION")
                inputs = [row["input"] for row in self.audit_rows() if "input" in row]
                self.assertEqual(inputs, ["\n"] if mode == "repeat_trust" else [])

    def test_only_the_current_confirmation_for_the_exact_displayed_path_is_accepted(self):
        for mode in ("different_path", "later_prompt"):
            result = self.transfer(mode)
            self.assertEqual(result["state"], "NEEDS_ATTENTION", mode)
            self.assertFalse(result["trust_confirmed"])
        self.assertFalse(any("input" in row for row in self.audit_rows()))

    def test_missing_session_auth_unknown_command_and_nonzero_are_never_requested(self):
        for mode in ("missing_session", "auth_error", "unknown_command", "nonzero", "no_open_signal", "quoted_progress"):
            with self.subTest(mode=mode):
                result = self.transfer(mode)
                self.assertEqual(result["state"], "FAILED", result)

    def test_resumed_history_is_not_mistaken_for_live_cli_errors_or_prompts(self):
        result = self.transfer("history")
        self.assertEqual(result["state"], "REQUESTED", result)
        self.assertFalse(result["trust_confirmed"])
        self.assertFalse(any("input" in row for row in self.audit_rows()))

    def test_known_claude_spinner_and_column_positioning_are_supported(self):
        result = self.transfer("ansi_spinner")
        self.assertEqual(result["state"], "REQUESTED", result)

    def test_incremental_progress_pattern_reconstructs_opening(self):
        result = self.transfer("ansi_incremental")
        self.assertEqual(result["state"], "REQUESTED", result)
        raw = Path(result["log_path"]).read_bytes()
        self.assertNotIn(b"Opening", raw)
        terminal = _DesktopTerminal()
        for byte in raw:  # UTF-8 and CSI boundaries may split anywhere on a PTY.
            terminal.feed(bytes([byte]))
        self.assertEqual(terminal.result(), (True, False))

    def test_rendered_progress_rejects_history_quotes_and_ignores_osc_titles(self):
        raw = ("\x1b[2J\x1b[1;1H> Checking for Claude Desktop…\r\n"
               "> Opening Claude Desktop…\r\n"
               "\x1b]0;Checking for Claude Desktop…\nOpening Claude Desktop…\x07"
               "Documentation: Checking for Claude Desktop…\r\n"
               "Documentation: Opening Claude Desktop…\r\n").encode()
        self.assertEqual(_progress(raw), (False, False))

    def test_cursor_moves_erase_and_late_cli_error_keep_failure(self):
        raw = ("\x1b[3;2f✳ Checking for Claude Desktop…\x1b[K"
               "\x1b[1B\x1b[3C\x1b[4D\rOpening Claude Desktop…\x1b[K"
               "\x1b[1A\x1b[2K\x1b[1B\x1b[1G\x1b[2K"
               "Unable to open Claude Desktop\r\n\x1b[J").encode()
        self.assertEqual(_progress(raw), (True, True))

    def test_timeout_cleans_up_and_preserves_private_log(self):
        result = self.transfer("hang", timeout=0.15)
        self.assertEqual(result["state"], "TIMED_OUT")
        self.assertIsNotNone(result["exit_code"])
        self.assertTrue(Path(result["log_path"]).exists())

    def test_cancellation_before_launch_and_during_transfer(self):
        result = self.transfer(cancelled=lambda: True)
        self.assertEqual(result["state"], "CANCELLED")
        self.assertFalse(self.audit.exists())
        start = time.monotonic()
        result = self.transfer("hang", cancelled=lambda: time.monotonic() - start > 0.15)
        self.assertEqual(result["state"], "CANCELLED")
        self.assertIsNotNone(result["exit_code"])

    def test_pty_log_limit_is_enforced_before_receipt_success(self):
        # The real grace is important for Darwin's large-PTY-buffer teardown;
        # unlike small fixtures, this one must not shorten it to 10 ms.
        with mock.patch("relay.processes._GRACE_SECONDS", 2):
            result = self.transfer("overflow", timeout=10)
        self.assertEqual(result["state"], "FAILED")
        self.assertIn("1 MiB", result["error"])
        self.assertLessEqual(Path(result["log_path"]).stat().st_size, MAX_LOG_BYTES)

    def test_successful_receipt_is_idempotent_and_releases_its_lock(self):
        original = self.transfer()
        with mock.patch("relay.desktop.subprocess.Popen", side_effect=AssertionError("duplicate transfer")):
            self.assertEqual(self.transfer(), original)
            self.assertEqual(self.transfer(), original)
        self.assertEqual(len(self.audit_rows()), 1)

    def test_mismatched_receipt_is_rejected_without_overwriting_it(self):
        original = self.transfer()
        stored = (self.run_dir / "desktop-transfer.json").read_bytes()
        with mock.patch("relay.desktop.subprocess.Popen", side_effect=AssertionError("wrong-session transfer")):
            result = self.transfer(session_id=OTHER_SESSION)
        self.assertEqual(result["state"], "FAILED")
        self.assertEqual((self.run_dir / "desktop-transfer.json").read_bytes(), stored)
        self.assertEqual(self.transfer(), original)

    def test_receipt_requires_a_regular_file_and_an_integer_exit_code(self):
        path = self.run_dir / "desktop-transfer.json"
        path.mkdir()
        with self.assertRaisesRegex(ValueError, "regular file"):
            _prior_receipt(path, SESSION, self.cwd)
        path.rmdir()
        self.transfer()
        receipt = json.loads(path.read_text())
        receipt["exit_code"] = False
        path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "successful CLI evidence"):
            _prior_receipt(path, SESSION, self.cwd)

    def test_concurrent_call_never_starts_another_transfer(self):
        import fcntl

        lock = os.open(self.run_dir / ".desktop-transfer.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch("relay.desktop.subprocess.Popen", side_effect=AssertionError("concurrent transfer")):
                self.assertEqual(self.transfer()["state"], "NEEDS_ATTENTION")
        finally:
            os.close(lock)
        self.assertEqual(self.transfer()["state"], "REQUESTED")

    def test_invalid_input_never_launches_a_process(self):
        invalid = ({"session_id": "oops"}, {"session_id": SESSION.replace("-", "")},
                   {"timeout": True}, {"timeout": float("nan")}, {"timeout": 0},
                   {"timeout": 121},
                   {"name": ""}, {"name": "bad\ncommand"}, {"cwd": self.base / "missing"})
        with mock.patch("relay.desktop.subprocess.Popen", side_effect=AssertionError("invalid launch")):
            for values in invalid:
                with self.subTest(values=values):
                    self.assertEqual(self.transfer(**values)["state"], "FAILED")

    def test_non_macos_platform_is_unsupported_without_a_process(self):
        with mock.patch("relay.desktop.sys.platform", "win32"), mock.patch("relay.desktop.subprocess.Popen", side_effect=AssertionError("unsupported launch")):
            result = transfer_to_desktop(str(self.binary), SESSION, self.cwd, self.run_dir, "review")
        self.assertEqual(result["state"], "UNSUPPORTED")


if __name__ == "__main__":
    unittest.main()
