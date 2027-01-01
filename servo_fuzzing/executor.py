from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from . import ladybird as lb_hooks
from .parser import CrashInfo, parse_crash
from .signatures import CrashSignature, match

DEFAULT_SERVO_ARGS: list[str] = ["-xfz", "--enable-experimental-web-platform-features"]
KNOWN_GENERATORS = ("domato", "freedom", "minerva")


def infer_generator(testcase: Path) -> str:
    """Infer the DOM generator name from a testcase's parent directory or filename prefix."""
    name = testcase.name.lower()
    for gen in KNOWN_GENERATORS:
        if name.startswith(f"{gen}-") or name.startswith(f"{gen}_"):
            return gen
    for part in reversed(testcase.parts[:-1]):
        low = part.lower()
        if low in KNOWN_GENERATORS:
            return low
    return "unknown"


class TestStatus(str, Enum):
    PASS = "PASS"
    KNOWN_CRASH = "KNOWN_CRASH"
    REGRESSION = "REGRESSION"
    NEW_CRASH = "NEW_CRASH"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"


@dataclass
class TestResult:
    testcase: Path
    status: TestStatus
    exit_code: Optional[int] = None
    duration: float = 0.0
    stdout: str = ""
    stderr: str = ""
    combined_output: str = ""
    crash_info: Optional[CrashInfo] = None
    matched_signature_id: Optional[str] = None
    matched_issue: Optional[str] = None
    error_message: Optional[str] = None
    servo_args: Optional[list[str]] = None
    profile: Optional[str] = None
    generator: Optional[str] = None


@dataclass
class SuiteSummary:
    total: int = 0
    passed: int = 0
    known_crashes: int = 0
    regressions: int = 0
    new_crashes: int = 0
    timeouts: int = 0
    errors: int = 0
    duration: float = 0.0
    results: list[TestResult] = field(default_factory=list)
    engine: str = "servo"

    @property
    def has_new_crashes(self) -> bool:
        return self.new_crashes > 0 or self.regressions > 0

    @property
    def is_success(self) -> bool:
        return self.new_crashes == 0 and self.regressions == 0 and self.errors == 0

    @property
    def timeout_rate(self) -> float:
        return (self.timeouts / self.total) if self.total > 0 else 0.0

    def _group_stats(self, key_fn: Callable[[TestResult], str]) -> dict[str, dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        for r in self.results:
            k = key_fn(r)
            b = buckets.setdefault(
                k,
                {
                    "total": 0,
                    "passed": 0,
                    "timeouts": 0,
                    "known_crashes": 0,
                    "regressions": 0,
                    "new_crashes": 0,
                    "errors": 0,
                    "duration_sum": 0.0,
                },
            )
            b["total"] += 1
            b["duration_sum"] += r.duration
            if r.status == TestStatus.PASS:
                b["passed"] += 1
            elif r.status == TestStatus.TIMEOUT:
                b["timeouts"] += 1
            elif r.status == TestStatus.KNOWN_CRASH:
                b["known_crashes"] += 1
            elif r.status == TestStatus.REGRESSION:
                b["regressions"] += 1
            elif r.status == TestStatus.NEW_CRASH:
                b["new_crashes"] += 1
            elif r.status == TestStatus.ERROR:
                b["errors"] += 1
        out: dict[str, dict[str, Any]] = {}
        for k in sorted(buckets):
            b = buckets[k]
            tot = b["total"]
            out[k] = {
                "total": tot,
                "passed": b["passed"],
                "timeouts": b["timeouts"],
                "timeout_rate": round(b["timeouts"] / tot, 4) if tot else 0.0,
                "known_crashes": b["known_crashes"],
                "regressions": b["regressions"],
                "new_crashes": b["new_crashes"],
                "errors": b["errors"],
                "avg_duration": round(b["duration_sum"] / tot, 3) if tot else 0.0,
            }
        return out

    def breakdown_by_generator(self) -> dict[str, dict[str, Any]]:
        return self._group_stats(lambda r: r.generator or infer_generator(r.testcase))

    def breakdown_by_profile(self) -> dict[str, dict[str, Any]]:
        return self._group_stats(lambda r: r.profile or "default")


def _is_windows() -> bool:
    return os.name == "nt"


def _is_url(target: str) -> bool:
    """Return True for URL schemes (e.g., about:blank, http://) without matching Windows drive paths."""
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+:", target))


def _split_binary_command(
    binary: str | Path | list[str] | tuple[str, ...],
    *,
    is_windows: Optional[bool] = None,
) -> list[str]:
    """Split a binary specification into argv parts without stripping Windows backslashes."""
    if isinstance(binary, (list, tuple)):
        return [str(part) for part in binary]
    if isinstance(binary, Path):
        return [str(binary)]

    raw = str(binary).strip()
    if raw and Path(raw).exists():
        return [raw]

    win = _is_windows() if is_windows is None else is_windows
    if win:
        parts = shlex.split(raw, posix=False)
        return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
    return shlex.split(raw, posix=True)


def _popen_kwargs(*, is_windows: Optional[bool] = None) -> dict[str, object]:
    """Return platform-appropriate process-group creation kwargs for Popen."""
    win = _is_windows() if is_windows is None else is_windows
    if win:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True}


