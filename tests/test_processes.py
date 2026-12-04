"""Non-reaping ownership checks and harmless, privately owned process tests."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay.processes import (ProcessCleanupError, _darwin_group_contains_only_leader,
                             child_exited, terminate_group)


class ProcessProtocolTests(unittest.TestCase):
    def process(self):
        process = mock.Mock(spec=subprocess.Popen)
        process.pid = 987654
        process.returncode = None
        process.poll.side_effect = AssertionError("poll must never reap during cleanup")
        return process

    def test_observation_uses_wnowait_and_does_not_reap(self):
        process = self.process()
        exited = SimpleNamespace(si_pid=process.pid)
        with mock.patch("relay.processes.os.waitid", side_effect=[None, exited]) as waitid:
            self.assertFalse(child_exited(process))
            self.assertTrue(child_exited(process))
        self.assertEqual(waitid.call_args_list, [
            mock.call(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT),
            mock.call(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT),
        ])
        process.poll.assert_not_called()
        process.wait.assert_not_called()

    def test_already_reaped_child_never_receives_group_signals(self):
        process = self.process()
        process.returncode = 0
        with mock.patch("relay.processes.os.waitid") as waitid, mock.patch("relay.processes.os.killpg") as killpg:
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        waitid.assert_not_called()
        killpg.assert_not_called()
        process.wait.assert_not_called()

    def test_externally_reaped_child_never_receives_group_signals(self):
        process = self.process()
        with mock.patch("relay.processes.os.waitid", side_effect=ChildProcessError), mock.patch("relay.processes.os.killpg") as killpg:
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        killpg.assert_not_called()
        process.wait.assert_not_called()

    def test_unrelated_group_is_never_signalled(self):
        process = self.process()
        with mock.patch("relay.processes.os.waitid", return_value=None), mock.patch("relay.processes.os.getpgid", return_value=987653), mock.patch("relay.processes.os.killpg") as killpg:
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        killpg.assert_not_called()
        process.wait.assert_not_called()

    def test_exited_leader_is_retained_until_all_group_signals_finish(self):
        process = self.process()
        actions = []

        def observe(*args):
            actions.append("observe")
            self.assertIsNone(process.returncode)
            process.wait.assert_not_called()
            return SimpleNamespace(si_pid=process.pid)

        def send_group(pid, sig):
            self.assertEqual(pid, process.pid)
            process.wait.assert_not_called()
            process.poll.assert_not_called()
            actions.append(sig)

        def reap(*, timeout):
            self.assertEqual(timeout, 5)
            self.assertEqual(actions, ["observe", signal.SIGTERM, "observe", signal.SIGKILL])
            actions.append("reap")
            process.returncode = 0
            return 0

        process.wait.side_effect = reap
        with mock.patch("relay.processes.os.waitid", side_effect=observe), mock.patch("relay.processes.os.getpgid", return_value=process.pid), mock.patch("relay.processes.os.killpg", side_effect=send_group), mock.patch("relay.processes._GRACE_SECONDS", 0):
            self.assertEqual(terminate_group(process), 0)
        process.wait.assert_called_once_with(timeout=5)
        self.assertEqual(actions[-1], "reap")

    def test_ownership_is_rechecked_before_kill(self):
        process = self.process()
        with mock.patch("relay.processes.os.waitid", side_effect=[None, ChildProcessError]), mock.patch("relay.processes.os.getpgid", return_value=process.pid), mock.patch("relay.processes.os.killpg") as killpg, mock.patch("relay.processes._GRACE_SECONDS", 0):
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        killpg.assert_called_once_with(process.pid, signal.SIGTERM)
        process.wait.assert_not_called()

    def test_macos_exited_leader_does_not_require_getpgid_to_remain_visible(self):
        process = self.process()
        process.wait.return_value = 0
        with mock.patch("relay.processes.os.waitid", return_value=SimpleNamespace(si_pid=process.pid)), mock.patch("relay.processes.os.getpgid", side_effect=ProcessLookupError) as getpgid, mock.patch("relay.processes.os.killpg") as killpg, mock.patch("relay.processes._GRACE_SECONDS", 0):
            self.assertEqual(terminate_group(process), 0)
        getpgid.assert_not_called()
        self.assertEqual(killpg.call_args_list, [mock.call(process.pid, signal.SIGTERM), mock.call(process.pid, signal.SIGKILL)])

    def test_exit_between_observation_and_getpgid_is_confirmed_without_reaping(self):
        process = self.process()
        process.wait.return_value = 0
        exited = SimpleNamespace(si_pid=process.pid)
        with mock.patch("relay.processes.os.waitid", side_effect=[None, exited, exited]), mock.patch("relay.processes.os.getpgid", side_effect=ProcessLookupError), mock.patch("relay.processes.os.killpg") as killpg, mock.patch("relay.processes._GRACE_SECONDS", 0):
            self.assertEqual(terminate_group(process), 0)
        self.assertEqual(killpg.call_count, 2)
        process.wait.assert_called_once_with(timeout=5)

    def test_missing_group_is_reaped_without_an_unnecessary_kill(self):
        process = self.process()
        process.wait.return_value = 0
        with mock.patch("relay.processes.os.waitid", return_value=SimpleNamespace(si_pid=process.pid)), mock.patch("relay.processes.os.getpgid", return_value=process.pid), mock.patch("relay.processes.os.killpg", side_effect=ProcessLookupError) as killpg, mock.patch("relay.processes.time.sleep") as sleep:
            self.assertEqual(terminate_group(process), 0)
        killpg.assert_called_once_with(process.pid, signal.SIGTERM)
        sleep.assert_not_called()
        process.wait.assert_called_once_with(timeout=5)

    def test_exit_status_can_lag_missing_getpgid_without_reaping_early(self):
        process = self.process()
        process.wait.return_value = 0
        exited = SimpleNamespace(si_pid=process.pid)
        with mock.patch("relay.processes.os.waitid", side_effect=[None, None, None, exited, exited]), mock.patch("relay.processes.os.getpgid", side_effect=ProcessLookupError), mock.patch("relay.processes.os.killpg") as killpg, mock.patch("relay.processes._GRACE_SECONDS", 0):
            self.assertEqual(terminate_group(process), 0)
        self.assertEqual(killpg.call_count, 2)
        process.wait.assert_called_once_with(timeout=5)
        process.poll.assert_not_called()

    def test_missing_group_without_confirmed_exit_never_receives_signals(self):
        process = self.process()
        with mock.patch("relay.processes.os.waitid", return_value=None), mock.patch("relay.processes.os.getpgid", side_effect=ProcessLookupError), mock.patch("relay.processes.os.killpg") as killpg:
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        killpg.assert_not_called()
        process.wait.assert_not_called()

    def test_permission_error_is_not_treated_as_a_missing_group(self):
        process = self.process()
        with mock.patch("relay.processes.os.waitid", return_value=None), mock.patch("relay.processes.os.getpgid", return_value=process.pid), mock.patch("relay.processes.os.killpg", side_effect=PermissionError), mock.patch("relay.processes._darwin_group_contains_only_leader", return_value=False):
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        process.wait.assert_not_called()

    def test_darwin_zombie_only_group_permission_error_can_be_reaped(self):
        process = self.process()
        process.wait.return_value = 0
        with mock.patch("relay.processes.os.waitid", return_value=SimpleNamespace(si_pid=process.pid)), mock.patch("relay.processes.os.killpg", side_effect=PermissionError) as killpg, mock.patch("relay.processes._darwin_group_contains_only_leader", return_value=True):
            self.assertEqual(terminate_group(process), 0)
        killpg.assert_called_once_with(process.pid, signal.SIGTERM)
        process.wait.assert_called_once_with(timeout=5)

    def test_darwin_group_query_requires_exactly_the_reserved_leader(self):
        process = self.process()
        for members, accepted in (([process.pid], True), ([process.pid, process.pid + 1], False), ([], False)):
            def query(kind, group, buffer, size):
                self.assertEqual((kind, group), (2, process.pid))
                for index, member in enumerate(members):
                    buffer[index] = member
                return len(members) * 4

            library = SimpleNamespace(proc_listpids=mock.Mock(side_effect=query))
            with self.subTest(members=members), mock.patch("relay.processes.sys.platform", "darwin"), mock.patch("relay.processes.os.waitid", return_value=SimpleNamespace(si_pid=process.pid)), mock.patch("ctypes.CDLL", return_value=library):
                self.assertEqual(_darwin_group_contains_only_leader(process), accepted)
        process.wait.assert_not_called()

    def test_darwin_query_failure_never_establishes_successful_cleanup(self):
        process = self.process()
        with mock.patch("relay.processes.sys.platform", "darwin"), mock.patch("relay.processes.os.waitid", return_value=SimpleNamespace(si_pid=process.pid)), mock.patch("ctypes.CDLL", side_effect=OSError("unavailable")):
            self.assertFalse(_darwin_group_contains_only_leader(process))
        library = SimpleNamespace(proc_listpids=mock.Mock(return_value=-1))
        with mock.patch("relay.processes.sys.platform", "darwin"), mock.patch("relay.processes.os.waitid", return_value=SimpleNamespace(si_pid=process.pid)), mock.patch("ctypes.CDLL", return_value=library):
            self.assertFalse(_darwin_group_contains_only_leader(process))

    def test_interruption_still_kills_then_reaps_before_propagation(self):
        process = self.process()
        process.wait.return_value = -signal.SIGKILL
        with mock.patch("relay.processes.os.waitid", return_value=None), mock.patch("relay.processes.os.getpgid", return_value=process.pid), mock.patch("relay.processes.os.killpg") as killpg, mock.patch("relay.processes.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                terminate_group(process)
        self.assertEqual(killpg.call_args_list, [mock.call(process.pid, signal.SIGTERM), mock.call(process.pid, signal.SIGKILL)])
        process.wait.assert_called_once_with(timeout=5)

    def test_final_reap_timeout_is_reported_without_more_group_signals(self):
        process = self.process()
        process.wait.side_effect = subprocess.TimeoutExpired("owned-child", 5)
        with mock.patch("relay.processes.os.waitid", return_value=None), mock.patch("relay.processes.os.getpgid", return_value=process.pid), mock.patch("relay.processes.os.killpg") as killpg, mock.patch("relay.processes._GRACE_SECONDS", 0):
            with self.assertRaises(ProcessCleanupError):
                terminate_group(process)
        self.assertEqual(killpg.call_count, 2)
        process.wait.assert_called_once_with(timeout=5)


@unittest.skipUnless(hasattr(os, "waitid") and hasattr(os, "WNOWAIT"), "requires POSIX non-reaping waitid")
class RealProcessTests(unittest.TestCase):
    def spawn(self, script):
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", script],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.addCleanup(self.cleanup, process)
        return process

    @staticmethod
    def cleanup(process):
        # The tests create no grandchildren. Emergency cleanup addresses this
        # still-owned direct child only, never a potentially reused group ID.
        if process.returncode is None:
            try:
                os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                pass
            else:
                os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()

    def test_normal_exit_remains_unreaped_until_group_cleanup(self):
        process = self.spawn("print('ready', flush=True)")
        self.assertEqual(process.stdout.readline().strip(), "ready")
        deadline = time.monotonic() + 5
        while not child_exited(process):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertIsNone(process.returncode)
        self.assertEqual(terminate_group(process), 0)
        self.assertEqual(process.returncode, 0)
        with self.assertRaises(ChildProcessError):
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)

    def test_timeout_cleanup_kills_a_term_ignoring_child_and_reaps_it(self):
        process = self.spawn("import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)")
        self.assertEqual(process.stdout.readline().strip(), "ready")
        self.assertFalse(child_exited(process))
        started = time.monotonic()
        self.assertEqual(terminate_group(process), -signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        with self.assertRaises(ChildProcessError):
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


if __name__ == "__main__":
    unittest.main()
