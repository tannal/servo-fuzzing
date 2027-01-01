"""Ladybird-specific output hygiene, benign-exit filtering, and early-stop stderr streaming.

Kept strictly separate from Servo so Ladybird quirks never affect Servo execution.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from typing import Callable, Optional

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BENIGN_PAGE_CHANGE = "Unable to get page info: The displayed page changed before sending its info"

LADYBIRD_CRASH_MARKERS: tuple[str, ...] = (
    "VERIFICATION FAILED:",
    "ASSERTION FAILED:",
    "panicked at",
    "SUMMARY: AddressSanitizer",
    "SUMMARY: UndefinedBehaviorSanitizer",
    "runtime error:",
)

_NOISY_CPPTRACE_RE = re.compile(
    r"^(?:0x[0-9a-fA-F]+(?:\s+in\s+\?\?\?)?|\?\?\?|<unknown>|__libc_start_main|_start|cpptrace::|AK::dump_backtrace)(?:$|[\s(:])"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences emitted by Ladybird/cpptrace."""
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


def filter_cpptrace_frames(frames: list[str]) -> list[str]:
    """Drop stripped/unsymbolized cpptrace frames (`???`, raw hex addresses, libc startup)."""
    return [f for f in frames if f and not _NOISY_CPPTRACE_RE.match(f.strip())]


def is_benign_exit(exit_code: Optional[int], combined_output: str) -> bool:
    """Return True when Ladybird exits 1 solely because the page navigated mid-dump."""
    return exit_code == 1 and _BENIGN_PAGE_CHANGE in combined_output


def communicate_with_early_stop(
    proc: subprocess.Popen,
    timeout: float,
    terminate_fn: Callable[[subprocess.Popen], int],
    grace_seconds: float = 0.35,
) -> tuple[str, str, Optional[int], bool]:
    """Stream Ladybird stderr so a renderer crash terminates immediately instead of respawning until timeout."""
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    crash_seen = threading.Event()
    stderr_done = threading.Event()

    def _read_stdout() -> None:
        if proc.stdout is None:
            return
        try:
            data = proc.stdout.read()
            if data:
                stdout_chunks.append(data)
        except OSError:
            pass

    def _read_stderr() -> None:
        if proc.stderr is None:
            stderr_done.set()
            return
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
                clean = strip_ansi(line)
                if not crash_seen.is_set() and any(m in clean for m in LADYBIRD_CRASH_MARKERS):
                    crash_seen.set()
        except OSError:
            pass
        finally:
            stderr_done.set()

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.perf_counter() + timeout
    timed_out = False
    early_stopped = False
    fallback_rc: Optional[int] = None

    while True:
        rc = proc.poll()
        if rc is not None:
            break
        if crash_seen.is_set():
            # Brief grace window to collect backtrace lines before killing respawning main process
            stderr_done.wait(timeout=grace_seconds)
            if proc.poll() is None:
                fallback_rc = terminate_fn(proc)
                early_stopped = True
            break
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            timed_out = True
            fallback_rc = terminate_fn(proc)
            break
        crash_seen.wait(timeout=min(0.05, remaining))

    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
    t_out.join(timeout=2)
    t_err.join(timeout=2)

    exit_code = fallback_rc if (timed_out or early_stopped) else proc.returncode
    return "".join(stdout_chunks), "".join(stderr_chunks), exit_code, timed_out