def _terminate_process_tree(proc: subprocess.Popen, *, is_windows: Optional[bool] = None) -> int:
    """Force-terminate a timed-out subprocess and its child process tree."""
    win = _is_windows() if is_windows is None else is_windows
    if win or not hasattr(os, "killpg") or not hasattr(signal, "SIGKILL"):
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return proc.returncode if proc.returncode is not None else -9

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    return -signal.SIGKILL


def run_single_test(
    binary: str | Path | list[str] | tuple[str, ...],
    testcase: str | Path,
    servo_args: Optional[list[str]] = None,
    timeout: float = 5.0,
    signatures: Optional[list[CrashSignature]] = None,
    fixed_signatures: Optional[list[CrashSignature]] = None,
    env: Optional[dict[str, str]] = None,
    profile: Optional[str] = None,
    engine: str = "servo",
) -> TestResult:
    raw_target = str(testcase)
    if _is_url(raw_target):
        testcase_arg = raw_target
        testcase_path = testcase if isinstance(testcase, Path) else Path(raw_target)
    else:
        testcase_path = Path(testcase).resolve()
        testcase_arg = str(testcase_path)

    args = list(servo_args) if servo_args is not None else ["-xfz"]
    gen_name = None if _is_url(raw_target) else infer_generator(testcase_path)
    cmd = _split_binary_command(binary) + args + [testcase_arg]

    run_env = os.environ.copy()
    # Ladybird embeds Rust inside a C++ process (no Rust lang_start short-backtrace markers),
    # so RUST_BACKTRACE=1 filters out all frames; use full backtraces for Ladybird.
    run_env["RUST_BACKTRACE"] = "full" if (engine or "servo").lower() == "ladybird" else "1"
    if env:
        run_env.update(env)

    start_time = time.perf_counter()
    stdout_data = ""
    stderr_data = ""
    exit_code = None
    timed_out = False

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=run_env,
            **_popen_kwargs(),
        )
        if engine == "ladybird":
            stdout_data, stderr_data, exit_code, timed_out = lb_hooks.communicate_with_early_stop(
                proc, timeout=timeout, terminate_fn=_terminate_process_tree
            )
        else:
            try:
                out, err = proc.communicate(timeout=timeout)
                stdout_data = out or ""
                stderr_data = err or ""
                exit_code = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                fallback_exit_code = _terminate_process_tree(proc)
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    out, err = "", ""
                stdout_data = out or ""
                stderr_data = err or ""
                exit_code = (
                    fallback_exit_code
                    if not _is_windows()
                    else (proc.returncode if proc.returncode is not None else fallback_exit_code)
                )
    except Exception as exc:
        return TestResult(
            testcase=testcase_path,
            status=TestStatus.ERROR,
            duration=time.perf_counter() - start_time,
            error_message=str(exc),
            servo_args=args,
            profile=profile,
            generator=gen_name,
        )

    duration = time.perf_counter() - start_time
    combined = (stdout_data + "\n" + stderr_data).strip()
    if engine == "ladybird":
        combined = lb_hooks.strip_ansi(combined)
    crash_info = parse_crash(combined)
    if engine == "ladybird" and crash_info is not None:
        crash_info.stack_frames = lb_hooks.filter_cpptrace_frames(crash_info.stack_frames)

    if crash_info:
        sig_id = match(crash_info, signatures or [])
        if sig_id:
            issue_url = next((s["issue"] for s in (signatures or []) if s["id"] == sig_id), None)
            return TestResult(
                testcase=testcase_path,
                status=TestStatus.KNOWN_CRASH,
                exit_code=exit_code,
                duration=duration,
                stdout=stdout_data,
                stderr=stderr_data,
                combined_output=combined,
                crash_info=crash_info,
                matched_signature_id=sig_id,
                matched_issue=issue_url,
                servo_args=args,
                profile=profile,
                generator=gen_name,
            )
        reg_id = match(crash_info, fixed_signatures or [])
        if reg_id:
            issue_url = next((s["issue"] for s in (fixed_signatures or []) if s["id"] == reg_id), None)
            return TestResult(
                testcase=testcase_path,
                status=TestStatus.REGRESSION,
                exit_code=exit_code,
                duration=duration,
                stdout=stdout_data,
                stderr=stderr_data,
                combined_output=combined,
                crash_info=crash_info,
                matched_signature_id=reg_id,
                matched_issue=issue_url,
                servo_args=args,
                profile=profile,
                generator=gen_name,
            )
        return TestResult(
            testcase=testcase_path,
            status=TestStatus.NEW_CRASH,
            exit_code=exit_code,
            duration=duration,
            stdout=stdout_data,
            stderr=stderr_data,
            combined_output=combined,
            crash_info=crash_info,
            servo_args=args,
            profile=profile,
            generator=gen_name,
        )

    if timed_out:
        return TestResult(
            testcase=testcase_path,
            status=TestStatus.TIMEOUT,
            exit_code=exit_code,
            duration=duration,
            stdout=stdout_data,
            stderr=stderr_data,
            combined_output=combined,
            servo_args=args,
            profile=profile,
            generator=gen_name,
        )

    if exit_code not in (0, None):
        if engine == "ladybird" and lb_hooks.is_benign_exit(exit_code, combined):
            return TestResult(
                testcase=testcase_path,
                status=TestStatus.PASS,
                exit_code=0,
                duration=duration,
                stdout=stdout_data,
                stderr=stderr_data,
                combined_output=combined,
                servo_args=args,
                profile=profile,
                generator=gen_name,
            )
        return TestResult(
            testcase=testcase_path,
            status=TestStatus.NEW_CRASH,
            exit_code=exit_code,
            duration=duration,
            stdout=stdout_data,
            stderr=stderr_data,
            combined_output=combined,
            error_message=f"Process exited with unexpected code {exit_code}",
            servo_args=args,
            profile=profile,
            generator=gen_name,
        )

    return TestResult(
        testcase=testcase_path,
        status=TestStatus.PASS,
        exit_code=exit_code,
        duration=duration,
        stdout=stdout_data,
        stderr=stderr_data,
        combined_output=combined,
        servo_args=args,
        profile=profile,
        generator=gen_name,
    )


