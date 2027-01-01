from __future__ import annotations

import argparse
import math
import os
import signal
import subprocess
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Optional

from .collect import collect_panics
from .executor import TestStatus, run_single_test, run_suite
from .generators import GeneratorManager
from .profiles import SUPPORTED_ENGINES, normalize_engine, resolve_profiles
from .reporter import print_cli_summary, write_artifacts
from .runner import get_servo_version, parse_generator_timeouts
from .signatures import default_fixed_history_path, load_signatures


def upload_corpus_for_triage(
    corpus: Path,
    engine: str = "servo",
    repo: Optional[str] = None,
    tag: str = "incoming",
) -> bool:
    """Package `corpus` and upload to the `incoming` release, then dispatch `triage.yml`."""
    htmls = sorted(corpus.rglob("*.html")) if corpus.is_dir() else []
    if not htmls:
        print(f"No new panic corpus in {corpus}; skipping upload.", flush=True)
        return False

    target_repo = repo or os.environ.get("SERVO_FUZZING_REPO", "tannal/servo-fuzzing")
    asset = corpus.parent / "new-panic-corpus.tar.gz"
    with tarfile.open(asset, "w:gz") as tar:
        for item in sorted(corpus.iterdir()):
            tar.add(item, arcname=item.name)

    view = subprocess.run(["gh", "release", "view", tag, "--repo", target_repo], capture_output=True, check=False)
    if view.returncode == 0:
        subprocess.run(["gh", "release", "upload", tag, str(asset), "--repo", target_repo, "--clobber"], check=True)
    else:
        subprocess.run(
            ["gh", "release", "create", tag, str(asset), "--repo", target_repo, "--prerelease", "--title", "Incoming Crash Bundle"],
            check=True,
        )
    subprocess.run(
        [
            "gh", "workflow", "run", "triage.yml", "--repo", target_repo,
            "-f", f"release_tag={tag}",
            "-f", f"asset_name={asset.name}",
            "-f", f"engine={engine}",
            "-f", "source=source:continuous",
        ],
        check=True,
    )
    print(f"Uploaded {len(htmls)} crash reproducer(s) and triggered triage.yml on {target_repo}.", flush=True)
    return True


