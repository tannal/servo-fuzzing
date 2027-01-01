from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from servo_fuzzing.bisect import BisectResult, Nightly, fetch_ladybird_nightlies
from servo_fuzzing.executor import (
    AdaptiveTimeoutController,
    SuiteSummary,
    TestResult,
    TestStatus,
    infer_generator,
)
from servo_fuzzing.nightly import (
    select_ladybird_download,
    select_ladybird_github_artifact,
)
from servo_fuzzing.parser import normalize_source_path, parse_crash
from servo_fuzzing.profiles import (
    format_pref_args,
    generate_pref_combinations,
    resolve_profiles,
)
from servo_fuzzing.reporter import write_artifacts
from servo_fuzzing.signatures import sync_draft_signatures


def test_servo_profiles_and_pref_combos():
    profiles = resolve_profiles("servo", "default,layout-unstable,accessibility")
    assert [p.name for p in profiles] == ["default", "layout-unstable", "accessibility"]
    assert "--pref=mathml_core_enabled=true" in profiles[1].args
    assert "--pref=expensive_accessibility_test_assertions_enabled=true" in profiles[2].args

    combos = generate_pref_combinations("servo", count=3, seed=42)
    assert len(combos) == 3
    assert all(p.engine == "servo" for p in combos)
    assert all(any(a.startswith("--pref=") for a in p.args) for p in combos)

    with_extra = resolve_profiles("servo", "stable", prefs=["mathml_core_enabled=true", "dom_webgpu_enabled"])
    assert "--pref=mathml_core_enabled=true" in with_extra[0].args
    assert "--pref=dom_webgpu_enabled=true" in with_extra[0].args


def test_ladybird_profiles_and_pref_mapping():
    profiles = resolve_profiles("ladybird", "default,test-internals,mobile")
    assert [p.name for p in profiles] == ["default", "test-internals", "mobile"]
    assert "--headless=layout-tree" in profiles[0].args
    assert "--expose-internals-object" in profiles[1].args
    assert "--window-width" in profiles[2].args

    mapped = format_pref_args(
        "ladybird",
        ["test_mode=true", "feature:gpu_painting=false", "feature:experimental_foo=true", "window_width=400"],
    )
    assert "--test-mode" in mapped
    assert "--disable-features=gpu_painting" in mapped
    assert "--force-enable-features=experimental_foo" in mapped
    assert "--window-width" in mapped and "400" in mapped


def test_ladybird_crash_parsing():
    verify_out = (
        "VERIFICATION FAILED: !is_empty() at /home/runner/work/ladybird/ladybird/Libraries/LibWeb/Layout/BlockFormattingContext.cpp:412\n"
        "0: 0x555555 Web::Layout::BlockFormattingContext::run()\n"
    )
    info = parse_crash(verify_out)
    assert info is not None
    assert "VERIFICATION FAILED: !is_empty()" in info.message
    assert info.source_file == "Libraries/LibWeb/Layout/BlockFormattingContext.cpp"
    assert info.line == 412

    ubsan_out = "/src/Libraries/LibJS/Runtime/VM.cpp:99:12: runtime error: signed integer overflow"
    info2 = parse_crash(ubsan_out)
    assert info2 is not None
    assert "signed integer overflow" in info2.message
    assert info2.source_file == "Libraries/LibJS/Runtime/VM.cpp"
    assert info2.line == 99

    proc_out = "WebContent process crashed!"
    info3 = parse_crash(proc_out)
    assert info3 is not None
    assert "WebContent process crashed" in info3.message
    assert normalize_source_path("/tmp/build/Services/WebContent/ConnectionFromClient.cpp:10") == (
        "Services/WebContent/ConnectionFromClient.cpp"
    )


def test_adaptive_timeout_controller_caps_noisy_generator():
    ctrl = AdaptiveTimeoutController(
        base_timeout=2.0,
        target_rate=0.15,
        min_timeout=1.0,
        max_timeout=4.0,
        warmup=10,
        per_generator_timeouts={"freedom": 1.5},
        mode="cap",
    )
    assert ctrl.timeout_for("freedom") == 1.5
    assert ctrl.timeout_for("domato") == 2.0
    for _ in range(10):
        ctrl.record("freedom", TestStatus.TIMEOUT)
    assert ctrl.timeout_for("freedom") < 1.5


