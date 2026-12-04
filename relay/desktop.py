"""Request the official CLI's local /desktop handoff, without model prompts.

REQUESTED records CLI evidence only. It never establishes GUI visibility or a
displayed title. A caller may explicitly retry a failed receipt; there is no
automatic retry, API fallback, or access to Claude's private session database.
"""
from __future__ import annotations

import errno
import codecs
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import time
import uuid
import unicodedata
from datetime import datetime, timezone
from typing import Callable

try:
    import fcntl
    import termios
except ImportError:  # Windows is explicitly unsupported by this version.
    fcntl = termios = None

from .processes import ProcessCleanupError, child_exited, terminate_group


MAX_LOG_BYTES = 1024 * 1024
_CONTROL_WINDOW_BYTES = 32 * 1024
_PROMPT_SETTLE_SECONDS = 0.2
_ANSI_OSC = re.compile(r"\x1b\].*?(?:\x07|\x1b\\)", re.DOTALL)
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_TRUST_QUESTION = "quick safety check: is this a project you created or one you trust?"
_ERROR_PATTERNS = (
    r"unknown (?:slash )?command",
    r"(?:no|cannot find|could not find|missing) (?:saved )?(?:conversation|session)(?: found)?",
    r"session (?:not found|does not exist|could not be found)",
    r"(?:authentication|login|oauth) (?:error|failed|failure|required)",
    r"(?:please|must) (?:log|sign) in",
    r"not (?:logged|signed) in",
    r"invalid api key",
    r"(?:failed|unable) to (?:open|launch|find|start) claude desktop",
    r"claude desktop (?:is )?not (?:installed|found|available)",
)
_CHECKING = re.compile(r"[✳✻✽✶⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏ ]*checking for claude desktop(?:…|\.{3})?", re.I)
_OPENING = re.compile(r"[✳✻✽✶⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏ ]*opening claude desktop(?:…|\.{3})?", re.I)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _terminal_lines(raw: bytes) -> list[str]:
    raw = raw[-_CONTROL_WINDOW_BYTES:]
    text = _ANSI_OSC.sub("", raw.decode("utf-8", errors="replace"))

    def cursor_space(match):
        code = match.group()[-1]
        if code in "ABEFHfJK":
            return "\n"
        return "" if code in "mhl" else " "

    text = _ANSI_CSI.sub(cursor_space, text).replace("\r", "\n")
    return [re.sub(r"[ \t]+", " ", line).strip().casefold()
            for line in text.splitlines() if line.strip()]