def run_campaign(args: argparse.Namespace, stop: threading.Event) -> int:
    engine = normalize_engine(getattr(args, "engine", "servo"))
    binary = Path(args.binary).resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f"{engine} binary is not executable: {binary}")
    if args.count <= 0 or args.jobs <= 0 or args.iterations < 0:
        raise ValueError("count/jobs must be positive; iterations must be zero or positive")
    if not math.isfinite(args.timeout) or args.timeout <= 0 or not math.isfinite(args.pause) or args.pause < 0:
        raise ValueError("timeout must be positive and pause nonnegative, both finite")

    sig_path = Path(args.signatures)
    signatures = load_signatures(sig_path) if sig_path.exists() else []
    history_path = default_fixed_history_path(sig_path)
    fixed_signatures = load_signatures(history_path) if history_path.exists() else []

    profile_spec = getattr(args, "profile", None)
    prefs = getattr(args, "pref", None)
    pref_combos = int(getattr(args, "pref_combos", 0) or 0)
    seed = getattr(args, "seed", None)
    per_gen_timeouts = parse_generator_timeouts(getattr(args, "generator_timeout", None))
    target_timeout_rate = getattr(args, "target_timeout_rate", None)
    timeout_adapt_mode = getattr(args, "timeout_adapt_mode", "cap")

    resolved_profiles = None
    if profile_spec or prefs or pref_combos or engine != "servo":
        resolved_profiles = resolve_profiles(
            engine=engine,
            profile_spec=profile_spec or "default",
            extra_args=args.servo_arg,
            prefs=prefs,
            pref_combos=pref_combos,
            seed=seed,
        )
        servo_args = list(resolved_profiles[0].args)
    else:
        servo_args = args.servo_arg or ["-xfz", "--enable-experimental-web-platform-features"]

    health = run_single_test(binary=binary, testcase=Path("about:blank"), servo_args=servo_args, timeout=10)
    if health.status != TestStatus.PASS:
        raise ValueError(f"{engine} health check failed: {health.combined_output or health.error_message}")

    manager = GeneratorManager(
        generators_dir=Path(args.generators_dir).resolve() if args.generators_dir else None,
        domato_path=Path(args.domato_path).resolve() if args.domato_path else None,
        freedom_path=Path(args.freedom_path).resolve() if args.freedom_path else None,
        minerva_path=Path(args.minerva_path).resolve() if args.minerva_path else None,
    )
    if args.clone:
        manager.clone_all()
    if not any(gen.is_installed for gen in manager.generators.values()):
        raise ValueError("No generators installed; pass --clone or supply generator paths")

    output, corpus = Path(args.output).resolve(), Path(args.corpus).resolve()
    output.mkdir(parents=True, exist_ok=True)
    version = get_servo_version(binary)
    found_crash = False
    iteration = 0

    while not stop.is_set() and (args.iterations == 0 or iteration < args.iterations):
        iteration += 1
        report = Path(tempfile.mkdtemp(prefix=f"round-{iteration:06d}-", dir=output))
        print(f"\n=== Campaign round {iteration}: {report} ===", flush=True)

        with tempfile.TemporaryDirectory(prefix="generated-", dir=report) as directory:
            generated = manager.generate_all(Path(directory), count_per_generator=args.count, auto_clone=False)
            cases = []
            for tool, batch in generated.items():
                for case in batch:
                    case = Path(case).resolve()
                    named = case.with_name(f"{tool}-{case.name}")
                    case.rename(named)
                    cases.append(named)
            cases = sorted(set(cases))
            if stop.is_set():
                break
            if not cases:
                raise ValueError("Generators produced no testcases; stopping.")

            summary = run_suite(
                binary=binary,
                testcases=cases,
                servo_args=servo_args,
                timeout=args.timeout,
                concurrency=args.jobs,
                signatures=signatures,
                fixed_signatures=fixed_signatures,
                profiles=resolved_profiles,
                engine=engine,
                per_generator_timeouts=per_gen_timeouts or None,
                target_timeout_rate=target_timeout_rate,
                timeout_adapt_mode=timeout_adapt_mode,
            )
            write_artifacts(summary, report, servo_version=version)
            copied = collect_panics(report, corpus)
            print_cli_summary(summary)
            print(f"Preserved {copied} new panic input(s) in {corpus}", flush=True)
            found_crash |= summary.has_new_crashes
            if summary.errors:
                raise ValueError(f"Replay encountered {summary.errors} error(s); see {report}")

        if args.iterations == 0 or iteration < args.iterations:
            stop.wait(args.pause)

    if getattr(args, "upload", False) and found_crash:
        upload_corpus_for_triage(corpus, engine=engine)
    return 1 if found_crash else 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Continuous fuzzing campaign")
    parser.add_argument("--binary", default="./servo/servoshell")
    parser.add_argument("--engine", choices=SUPPORTED_ENGINES, default="servo")
    parser.add_argument(
        "--signatures",
        default=str(Path(__file__).resolve().parent.parent / "signatures/rust-panic.json"),
    )
    parser.add_argument("--output", default="target/campaign", help="Output directory for reports")
    parser.add_argument("--corpus", default="target/panic-corpus", help="Directory for new panic inputs")
    parser.add_argument("--count", type=int, default=30, help="Inputs per installed generator per round")
    parser.add_argument("--iterations", type=int, default=0, help="Rounds to run (0 for continuous)")
    parser.add_argument("--jobs", "-j", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--pause", type=float, default=1.0)
    parser.add_argument("--servo-arg", action="append", help="Extra browser arguments")
    parser.add_argument("--profile", default=None, help="Fuzzing profile(s): name, comma-list, 'all', or 'random:N'")
    parser.add_argument("--pref", action="append", default=None, help="Extra --pref key=val (repeatable)")
    parser.add_argument("--pref-combos", type=int, default=0, help="Append N randomized --pref combination profiles")
    parser.add_argument("--seed", type=int, default=None, help="Random seed for --pref combination sampling")
    parser.add_argument("--target-timeout-rate", type=float, default=None, help="Target max timeout rate (e.g. 0.15)")
    parser.add_argument("--generator-timeout", action="append", default=None, help="Per-generator timeout override")
    parser.add_argument("--timeout-adapt-mode", choices=["cap", "expand"], default="cap")
    parser.add_argument("--generators-dir")
    for name in ("domato", "freedom", "minerva"):
        parser.add_argument(f"--{name}-path")
    parser.add_argument("--clone", action="store_true", help="Clone missing generators before starting")
    args = parser.parse_args(argv)

    stop = threading.Event()
    received = []

    def request_stop(number: int, frame: object) -> None:
        if not received:
            print("\nStopping after the current batch.", flush=True)
        received.append(number)
        stop.set()

    previous = {number: signal.signal(number, request_stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        result = run_campaign(args, stop)
        return 128 + received[0] if received else result
    except (OSError, ValueError) as error:
        print(f"Campaign failed: {error}", flush=True)
        return 2
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