class AdaptiveTimeoutController:
    """Caps per-generator timeout toward `min_timeout` when rolling timeout rate exceeds `target_rate`."""

    def __init__(
        self,
        base_timeout: float,
        target_rate: float = 0.15,
        min_timeout: float = 1.0,
        max_timeout: float = 6.0,
        warmup: int = 20,
        per_generator_timeouts: Optional[dict[str, float]] = None,
        mode: str = "cap",
    ) -> None:
        self.base_timeout = base_timeout
        self.target_rate = target_rate
        self.min_timeout = min_timeout
        self.max_timeout = max(max_timeout, base_timeout)
        self.warmup = warmup
        self._lock = threading.Lock()
        self._timeouts: dict[str, float] = dict(per_generator_timeouts or {})
        self._counts: dict[str, int] = {}
        self._timeouts_hit: dict[str, int] = {}

    def timeout_for(self, generator: str, multiplier: float = 1.0) -> float:
        with self._lock:
            base = self._timeouts.get(generator, self.base_timeout)
        return max(self.min_timeout, min(self.max_timeout * max(multiplier, 1.0), base * multiplier))

    def record(self, generator: str, status: TestStatus) -> None:
        with self._lock:
            n = self._counts[generator] = self._counts.get(generator, 0) + 1
            if status == TestStatus.TIMEOUT:
                self._timeouts_hit[generator] = self._timeouts_hit.get(generator, 0) + 1
            if n < self.warmup or n % 10 != 0:
                return
            rate = self._timeouts_hit.get(generator, 0) / n
            cur = self._timeouts.get(generator, self.base_timeout)
            if rate > self.target_rate:
                self._timeouts[generator] = max(self.min_timeout, round(cur * 0.85, 2))
            elif rate < self.target_rate * 0.4 and cur != self.base_timeout:
                self._timeouts[generator] = round(cur + (self.base_timeout - cur) * 0.25, 2)


