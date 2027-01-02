from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from .executor import run_single_test
from .signatures import CrashSignature, match

_DATA_IMG_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{24,}")
_LONG_RUN_RE = re.compile(r"([A-Za-z0-9])\1{15,}")
_CSS_BLOCK_RE = re.compile(r"(\{)([^{}]{20,})(\})")
_STYLE_ATTR_RE = re.compile(r'(\bstyle=")([^"]{20,})(")')
_TAG_ATTRS_RE = re.compile(r"(<[a-zA-Z][a-zA-Z0-9:-]*\s+)([^<>]{30,?})(/?>)".replace(",?", ","))
_ATTR_TOKEN_RE = re.compile(r"""[a-zA-Z_:][-a-zA-Z0-9_:.]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?""")
_TRY_CATCH_RE = re.compile(r"try\s*\{\s*([^{}]+?)\s*\}\s*catch\s*\([^)]*\)\s*\{\s*\}")
_COMMENT_RE = re.compile(r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/")


def _ddmin_items(
    items: list[str],
    check: Callable[[list[str]], bool],
    budget_expired: Callable[[], bool],
) -> list[str]:
    """Generic binary-chunk ddmin over a list of strings."""
    if len(items) < 2:
        return items
    current = list(items)
    chunk = 1 << max(0, (len(current) - 1).bit_length() - 1)
    while True:
        changed = False
        idx = 0
        while idx < len(current):
            if budget_expired():
                return current
            cand = current[:idx] + current[idx + chunk:]
            if check(cand):
                current = cand
                changed = True
            else:
                idx += chunk
        if chunk == 1:
            if not changed:
                break
        else:
            chunk //= 2
    return current


def _reduce_intraline(
    text: str,
    test_text: Callable[[str], bool],
    save_text: Callable[[str], None],
    budget_expired: Callable[[], bool],
) -> str:
    """Stage 2 structural reducer: shrink base64 blobs, long runs, CSS declarations, HTML attributes, try/catch."""
    # 1. Strip /* ... */ comments and unwrap try { X } catch(e) { } -> X
    for rx, repl in ((_COMMENT_RE, ""), (_TRY_CATCH_RE, r"\1"), (_LONG_RUN_RE, r"\1")):
        if budget_expired():
            return text
        cand = rx.sub(repl, text)
        if cand != text and test_text(cand):
            text = cand
            save_text(text)

    # 2. Shrink base64 image URIs
    if not budget_expired() and _DATA_IMG_RE.search(text):
        for repl in ("", "data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs="):
            cand = _DATA_IMG_RE.sub(repl, text)
            if cand != text and test_text(cand):
                text = cand
                save_text(text)
                break

    # 3. ddmin CSS declarations inside { ... } and style="..."
    for pattern in (_CSS_BLOCK_RE, _STYLE_ATTR_RE):
        pos = 0
        while not budget_expired():
            m = pattern.search(text, pos)
            if not m:
                break
            decls = [d.strip() for d in m.group(2).split(";") if d.strip()]
            if len(decls) < 2:
                pos = m.end()
                continue
            prefix, suffix = text[:m.start(2)], text[m.end(2):]
            reduced = _ddmin_items(
                decls,
                lambda keep, p=prefix, s=suffix: test_text(p + "; ".join(keep) + s),
                budget_expired,
            )
            joined = "; ".join(reduced)
            if len(joined) < len(m.group(2)):
                text = prefix + joined + suffix
                save_text(text)
                pos = len(prefix) + len(joined) + len(m.group(3))
            else:
                pos = m.end()

    # 4. ddmin HTML attributes inside <tag attr1=... attr2=...>
    pos = 0
    while not budget_expired():
        m = _TAG_ATTRS_RE.search(text, pos)
        if not m:
            break
        attrs = _ATTR_TOKEN_RE.findall(m.group(2))
        if len(attrs) < 2:
            pos = m.end()
            continue
        prefix, suffix = text[:m.start(2)], text[m.end(2):]
        reduced = _ddmin_items(
            attrs,
            lambda keep, p=prefix, s=suffix: test_text(p + " ".join(keep) + s),
            budget_expired,
        )
        joined = " ".join(reduced)
        if len(joined) < len(m.group(2)):
            text = prefix + joined + suffix
            save_text(text)
            pos = len(prefix) + len(joined) + len(m.group(3))
        else:
            pos = m.end()

    return text


def minimize_pref_args(
    binary: str | Path,
    testcase: Path,
    target_signature: Optional[CrashSignature],
    args: list[str],
    timeout: float = 4.0,
    engine: str = "servo",
    max_seconds: float = 30.0,
) -> list[str]:
    """Drop unnecessary `--pref=...` flags while keeping the target crash reproducible."""
    keep_base: list[str] = []
    prefs: list[str] = []
    for a in args:
        if a.startswith("--pref=") and not a.startswith("--pref=network_connection_timeout="):
            prefs.append(a)
        else:
            keep_base.append(a)
    if not prefs:
        return list(args)

    start = time.perf_counter()

    def _crashes(cand_prefs: list[str]) -> bool:
        res = run_single_test(
            binary=binary,
            testcase=testcase,
            servo_args=keep_base + cand_prefs,
            timeout=timeout,
            engine=engine,
        )
        if res.crash_info is None:
            return False
        if target_signature and match(res.crash_info, [target_signature]) != target_signature["id"]:
            return False
        return True

    # Fast path: try dropping all experimental prefs in a single run
    if _crashes([]):
        return keep_base

    if len(prefs) == 1:
        return list(args)

    minimal_prefs = _ddmin_items(
        prefs,
        _crashes,
        lambda: (time.perf_counter() - start) >= max_seconds,
    )
    return keep_base + minimal_prefs


def reduce_delta_lines(
    binary: str | Path,
    testcase: Path,
    target_signature: Optional[CrashSignature] = None,
    target_message: Optional[str] = None,
    output_path: Optional[Path] = None,
    timeout: float = 3.0,
    servo_args: Optional[list[str]] = None,
    attempts: int = 1,
    max_seconds: Optional[float] = None,
    engine: str = "servo",
) -> Path:
    if attempts < 1 or timeout <= 0:
        raise ValueError("attempts and timeout must be positive")
    if max_seconds is not None and max_seconds <= 0:
        raise ValueError("max_seconds must be positive")

    args = servo_args if servo_args is not None else ["-xfz", "--enable-experimental-web-platform-features"]
    lines = testcase.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    out_file = output_path or testcase.with_name(f"{testcase.stem}-reduced.html")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    runs = 0
    start_time = time.perf_counter()

    with tempfile.NamedTemporaryFile(
        prefix=f".{out_file.stem}-",
        suffix=out_file.suffix or ".html",
        dir=out_file.parent,
        delete=False,
    ) as trial:
        trial_path = Path(trial.name)

    def budget_expired() -> bool:
        return max_seconds is not None and (time.perf_counter() - start_time) >= max_seconds

    def test_text(content: str, extra_timeout: float = 0.0) -> bool:
        nonlocal runs
        trial_path.write_text(content, encoding="utf-8")
        for _ in range(attempts):
            runs += 1
            res = run_single_test(
                binary=binary,
                testcase=trial_path,
                servo_args=args,
                timeout=timeout + extra_timeout,
                engine=engine,
            )
            if res.crash_info is None:
                continue
            if target_message and target_message not in res.crash_info.message:
                continue
            if target_signature and match(res.crash_info, [target_signature]) != target_signature["id"]:
                continue
            return True
        return False

    def test_lines(candidate_lines: list[str], extra_timeout: float = 0.0) -> bool:
        return test_text("".join(candidate_lines), extra_timeout=extra_timeout)

    try:
        if not test_lines(lines) and not test_lines(lines, extra_timeout=2.0):
            raise ValueError(f"Baseline testcase does not reproduce target panic on {binary}")

        out_file.write_text("".join(lines), encoding="utf-8")
        print(f"Starting chunk reduction for {testcase.name} ({len(lines)} lines)...", flush=True)

        chunk = 1 << max(0, (len(lines) - 1).bit_length() - 1)
        while True:
            changed = False
            idx = 0
            while idx < len(lines):
                if budget_expired():
                    print(
                        f"Reduction time budget ({max_seconds:.0f}s) reached; keeping best checkpoint "
                        f"({len(lines)} lines, {runs} runs).",
                        flush=True,
                    )
                    return out_file
                candidate = lines[:idx] + lines[idx + chunk:]
                if test_lines(candidate):
                    lines = candidate
                    changed = True
                    out_file.write_text("".join(lines), encoding="utf-8")
                    print(f"Reduced to {len(lines)} lines (chunk {chunk}, {runs} runs)", flush=True)
                else:
                    idx += chunk
            if chunk == 1:
                if not changed:
                    break
            else:
                chunk //= 2

        text = "".join(lines)
        if len(lines) <= 150 and not budget_expired():
            before_bytes = len(text.encode("utf-8"))
            text = _reduce_intraline(
                text,
                test_text,
                lambda s: out_file.write_text(s, encoding="utf-8"),
                budget_expired,
            )
            after_bytes = len(text.encode("utf-8"))
            if after_bytes < before_bytes:
                print(
                    f"Intra-line reduction: {before_bytes}B -> {after_bytes}B ({runs} total runs)",
                    flush=True,
                )

        print(f"Reduction complete: {out_file} ({len(text.splitlines())} lines, {len(text.encode('utf-8'))}B, {runs} runs)")
        return out_file
    finally:
        trial_path.unlink(missing_ok=True)
