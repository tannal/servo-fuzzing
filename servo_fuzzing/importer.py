from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import tarfile
import zipfile
from pathlib import Path
from typing import Any, Optional

from .executor import TestResult, TestStatus, run_single_test, run_suite
from .parser import generate_descriptive_name, normalize_panic_message, normalize_source_path
from .profiles import default_args_for_engine, normalize_engine
from .reporter import write_artifacts
from .runner import get_servo_version
from .signatures import (
    CrashSignature,
    default_drafts_path,
    default_fixed_history_path,
    load_signatures,
    sync_draft_signatures,
)


ARCHIVE_EXTENSIONS = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar",
    ".zip",
)

HTML_EXTENSIONS = (".html", ".htm", ".xhtml")


def is_archive(path: Path) -> bool:
    name = path.name.lower()
    return any(name.endswith(ext) for ext in ARCHIVE_EXTENSIONS)


def unpack_archive_if_needed(source_path: Path, unpack_dir: Path) -> list[Path]:
    source_path = source_path.resolve()
    if not source_path.exists():
        return []

    unpack_dir = unpack_dir.resolve()
    unpack_dir.mkdir(parents=True, exist_ok=True)

    search_dirs: list[Path] = []

    if source_path.is_file():
        name = source_path.name.lower()
        if any(name.endswith(ext) for ext in (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar")):
            print(f"Unpacking tar archive {source_path.name} into {unpack_dir}...")
            with tarfile.open(source_path, "r:*") as tar:
                tar.extractall(unpack_dir)
            search_dirs.append(unpack_dir)
        elif name.endswith(".zip"):
            print(f"Unpacking zip archive {source_path.name} into {unpack_dir}...")
            with zipfile.ZipFile(source_path, "r") as z:
                z.extractall(unpack_dir)
            search_dirs.append(unpack_dir)
        else:
            search_dirs.append(source_path)
    elif source_path.is_dir():
        found_archives: list[Path] = []
        for cand in source_path.iterdir():
            if cand.is_file() and is_archive(cand):
                found_archives.append(cand)

        if found_archives:
            for arch in found_archives:
                arch_target = unpack_dir / arch.stem
                arch_target.mkdir(parents=True, exist_ok=True)
                print(f"Unpacking archive {arch.name} into {arch_target}...")
                if arch.name.lower().endswith(".zip"):
                    with zipfile.ZipFile(arch, "r") as z:
                        z.extractall(arch_target)
                else:
                    with tarfile.open(arch, "r:*") as tar:
                        tar.extractall(arch_target)
                search_dirs.append(arch_target)
        search_dirs.append(source_path)

    return search_dirs


def find_import_testcases(
    search_paths: list[Path],
    max_tests: Optional[int] = None,
    dedupe_content: bool = True,
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    for p in search_paths:
        p_res = p.resolve()
        if not p_res.exists():
            continue

        if p_res.is_file():
            lower = p_res.name.lower()
            if any(lower.endswith(ext) for ext in HTML_EXTENSIONS) and p_res not in seen:
                seen.add(p_res)
                found.append(p_res)
            continue

        for file_path in p_res.rglob("*"):
            if not file_path.is_file():
                continue
            lower = file_path.name.lower()
            if any(lower.endswith(ext) for ext in HTML_EXTENSIONS):
                resolved = file_path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)

    # Prefer descriptive filenames over generic `repro.html` copies when deduplicating bytes.
    found.sort(key=lambda path: (path.name.lower() == "repro.html", str(path)))
    if dedupe_content:
        unique_paths: list[Path] = []
        seen_hashes: set[str] = set()
        for path in found:
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            unique_paths.append(path)
        found = unique_paths
    found.sort()
    if max_tests is not None and max_tests > 0:
        found = found[:max_tests]
    return found


def import_crashes(
    source: Path,
    binary: Path,
    signatures_path: Path,
    corpus_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    drafts_path: Optional[Path] = None,
    timeout: float = 6.0,
    concurrency: int = 4,
    max_tests: Optional[int] = None,
    reduce: bool = True,
    reduce_timeout: Optional[float] = None,
    fixed_history_path: Optional[Path] = None,
    lookup_github: bool = False,
    attempts: int = 3,
    reduce_max_seconds: Optional[float] = 120.0,
    include_regressions: bool = False,
    engine: str = "servo",
    servo_args: Optional[list[str]] = None,
) -> dict[str, Any]:
    engine = normalize_engine(engine)
    binary_path = Path(binary).resolve()
    if not binary_path.exists() or not os.access(binary_path, os.X_OK):
        print(f"Error: {engine} binary not found or not executable: {binary_path}")
        return {"fatal_error": True, "error": f"Binary not found: {binary_path}"}

    out_dir = (output_dir or Path("target/triage")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # Clean existing new_crashes and any legacy unpacked_raw in triage directory
    shutil.rmtree(out_dir / "new_crashes", ignore_errors=True)
    shutil.rmtree(out_dir / "unpacked_raw", ignore_errors=True)
    drafts_path = Path(drafts_path) if drafts_path else default_drafts_path(out_dir)
    drafts_path.unlink(missing_ok=True)

    unpack_dir = out_dir.parent / f".{out_dir.name}_unpacked_raw"
    shutil.rmtree(unpack_dir, ignore_errors=True)
    search_paths = unpack_archive_if_needed(source, unpack_dir)
    testcases = find_import_testcases(search_paths, max_tests=max_tests)

    print(f"Scanning raw fuzzer suspect testcases from {source}...")
    print(f"Found {len(testcases)} candidate testcase(s) to triage.")

    if not testcases:
        print(f"Notice: No HTML testcases found in {source}.")
        return {
            "fatal_error": False,
            "total_scanned": 0,
            "passed": 0,
            "timeouts": 0,
            "known_crashes": 0,
            "new_crashes": 0,
            "errors": 0,
            "signatures_added": 0,
            "added_signatures": [],
        }

    effective_args = (
        list(servo_args)
        if servo_args is not None
        else (
            ["-xfz", "--enable-experimental-web-platform-features"]
            if engine == "servo"
            else default_args_for_engine(engine)
        )
    )

    # Health check
    print(f"Performing health check: {binary_path} about:blank ...")
    health = run_single_test(
        binary=binary_path,
        testcase=Path("about:blank"),
        servo_args=effective_args,
        timeout=10.0,
    )
    if health.status in (TestStatus.NEW_CRASH, TestStatus.ERROR):
        print(
            f"FATAL: servoshell failed health check on about:blank! "
            f"(status={health.status.value}, exit_code={health.exit_code})"
        )
        if health.error_message:
            print(f"Error: {health.error_message}")
        if health.combined_output:
            print(health.combined_output)
        detail = health.error_message or health.combined_output
        err_msg = f"Health check on about:blank failed: {detail}" if detail else "Health check on about:blank failed"
        return {"fatal_error": True, "error": err_msg}
    print("Health check passed.")

    servo_version = get_servo_version(binary_path)
    sig_path = Path(signatures_path).resolve()
    history_path = (Path(fixed_history_path) if fixed_history_path else default_fixed_history_path(sig_path)).resolve()
    signatures = load_signatures(sig_path) if sig_path.exists() else []
    fixed_signatures = load_signatures(history_path) if history_path.exists() else []
    print(f"Loaded {len(signatures)} known crash signatures and {len(fixed_signatures)} historical fixed signatures.")
    print(f"Triaging {len(testcases)} tests with {concurrency} workers (timeout={timeout}s)...\n")

    seen_in_batch: dict[tuple[str, str], tuple[str, int]] = {}

    def on_result(res: TestResult, current: int, total: int) -> None:
        prefix = f"[{current:4d}/{total:4d}]"
        name = res.testcase.name
        if res.status == TestStatus.PASS:
            print(f"{prefix} PASS        : {name} ({res.duration:.2f}s)")
        elif res.status == TestStatus.KNOWN_CRASH:
            print(f"{prefix} KNOWN CRASH: {name} -> {res.matched_signature_id} ({res.duration:.2f}s)")
        elif res.status == TestStatus.REGRESSION:
            print(f"{prefix} REGRESSION : {name} -> {res.matched_signature_id} ({res.matched_issue}) ({res.duration:.2f}s)")
        elif res.status == TestStatus.NEW_CRASH:
            if res.crash_info:
                key = (
                    normalize_panic_message(res.crash_info.message),
                    normalize_source_path(res.crash_info.source_file),
                )
                if key not in seen_in_batch:
                    desc_id = generate_descriptive_name(res.crash_info)
                    seen_in_batch[key] = (desc_id, 1)
                    print(f"{prefix} NEW CRASH  : {name} -> [{desc_id}] {res.crash_info.message} ({res.duration:.2f}s)")
                else:
                    desc_id, count = seen_in_batch[key]
                    seen_in_batch[key] = (desc_id, count + 1)
                    print(f"{prefix} DUP CRASH  : {name} -> {desc_id} (#{count + 1}) ({res.duration:.2f}s)")
            else:
                print(f"{prefix} NEW CRASH  : {name} -> Unexpected crash ({res.duration:.2f}s)")
        elif res.status == TestStatus.TIMEOUT:
            print(f"{prefix} TIMEOUT    : {name} (> {timeout}s)")
        else:
            print(f"{prefix} ERROR      : {name} ({res.error_message})")

    effective_reduce_timeout = float(timeout) if reduce_timeout is None else float(reduce_timeout)

    summary = run_suite(
        binary=binary_path,
        testcases=testcases,
        servo_args=effective_args,
        timeout=timeout,
        concurrency=concurrency,
        signatures=signatures,
        fixed_signatures=fixed_signatures,
        on_result=on_result,
        attempts=attempts,
        engine=engine,
    )

    write_artifacts(summary, output_dir=out_dir, servo_version=servo_version)

    corpus_out = Path(corpus_dir).resolve() if corpus_dir else None
    added_sigs: list[CrashSignature] = []

    if summary.has_new_crashes:
        print(f"\nDeduplicating {summary.new_crashes + summary.regressions} crash reproducer(s)...")
        added_sigs = sync_draft_signatures(
            triage_dir=out_dir,
            signatures_path=sig_path,
            corpus_out_dir=corpus_out,
            drafts_path=drafts_path,
            reduce_binary=binary_path if reduce else None,
            reduce_timeout=effective_reduce_timeout,
            servo_args=effective_args,
            fixed_history_path=history_path,
            lookup_github=lookup_github,
            reduce_max_seconds=reduce_max_seconds,
            include_regressions=include_regressions,
        )

    shutil.rmtree(unpack_dir, ignore_errors=True)

    print("\n" + "=" * 72)
    print("                 CRASH IMPORT & TRIAGE SUMMARY")
    print("=" * 72)
    print(f"Total Suspects Scanned : {len(testcases)}")
    print(f"Benign / Passed        : {summary.passed} (discarded)")
    print(f"Timeouts / Hangs       : {summary.timeouts} (discarded)")
    print(f"Known Crashes          : {summary.known_crashes} (already tracked)")
    print(f"Historical Regressions : {summary.regressions} (closed issues reappeared)")
    print(f"Execution Errors       : {summary.errors}")
    print(f"New Crashes Triaged    : {summary.new_crashes}")
    print(f"Unique New Panics      : {len(added_sigs)} (after deduplication)")
    if added_sigs:
        print("------------------------------------------------------------------------")
        for s in added_sigs:
            sig_name = s["id"]
            print(f"  * {sig_name}: {s['message'][:50]}... ({s['source_file']})")
            if corpus_out:
                corpus_file = corpus_out / f"{sig_name}.html"
                print(f"    Corpus file: {corpus_file}")
    print("=" * 72 + "\n")

    return {
        "fatal_error": False,
        "total_scanned": len(testcases),
        "passed": summary.passed,
        "timeouts": summary.timeouts,
        "known_crashes": summary.known_crashes,
        "regressions": summary.regressions,
        "new_crashes": summary.new_crashes,
        "errors": summary.errors,
        "signatures_added": len(added_sigs),
        "added_signatures": added_sigs,
    }