def test_ladybird_release_and_github_artifact_selection():
    sample_release = {
        "version": "2026.53.1",
        "downloads": [
            {"platform": "Linux", "architecture": "x86_64", "name": "ladybird-2026.53.1-Linux-x86_64.AppImage", "url": "https://example/lb.AppImage", "sha256": "abc"},
            {"platform": "macOS", "architecture": "arm64", "name": "ladybird-2026.53.1-macOS-arm64.dmg", "url": "https://example/lb.dmg", "sha256": "def"},
        ],
    }
    dl = select_ladybird_download(sample_release, os_override="linux", arch_override="x86_64")
    assert dl["name"].endswith(".AppImage")

    gh_artifacts = [
        {"name": "ladybird-dbgsym_0.1.0-1~ubuntu24.04_amd64.deb", "expired": False},
        {"name": "ladybird_0.1.0-1~ubuntu24.04_amd64.deb", "expired": False},
        {"name": "ladybird-macOS-arm64.tar.xz", "expired": False},
    ]
    picked_linux = select_ladybird_github_artifact(gh_artifacts, os_override="linux", arch_override="x86_64")
    assert picked_linux["name"] == "ladybird_0.1.0-1~ubuntu24.04_amd64.deb"
    picked_mac = select_ladybird_github_artifact(gh_artifacts, os_override="macos", arch_override="aarch64")
    assert picked_mac["name"] == "ladybird-macOS-arm64.tar.xz"


def test_ladybird_bisect_compare_url_and_fetch():
    fake_releases = [
        {
            "version": "2026.53.1",
            "downloads": [{"platform": "Linux", "architecture": "x86_64", "name": "a.AppImage", "url": "https://x/2.AppImage"}],
        },
        {
            "version": "2026.52.0",
            "downloads": [{"platform": "Linux", "architecture": "x86_64", "name": "b.AppImage", "url": "https://x/1.AppImage"}],
        },
    ]
    with mock.patch("servo_fuzzing.bisect.fetch_ladybird_releases", return_value=fake_releases):
        nightlies = fetch_ladybird_nightlies(os_override="linux", arch_override="x86_64")
    assert [n.tag for n in nightlies] == ["2026.52.0", "2026.53.1"]
    res = BisectResult(last_good=nightlies[0], first_bad=nightlies[1], tested={})
    assert res.compare_url == "https://github.com/LadybirdBrowser/ladybird/compare/2026.52.0...2026.53.1"


def test_bisect_skip_broken_builds_and_pre_existing():
    from servo_fuzzing.bisect import bisect_nightlies

    builds = [Nightly(tag=f"2026-12-{d:02d}", sha=f"sha{d:02d}", asset_url=f"https://x/{d}.tar.gz") for d in range(1, 9)]

    # Build 5 is broken (raises), regression introduced at build 6
    def probe(n: Nightly):
        day = int(n.tag.split("-")[-1])
        if day == 5:
            raise RuntimeError("corrupt tarball")
        return day >= 6

    res = bisect_nightlies(builds, probe)
    assert res.last_good.tag == "2026-12-04"
    assert res.first_bad.tag == "2026-12-06"
    assert res.tested["2026-12-05"] == "skip"

    # Pre-existing bug (reproduces on all builds)
    pre = bisect_nightlies(builds, lambda _n: True, allow_pre_existing=True)
    assert pre.pre_existing is True
    assert pre.compare_url is None


def test_bisect_normalized_matching_ignores_dynamic_numbers(tmp_path: Path):
    from servo_fuzzing.bisect import reproduces
    from servo_fuzzing.parser import parse_crash

    tc = tmp_path / "case.html"
    tc.write_text("<html></html>")
    fake_res = TestResult(
        testcase=tc,
        status=TestStatus.NEW_CRASH,
        exit_code=101,
        combined_output="index out of bounds: the len is 12 but the index is 99 (thread Script#1, at components/shared/paint/display_list.rs:515)",
        crash_info=parse_crash("index out of bounds: the len is 12 but the index is 99 (thread Script#1, at components/shared/paint/display_list.rs:515)"),
    )
    with mock.patch("servo_fuzzing.bisect.run_single_test", return_value=fake_res):
        assert reproduces(
            binary=tmp_path / "servoshell",
            testcase=tc,
            attempts=1,
            target_message="index out of bounds: the len is 7 but the index is 16",
            target_source_file="components/shared/paint/display_list.rs",
        )