def _run_test_with_retries(
    binary: str | Path,
    testcase: Path,
    servo_args: Optional[list[str]] = None,
    timeout: float = 5.0,
    signatures: Optional[list[CrashSignature]] = None,
    fixed_signatures: Optional[list[CrashSignature]] = None,
    attempts: int = 1,
    profile: Optional[str] = None,
    controller: Optional[AdaptiveTimeoutController] = None,
    timeout_multiplier: float = 1.0,
    engine: str = "servo",
) -> TestResult:
    tries = max(1, attempts)
    last_result: Optional[TestResult] = None
    gen = infer_generator(testcase)
    effective_timeout = (
        controller.timeout_for(gen, multiplier=timeout_multiplier)
        if controller is not None
        else timeout * timeout_multiplier
    )
    for _ in range(tries):
        res = run_single_test(
            binary=binary,
            testcase=testcase,
            servo_args=servo_args,
            timeout=effective_timeout,
            signatures=signatures,
            fixed_signatures=fixed_signatures,
            profile=profile,
            engine=engine,
        )
        last_result = res
        if res.status not in (TestStatus.PASS, TestStatus.TIMEOUT):
            break
    assert last_result is not None
    if controller is not None:
        controller.record(gen, last_result.status)
    return last_result


def run_suite(
    binary: str | Path,
    testcases: list[Path],
    servo_args: Optional[list[str]] = None,
    timeout: float = 5.0,
    concurrency: int = 4,
    signatures: Optional[list[CrashSignature]] = None,
    fixed_signatures: Optional[list[CrashSignature]] = None,
    on_result: Optional[Callable[[TestResult, int, int], None]] = None,
    attempts: int = 1,
    profiles: Optional[list[Any]] = None,
    engine: str = "servo",
    per_generator_timeouts: Optional[dict[str, float]] = None,
    target_timeout_rate: Optional[float] = None,
    min_timeout: float = 1.0,
    max_timeout: float = 6.0,
    timeout_adapt_mode: str = "cap",
    max_duration: Optional[float] = None,
) -> SuiteSummary:
    start_time = time.perf_counter()
    deadline = (start_time + max_duration) if (max_duration is not None and max_duration > 0) else None
    summary = SuiteSummary(total=len(testcases), engine=engine)
    workers = concurrency if concurrency > 0 else (os.cpu_count() or 4)
    completed_count = 0

    controller: Optional[AdaptiveTimeoutController] = None
    if target_timeout_rate is not None or per_generator_timeouts:
        controller = AdaptiveTimeoutController(
            base_timeout=timeout,
            target_rate=target_timeout_rate if target_timeout_rate is not None else 1.0,
            min_timeout=min_timeout,
            max_timeout=max(max_timeout, timeout),
            per_generator_timeouts=per_generator_timeouts,
            mode=timeout_adapt_mode,
        )

    def _plan_for(idx: int) -> tuple[Optional[list[str]], Optional[str], float]:
        if profiles:
            prof = profiles[idx % len(profiles)]
            return list(prof.args), prof.name, float(getattr(prof, "timeout_multiplier", 1.0))
        return servo_args, None, 1.0

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_case = {}
        for idx, tc in enumerate(testcases):
            tc_args, tc_profile, tc_mult = _plan_for(idx)
            fut = executor.submit(
                _run_test_with_retries,
                binary=binary,
                testcase=tc,
                servo_args=tc_args,
                timeout=timeout,
                signatures=signatures,
                fixed_signatures=fixed_signatures,
                attempts=attempts,
                profile=tc_profile,
                controller=controller,
                timeout_multiplier=tc_mult,
                engine=engine,
            )
            future_to_case[fut] = tc

        budget_reached = False
        for future in as_completed(future_to_case):
            if future.cancelled():
                continue
            result = future.result()
            completed_count += 1
            summary.results.append(result)

            if result.status == TestStatus.PASS:
                summary.passed += 1
            elif result.status == TestStatus.KNOWN_CRASH:
                summary.known_crashes += 1
            elif result.status == TestStatus.REGRESSION:
                summary.regressions += 1
            elif result.status == TestStatus.NEW_CRASH:
                summary.new_crashes += 1
            elif result.status == TestStatus.TIMEOUT:
                summary.timeouts += 1
            elif result.status == TestStatus.ERROR:
                summary.errors += 1

            if on_result:
                on_result(result, completed_count, len(testcases))

            if deadline is not None and not budget_reached and time.perf_counter() >= deadline:
                budget_reached = True
                for pending in future_to_case:
                    if not pending.done():
                        pending.cancel()

    summary.total = len(summary.results)
    summary.duration = time.perf_counter() - start_time
    return summary
