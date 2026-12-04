"""Observe and terminate a privately owned child group without PID reuse races.

The caller must spawn with ``start_new_session=True`` and must not call poll,
wait, communicate, or another reaper until ``terminate_group`` returns. Keeping
an exited leader unreaped reserves its PID throughout the group-signal phase.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time


class ProcessCleanupError(RuntimeError):
    """The child/group cannot be safely identified or fully reaped."""


_GRACE_SECONDS = 2.0
_REAP_TIMEOUT_SECONDS = 5.0


def _darwin_group_contains_only_leader(process: subprocess.Popen) -> bool:
    """Resolve Darwin's EPERM for a group whose sole member is a zombie.

    The SDK's PROC_PGRP_ONLY query includes zombies. Accepting only the exact
    reserved leader PID avoids mistaking an inaccessible living member for a
    successfully terminated group. This reads process metadata only.
    """
    if sys.platform != "darwin" or not child_exited(process):
        return False
    import ctypes

    try:
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        list_pids = library.proc_listpids
        list_pids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        list_pids.restype = ctypes.c_int
        for capacity in (256, 1024, 4096, 16384):
            buffer = (ctypes.c_int * capacity)()
            ctypes.set_errno(0)
            size = list_pids(2, process.pid, buffer, ctypes.sizeof(buffer))
            if size <= 0 or ctypes.get_errno() or size % ctypes.sizeof(ctypes.c_int):
                return False
            if size >= ctypes.sizeof(buffer):
                continue
            members = set(buffer[:size // ctypes.sizeof(ctypes.c_int)])
            return members == {process.pid} and child_exited(process)
    except (OSError, AttributeError):
        return False
    return False


def child_exited(process: subprocess.Popen) -> bool:
    """Observe exit while leaving this direct child's wait status unreaped.

    A previously reaped or externally reaped process is an error: its former
    PID no longer gives this module authority to signal a process group.
    """
    if process.returncode is not None:
        raise ProcessCleanupError("Child was already reaped; refusing to use its former PID.")
    if type(process.pid) is not int or process.pid <= 0 or process.pid == os.getpid():
        raise ProcessCleanupError("Invalid child PID; group operations are not allowed.")
    try:
        status = os.waitid(
            os.P_PID,
            process.pid,
            os.WEXITED | os.WNOHANG | os.WNOWAIT,
        )
    except ChildProcessError as exc:
        raise ProcessCleanupError("PID is not an unreaped direct child; refusing group signals.") from exc
    except (OSError, AttributeError) as exc:
        raise ProcessCleanupError("Cannot observe the child without reaping it.") from exc
    if status is None or status.si_pid == 0:
        return False
    if status.si_pid != process.pid:
        raise ProcessCleanupError("waitid returned a different child PID.")
    return True


def _signal_owned_group(process: subprocess.Popen, sig: int) -> bool:
    # Repeat the non-reaping ownership check immediately before every signal.
    exited = child_exited(process)
    group = process.pid
    if not exited:
        try:
            group = os.getpgid(process.pid)
        except ProcessLookupError as exc:
            # macOS removes getpgid visibility at exit, before the wait status
            # is exposed by waitid. Observe that short transition without
            # releasing the PID or guessing ownership from a stale number.
            deadline = time.monotonic() + 0.1
            while not child_exited(process):
                if time.monotonic() >= deadline:
                    raise ProcessCleanupError("Cannot confirm the child process group's identity.") from exc
                time.sleep(0.005)
        except OSError as exc:
            raise ProcessCleanupError("Cannot confirm the child process group's identity.") from exc
    # For an exited direct child, getpgid is unavailable on macOS. The caller's
    # start_new_session contract fixes its group at PID; WNOWAIT keeps that ID
    # reserved even while surviving group members outlive their leader.
    if group != process.pid:
        raise ProcessCleanupError("Child does not lead its own process group; refusing group signals.")
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        # The leader is still ours and unreaped; no live group member remains.
        return False
    except PermissionError as exc:
        # Darwin reports EPERM (not ESRCH) when the only group member is an
        # unreaped zombie. Do not swallow EPERM for groups with other members.
        if _darwin_group_contains_only_leader(process):
            return False
        raise ProcessCleanupError("Could not signal the owned child process group.") from exc
    except OSError as exc:
        raise ProcessCleanupError("Could not signal the owned child process group.") from exc
    return True


def _reap_last(process: subprocess.Popen) -> int:
    # No group signal may follow this call: process.wait releases the PID.
    try:
        return process.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, ChildProcessError, OSError) as exc:
        raise ProcessCleanupError("Could not reap the terminated child within five seconds.") from exc


def terminate_group(process: subprocess.Popen) -> int:
    """TERM, allow up to two seconds, KILL remaining members, then reap once.

    This is also the normal-completion path: an exited leader can still have
    living descendants in its group. Never pre-reap it to check completion.
    The integer return value is the child's actual exit code.
    """
    signalled = _signal_owned_group(process, signal.SIGTERM)
    interruption: BaseException | None = None
    if signalled:
        try:
            # Do not wait/poll for the leader here. It must retain its PID even
            # when it has already exited, until the last group signal is sent.
            deadline = time.monotonic() + _GRACE_SECONDS
            while (remaining := deadline - time.monotonic()) > 0:
                time.sleep(remaining)
        except BaseException as exc:
            # Cancellation must still clean the group before propagating.
            interruption = exc
        _signal_owned_group(process, signal.SIGKILL)
    exit_code = _reap_last(process)
    if interruption is not None:
        raise interruption
    return exit_code