def test_std_panic_pattern_with_thread_id_and_ladybird_hooks(tmp_path: Path):
    import sys
    from servo_fuzzing.executor import run_single_test
    from servo_fuzzing.ladybird import filter_cpptrace_frames, is_benign_exit, strip_ansi

    # Generic: Rust 1.85+ thread ID in panic line
    rust_tid = "\x1b[31mthread '<unnamed>' (235492) panicked at library/core/src/slice/index.rs:120:5:\nindex out of bounds\x1b[0m\n"
    clean = strip_ansi(rust_tid)
    info = parse_crash(clean)
    assert info is not None
    assert info.thread == "<unnamed>"
    assert info.source_file == "library/core/src/slice/index.rs"
    assert info.line == 120
    assert info.message == "index out of bounds"

    # Ladybird-only: cpptrace frame filtering & benign navigation exit=1
    frames = ["0x55555 in ???", "Web::Layout::BlockFormattingContext::run", "???", "__libc_start_main"]
    assert filter_cpptrace_frames(frames) == ["Web::Layout::BlockFormattingContext::run"]
    assert is_benign_exit(1, "Unable to get page info: The displayed page changed before sending its info")
    assert not is_benign_exit(139, "Unable to get page info: The displayed page changed before sending its info")

    # Ladybird-only: zealous-gc timeout multiplier is 4.0 (Servo stays 2.0)
    assert resolve_profiles("ladybird", "zealous-gc")[0].timeout_multiplier == 4.0
    assert resolve_profiles("servo", "zealous-gc")[0].timeout_multiplier == 2.0

    # Ladybird-only: early-stop terminates respawning process immediately on crash marker
    fake_lb = tmp_path / "fake_lb.py"
    fake_lb.write_text(
        "import sys, time\n"
        "sys.stderr.write('VERIFICATION FAILED: x > 0 at Libraries/LibWeb/DOM/Node.cpp:42\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    tc = tmp_path / "t.html"
    tc.write_text("<html></html>")
    res = run_single_test([sys.executable, str(fake_lb)], tc, servo_args=[], timeout=5.0, engine="ladybird")
    assert res.status == TestStatus.NEW_CRASH
    assert res.crash_info is not None
    assert "VERIFICATION FAILED: x > 0" in res.crash_info.message
    assert res.duration < 2.5


def test_artifacts_preserve_servo_args_and_breakdown(tmp_path: Path):
    tc = tmp_path / "freedom" / "html-0001.html"
    tc.parent.mkdir(parents=True)
    tc.write_text("<html>crash</html>", encoding="utf-8")
    assert infer_generator(tc) == "freedom"

    crash = parse_crash("assertion failed: x > 0 (thread Main, at components/layout/flow.rs:10)")
    res = TestResult(
        testcase=tc,
        status=TestStatus.NEW_CRASH,
        exit_code=101,
        duration=0.4,
        combined_output="assertion failed: x > 0 (thread Main, at components/layout/flow.rs:10)",
        crash_info=crash,
        servo_args=["-xfz", "--pref=mathml_core_enabled=true"],
        profile="layout-unstable",
        generator="freedom",
    )
    summary = SuiteSummary(total=1, new_crashes=1, duration=0.4, results=[res], engine="servo")
    out_dir = tmp_path / "triage"
    write_artifacts(summary, out_dir, servo_version="servo-test")

    summary_json = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary_json["by_generator"]["freedom"]["new_crashes"] == 1
    assert summary_json["by_profile"]["layout-unstable"]["new_crashes"] == 1

    args_files = list((out_dir / "new_crashes").rglob("servo_args.json"))
    assert len(args_files) == 1
    saved = json.loads(args_files[0].read_text(encoding="utf-8"))
    assert saved["profile"] == "layout-unstable"
    assert "--pref=mathml_core_enabled=true" in saved["args"]

    sigs_path = tmp_path / "rust-panic.json"
    sigs_path.write_text('{"schema_version": 1, "signatures": []}\n', encoding="utf-8")
    corpus_dir = tmp_path / "corpus"
    added = sync_draft_signatures(triage_dir=out_dir, signatures_path=sigs_path, corpus_out_dir=corpus_dir)
    assert len(added) == 1
    saved_corpus_args = json.loads((corpus_dir / f"{added[0]['id']}.args.json").read_text(encoding="utf-8"))
    assert "--pref=mathml_core_enabled=true" in saved_corpus_args["args"]