class _DesktopTerminal:
    """Bounded rendering for the CLI's local progress, including cursor edits.

    This is deliberately a 40 x 120 status observer, not a terminal emulator.
    Only changed rows are inspected, so old transcript lines are not rescanned
    when the local command starts. OSC titles and other escape payloads never
    become evidence. A complete Checking line must precede a complete Opening.
    """

    def __init__(self):
        self.rows, self.columns = 40, 120
        self.screen = [[" "] * self.columns for _ in range(self.rows)]
        self.row = self.column = 0
        self.dirty = False
        self.checking = self.opening = self.error = False
        self.mode, self.sequence = "text", ""
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def _observe(self):
        if not self.dirty:
            return
        line = "".join(self.screen[self.row]).strip().casefold()
        if _CHECKING.fullmatch(line):
            self.checking = True
        elif self.checking and _OPENING.fullmatch(line):
            self.opening = True
        elif self.checking and any(re.search(pattern, line) for pattern in _ERROR_PATTERNS):
            self.error = True
        self.dirty = False

    def _down(self):
        if self.row == self.rows - 1:
            self.screen.pop(0)
            self.screen.append([" "] * self.columns)
        else:
            self.row += 1

    def _csi(self, sequence: str):
        code, body = sequence[-1], sequence[:-1]
        # Private modes, SGR, and keyboard modes do not print text. Switching
        # screen buffers clears the bounded grid after observing its last row.
        if body.startswith("?"):
            if body == "?1049" and code in "hl":
                self.screen = [[" "] * self.columns for _ in range(self.rows)]
                self.row = self.column = 0
            return
        if not re.fullmatch(r"[0-9;]*", body):
            return
        values = [int(value or 0) for value in body.split(";")]
        amount = values[0] or 1
        if code in "Hf":
            self.row = min(self.rows - 1, amount - 1)
            self.column = min(self.columns - 1, (values[1] or 1) - 1) if len(values) > 1 else 0
        elif code == "G":
            self.column = min(self.columns - 1, amount - 1)
        elif code in "AB":
            self.row = max(0, min(self.rows - 1, self.row + (amount if code == "B" else -amount)))
        elif code in "CD":
            self.column = max(0, min(self.columns - 1, self.column + (amount if code == "C" else -amount)))
        elif code in "KJ":
            variant = values[0]
            if variant not in (0, 1, 2, 3):
                return
            if code == "J" and variant in (2, 3):
                self.screen = [[" "] * self.columns for _ in range(self.rows)]
            else:
                start = 0 if variant in (1, 2) else min(self.column, self.columns)
                end = min(self.column + 1, self.columns) if variant == 1 else self.columns
                self.screen[self.row][start:end] = [" "] * (end - start)
                if code == "J":
                    affected = range(self.row) if variant == 1 else range(self.row + 1, self.rows)
                    for row in affected:
                        self.screen[row] = [" "] * self.columns
            self.dirty = True

    def feed(self, raw: bytes):
        for char in self.decoder.decode(raw):
            if self.mode == "osc":
                if char == "\x07":
                    self.mode = "text"
                elif char == "\x1b":
                    self.mode = "osc_escape"
                continue
            if self.mode == "osc_escape":
                self.mode = "text" if char == "\\" else "osc"
                continue
            if self.mode == "escape":
                self.mode = "csi" if char == "[" else "osc" if char == "]" else "text"
                self.sequence = ""
                continue
            if self.mode == "csi":
                self.sequence += char
                if "@" <= char <= "~":
                    self._csi(self.sequence)
                    self.mode, self.sequence = "text", ""
                elif len(self.sequence) > 128:
                    self.mode, self.sequence = "text", ""
                continue
            if char == "\x1b" or ord(char) < 32 or char == "\x7f":
                self._observe()
                if char == "\x1b":
                    self.mode = "escape"
                elif char == "\r":
                    self.column = 0
                elif char in "\n\v\f":
                    self._down()
                elif char == "\b":
                    self.column = max(0, self.column - 1)
                elif char == "\t":
                    self.column = min(self.columns - 1, (self.column // 8 + 1) * 8)
                continue
            if unicodedata.combining(char):
                continue
            width = 2 if unicodedata.east_asian_width(char) in "WF" else 1
            if self.column + width > self.columns:
                self._observe()
                self.column = 0
                self._down()
            self.screen[self.row][self.column] = char
            if width == 2:
                self.screen[self.row][self.column + 1] = ""
            self.column += width
            self.dirty = True

    def result(self) -> tuple[bool, bool]:
        self._observe()
        return self.opening, self.error


def _progress(raw: bytes) -> tuple[bool, bool]:
    terminal = _DesktopTerminal()
    terminal.feed(raw)
    return terminal.result()


def _interactive_prompt_tail(raw: bytes) -> bool:
    lines = _terminal_lines(raw)
    if not lines:
        return False
    tail = lines[-1]
    if re.fullmatch(r"enter to confirm\s*[·•|]\s*esc to cancel", tail):
        return True
    if tail in ("❯", ">"):
        return True
    return bool(re.fullmatch(
        r"(?:do you want|would you like|are you sure|continue)[^\n]*"
        r"(?:\[(?:y/n|yes/no)\]|\((?:y/n|yes/no)\))", tail
    ))


def _trusted_snapshot_prompt(raw: bytes, cwd: Path, run_dir: Path) -> bool:
    snapshot = run_dir / "snapshot"
    try:
        if snapshot.is_symlink() or not snapshot.is_dir() or cwd != snapshot.resolve(strict=True):
            return False
    except OSError:
        return False
    text = _ANSI_OSC.sub("", raw.decode("utf-8", errors="replace"))
    text = _ANSI_CSI.sub(lambda m: "" if m.group().endswith("m") else " ", text)
    # A path may wrap across terminal rows. Preserve its case and actual spaces.
    headers = re.split(r"accessing[ \t]+workspace:", text, flags=re.I)
    if len(headers) < 2:
        return False
    prompt = re.split(r"quick safety check:", headers[-1], maxsplit=1, flags=re.I)
    if len(prompt) != 2 or prompt[0].strip().replace("\r", "").replace("\n", "") != str(cwd):
        return False
    body = re.sub(r"\s+", " ", "Quick safety check:" + prompt[1]).strip().casefold()
    return (_TRUST_QUESTION in body
            and re.search(r"claude code(?:’|'| )?ll be able to read, edit, and execute files here\.", body) is not None
            and re.search(r"❯\s*1\. yes, i trust this folder\s+2\. no, exit\s+enter to confirm\s*[·•|]\s*esc to cancel$", body) is not None)


def _write_receipt(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _prior_receipt(path: Path, session_id: str, cwd: Path) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Desktop receipt is not a bounded regular file.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(64 * 1024 + 1)
        if len(data) > 64 * 1024:
            raise ValueError("Desktop receipt is not a bounded regular file.")
    finally:
        os.close(fd)
    receipt = json.loads(data.decode("utf-8"))
    if not isinstance(receipt, dict) or receipt.get("session_id") != session_id or receipt.get("cwd") != str(cwd):
        raise ValueError("Desktop receipt belongs to another session or workspace.")
    if receipt.get("state") == "REQUESTED":
        if type(receipt.get("exit_code")) is not int or receipt["exit_code"] != 0 or receipt.get("open_signal_observed") is not True:
            raise ValueError("Desktop receipt lacks the required successful CLI evidence.")
        return receipt
    return None


def transfer_to_desktop(
    binary: str,
    session_id: str,
    cwd: Path,
    run_dir: Path,
    name: str,
    timeout: float = 45,
    env: dict | None = None,
    cancelled: Callable | None = None,
) -> dict:
    """Request one official interactive /desktop transfer in a real PTY.

    The sole automatic keystroke is Enter for the complete known first-trust
    prompt of this run's own snapshot. Other prompts require user attention.
    """
    result = {
        "schema_version": 1, "state": "FAILED", "session_id": session_id,
        "command": [], "log_path": None, "error": None,
        "gui_verified": False, "open_signal_observed": False,
        "started_at": _now(), "exit_code": None, "trust_confirmed": False,
    }
    try:
        if not isinstance(session_id, str) or str(uuid.UUID(session_id)) != session_id.lower():
            raise ValueError("session_id must be a canonical UUID.")
        session_id = str(uuid.UUID(session_id))
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
            raise ValueError("Desktop timeout must be a finite number in (0, 120].")
        if not isinstance(binary, str) or not binary.strip() or "\x00" in binary:
            raise ValueError("binary must be a non-empty executable name or path.")
        if not isinstance(name, str) or not name.strip() or len(name) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("name must be a non-empty title of at most 200 characters without control characters.")
        cwd, run_dir = Path(cwd).expanduser(), Path(run_dir).expanduser()
        if cwd.is_symlink() or run_dir.is_symlink():
            raise ValueError("Desktop working/run directories must not be symlinks.")
        cwd, run_dir = cwd.resolve(strict=True), run_dir.resolve(strict=True)
        if not cwd.is_dir() or not run_dir.is_dir():
            raise ValueError("Desktop working/run directories must exist.")
        if cancelled is not None and not callable(cancelled):
            raise ValueError("cancelled must be callable or None.")
        child_env = os.environ.copy() if env is None else dict(env)
        if any(not isinstance(key, str) or not isinstance(value, str) for key, value in child_env.items()):
            raise ValueError("Environment keys and values must be strings.")
        child_env.setdefault("TERM", "xterm-256color")
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        result.update(error=str(exc), finished_at=_now())
        return result

    result.update(session_id=session_id, cwd=str(cwd), name=name,
                  log_path=str(run_dir / "desktop-transfer.log"),
                  receipt_path=str(run_dir / "desktop-transfer.json"))
    receipt_path = run_dir / "desktop-transfer.json"
    if fcntl is None or termios is None:
        result.update(state="UNSUPPORTED", error="Automatic desktop transfer requires macOS PTY support.", finished_at=_now())
        return result
    lock_fd = None
    process = None
    master = slave = None
    raw = bytearray()
    terminal = _DesktopTerminal()
    stop_state = None
    child_code = None
    returning_early = False
    try:
        lock_fd = os.open(run_dir / ".desktop-transfer.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.fchmod(lock_fd, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            returning_early = True
            return {**result, "state": "NEEDS_ATTENTION", "error": "A desktop transfer is already in progress.", "finished_at": _now()}
        try:
            previous = _prior_receipt(receipt_path, session_id, cwd)
        except (ValueError, OSError) as exc:
            returning_early = True
            return {**result, "error": str(exc), "finished_at": _now()}
        if previous is not None:
            returning_early = True
            return previous
        if sys.platform != "darwin":
            result.update(state="UNSUPPORTED", error="Automatic desktop transfer is currently verified only on macOS.")
        else:
            executable = shutil.which(binary, path=child_env.get("PATH"))
            if not executable:
                raise ValueError("Claude CLI executable was not found.")
            command = [str(Path(executable).resolve()), "--resume", session_id,
                       "--safe-mode", "--tools", "", "--permission-mode", "dontAsk",
                       "--prompt-suggestions", "false", "--name", name, "/desktop"]
            result["command"] = command
            log_fd = os.open(result["log_path"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.fchmod(log_fd, 0o600)
            with os.fdopen(log_fd, "wb", buffering=0) as log:
                if cancelled is not None and cancelled():
                    stop_state = "CANCELLED"
                    result["error"] = "Desktop transfer cancelled before launch."
                else:
                    master, slave = os.openpty()
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
                    process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave,
                                               cwd=cwd, env=child_env, start_new_session=True,
                                               close_fds=True)
                    os.close(slave)
                    slave = None
                    deadline = time.monotonic() + timeout
                    last_data = time.monotonic()
                    prompt_offset = 0
                    eof = False
                    result["state"] = "RUNNING"
                    _write_receipt(receipt_path, result)

                    def read_chunk(wait: float) -> bool:
                        nonlocal last_data, eof, stop_state
                        ready, _, _ = select.select([master], [], [], wait)
                        if not ready:
                            return False
                        try:
                            data = os.read(master, 65536)
                        except OSError as exc:
                            if exc.errno == errno.EIO:
                                eof = True
                                return False
                            raise
                        if not data:
                            eof = True
                            return False
                        remaining = MAX_LOG_BYTES - len(raw)
                        log.write(data[:remaining])
                        raw.extend(data[:remaining])
                        terminal.feed(data[:remaining])
                        last_data = time.monotonic()
                        if len(data) > remaining:
                            stop_state = "FAILED"
                            result["error"] = "Desktop PTY output exceeded the 1 MiB limit."
                        return True

                    while stop_state is None:
                        if cancelled is not None and cancelled():
                            stop_state = "CANCELLED"
                            result["error"] = "Desktop transfer cancelled."
                            break
                        if time.monotonic() >= deadline:
                            stop_state = "TIMED_OUT"
                            result["error"] = "Desktop transfer timed out without a completed official handoff."
                            break
                        read_chunk(0.05 if not eof else 0)
                        if child_exited(process):
                            while stop_state is None and read_chunk(0):
                                pass
                            break
                        local_error = terminal.error
                        if local_error:
                            stop_state = "FAILED"
                            result["error"] = "Claude reported a session, authentication, command, or desktop launch error; inspect the private PTY log."
                            break
                        pending = raw[max(prompt_offset, len(raw) - _CONTROL_WINDOW_BYTES):]
                        prompt_tail = _interactive_prompt_tail(pending)
                        if not result["trust_confirmed"] and prompt_tail and _trusted_snapshot_prompt(pending, cwd, run_dir):
                            os.write(master, b"\r")
                            result["trust_confirmed"] = True
                            prompt_offset = len(raw)
                        elif prompt_tail and time.monotonic() - last_data >= _PROMPT_SETTLE_SECONDS:
                            stop_state = "NEEDS_ATTENTION"
                            result["error"] = "An unapproved or repeated interactive prompt requires attention; no confirmation was sent."
                        if eof:
                            time.sleep(0.01)
    except (OSError, ValueError, TypeError, ProcessCleanupError, subprocess.SubprocessError) as exc:
        stop_state = "FAILED"
        result["error"] = str(exc)
    except (KeyboardInterrupt, SystemExit):
        stop_state = "CANCELLED"
        result["error"] = "Desktop transfer interrupted."
    finally:
        if process is not None and process.returncode is None:
            try:
                child_code = terminate_group(process)
            except (ProcessCleanupError, OSError, subprocess.SubprocessError) as exc:
                stop_state = "FAILED"
                result["error"] = "Desktop child cleanup could not be confirmed: " + str(exc)
        for fd in (master, slave):
            if fd is not None:
                os.close(fd)
        # Keep the lock held until the final receipt is durable below.
        if lock_fd is not None and returning_early:
            os.close(lock_fd)
            lock_fd = None

    try:
        result["exit_code"] = child_code
        result["open_signal_observed"], local_error = terminal.result()
        if stop_state is not None:
            result["state"] = stop_state
        elif result["state"] != "UNSUPPORTED":
            if local_error:
                result.update(state="FAILED", error="Claude reported a transfer error; inspect the private PTY log.")
            elif child_code == 0 and result["open_signal_observed"]:
                result.update(state="REQUESTED", error=None)
            else:
                result.update(state="FAILED", error="The official CLI did not both report Opening Claude Desktop and exit successfully.")
        result["finished_at"] = _now()
        _write_receipt(receipt_path, result)
        return result
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
