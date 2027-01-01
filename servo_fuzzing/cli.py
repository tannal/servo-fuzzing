from __future__ import annotations

import argparse
import shlex
import signal
import sys
import threading
from pathlib import Path
from typing import Optional

from .bundle import DEFAULT_MAX_TIMEOUT_TESTS, pack_bundle
from .campaign import run_campaign
from .evidence import gather_evidence
from .executor import DEFAULT_SERVO_ARGS
from .generators import GeneratorManager
from .github_sync import sync_signatures_from_github
from .nightly import (
    DEFAULT_NIGHTLY_REPO,
    LADYBIRD_RELEASES_URL,
    detect_platform,
    download_ladybird_nightly,
    download_latest_nightly,
    fetch_ladybird_releases,
    nightly_download_url,
    select_ladybird_download,
)
from .profiles import (
    SUPPORTED_ENGINES,
    default_args_for_engine,
    default_binary_for_engine,
    default_history_for_engine,
    default_signatures_for_engine,
    get_profiles,
    normalize_engine,
    resolve_profiles,
)
from .proposals import (
    file_upstream_issues,
    format_filing_summary,
    propose_panics,
)
from .runner import main as runner_main
from .signatures import load_signatures, sync_draft_signatures


def _print_profiles(engine: str) -> int:
    eng = normalize_engine(engine)
    print(f"Available {eng} fuzzing profiles:")
    for name, prof in get_profiles(eng).items():
        print(f"  {name:18s} -> {' '.join(prof.args)}")
        print(f"  {'':18s}    {prof.description}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    engine = normalize_engine(args.engine)
    if args.list_profiles:
        return _print_profiles(engine)
    binary = args.binary or default_binary_for_engine(engine)
    signatures = args.signatures or default_signatures_for_engine(engine)
    runner_args = [
        "--binary",
        binary,
        "--engine",
        engine,
        "--signatures",
        signatures,
        "--output",
        args.output,
    ]
    if args.config:
        runner_args.extend(["--config", args.config])
    if args.testcases:
        runner_args.append("--testcases")
        runner_args.extend(args.testcases)
    if args.bundle:
        runner_args.extend(["--bundle", args.bundle])
    if args.force_download:
        runner_args.append("--force-download")
    if args.timeouts:
        runner_args.extend(["--timeouts", args.timeouts])
    if args.jobs:
        runner_args.extend(["-j", str(args.jobs)])
    if args.timeout:
        runner_args.extend(["--timeout", str(args.timeout)])
    if args.profile:
        runner_args.extend(["--profile", args.profile])
    for pref in args.pref or []:
        runner_args.extend(["--pref", pref])
    for sarg in args.servo_arg or []:
        runner_args.extend(["--servo-arg", sarg])
    if args.pref_combos:
        runner_args.extend(["--pref-combos", str(args.pref_combos)])
    if args.seed is not None:
        runner_args.extend(["--seed", str(args.seed)])
    if args.target_timeout_rate is not None:
        runner_args.extend(["--target-timeout-rate", str(args.target_timeout_rate)])
    for gt in args.generator_timeout or []:
        runner_args.extend(["--generator-timeout", gt])
    if args.timeout_adapt_mode:
        runner_args.extend(["--timeout-adapt-mode", args.timeout_adapt_mode])
    if args.max_duration is not None:
        runner_args.extend(["--max-duration", str(args.max_duration)])
    if args.generate:
        runner_args.append("--generate")
    if args.generate_count:
        runner_args.extend(["--generate-count", str(args.generate_count)])
    if args.dry_run:
        runner_args.append("--dry-run")
    return runner_main(runner_args)


def cmd_fuzz(args: argparse.Namespace) -> int:
    engine = normalize_engine(args.engine)
    if args.list_profiles:
        return _print_profiles(engine)
    manager = GeneratorManager(
        generators_dir=Path(args.generators_dir).resolve() if args.generators_dir else None,
        domato_path=Path(args.domato_path).resolve() if args.domato_path else None,
        freedom_path=Path(args.freedom_path).resolve() if args.freedom_path else None,
        minerva_path=Path(args.minerva_path).resolve() if args.minerva_path else None,
    )

    if args.status:
        print("DOM Fuzzing Generators Status:")
        for name, info in manager.get_status().items():
            mark = "+" if info["installed"] else "-"
            print(f"  [{mark}] {name:8s} -> {info['path']}")
        return 0

    auto_clone = not args.no_clone
    if args.setup_only:
        results = manager.clone_all()
        print("Generator setup completed.")
        return 0 if all(results.values()) else 1

    if args.generate_only:
        output_dir = Path(args.output or "target/generated")
        count = args.count if args.count is not None else 100
        if auto_clone:
            manager.clone_all()
        if args.tool:
            gen = manager.generators[args.tool]
            if not gen.is_installed:
                print(f"Generator '{args.tool}' is not installed at {gen.local_path}.")
                return 1
            cases = gen.generate(output_dir=output_dir / args.tool, count=count)
            print(f"Generated {len(cases)} testcases in {output_dir / args.tool}.")
        else:
            results = manager.generate_all(
                output_dir=output_dir,
                count_per_generator=count,
                auto_clone=False,
            )
            print(f"Generated total of {sum(len(c) for c in results.values())} testcases across {len(results)} tools.")
        return 0

    campaign_args = argparse.Namespace(
        engine=engine,
        binary=args.binary or default_binary_for_engine(engine),
        signatures=args.signatures or default_signatures_for_engine(engine),
        output=args.output or "target/campaign",
        corpus=args.corpus,
        count=args.count if args.count is not None else 30,
        iterations=args.iterations,
        jobs=args.jobs,
        timeout=args.timeout,
        pause=args.pause,
        servo_arg=args.servo_arg,
        profile=args.profile,
        pref=args.pref,
        pref_combos=args.pref_combos,
        seed=args.seed,
        target_timeout_rate=args.target_timeout_rate,
        generator_timeout=args.generator_timeout,
        timeout_adapt_mode=args.timeout_adapt_mode,
        generators_dir=args.generators_dir,
        domato_path=args.domato_path,
        freedom_path=args.freedom_path,
        minerva_path=args.minerva_path,
        clone=auto_clone,
    )
    stop = threading.Event()
    received: list[int] = []

    def request_stop(number: int, _frame: object) -> None:
        if not received:
            print("\nStopping after the current batch.", flush=True)
        received.append(number)
        stop.set()

    previous = {number: signal.signal(number, request_stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        result = run_campaign(campaign_args, stop)
        return 128 + received[0] if received else result
    except (OSError, ValueError) as error:
        print(f"Campaign failed: {error}", flush=True)
        return 2
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def cmd_triage(args: argparse.Namespace) -> int:
    if not args.source and not args.from_triage and not args.from_proposals:
        print("Error: provide a crash source path, --from-triage DIR, or --from-proposals DIR.", file=sys.stderr)
        return 1

    engine = normalize_engine(args.engine)
    binary_str = args.binary or default_binary_for_engine(engine)
    signatures_path = Path(args.signatures or default_signatures_for_engine(engine))
    history_path = Path(args.history or default_history_for_engine(engine))
    proposals_dir = Path(args.from_proposals or args.proposals)

    if args.profile or args.pref:
        resolved_triage_args = list(
            resolve_profiles(
                engine=engine,
                profile_spec=args.profile or "default",
                extra_args=shlex.split(args.servo_args) if args.servo_args else None,
                prefs=args.pref,
            )[0].args
        )
    elif args.servo_args:
        resolved_triage_args = shlex.split(args.servo_args)
    else:
        resolved_triage_args = (
            list(DEFAULT_SERVO_ARGS) if engine == "servo" else default_args_for_engine(engine)
        )

    if args.sync and engine == "servo":
        try:
            sync_signatures_from_github(
                signatures_path=signatures_path,
                history_path=history_path,
                repo="servo/servo",
                token=None,
            )
        except Exception as exc:
            print(f"Warning: upstream signature sync failed ({exc}); continuing with local signatures.")

    if not args.from_proposals:
        corpus_dir = Path(args.corpus) if args.corpus else None
        if args.source:
            from .importer import import_crashes

            output_dir = Path(args.output)
            drafts_path = Path(args.drafts) if args.drafts else output_dir / "draft-signatures.json"
            result = import_crashes(
                source=Path(args.source),
                binary=Path(binary_str),
                signatures_path=signatures_path,
                corpus_dir=corpus_dir,
                output_dir=output_dir,
                drafts_path=drafts_path,
                timeout=args.timeout,
                concurrency=args.jobs,
                max_tests=args.max_tests,
                reduce=not args.no_reduce,
                reduce_timeout=args.reduce_timeout,
                lookup_github=args.lookup_github,
                attempts=args.attempts,
                reduce_max_seconds=args.reduce_max_seconds,
                include_regressions=args.include_regressions,
                engine=engine,
                servo_args=resolved_triage_args,
            )
            if result.get("fatal_error"):
                return 2
        else:
            triage_dir = Path(args.from_triage)
            drafts_path = Path(args.drafts) if args.drafts else triage_dir / "draft-signatures.json"
            added = sync_draft_signatures(
                triage_dir=triage_dir,
                signatures_path=signatures_path,
                corpus_out_dir=corpus_dir,
                drafts_path=drafts_path,
                reduce_binary=None if args.no_reduce else binary_str,
                reduce_timeout=args.reduce_timeout or args.timeout,
                servo_args=resolved_triage_args,
                lookup_github=args.lookup_github,
                reduce_max_seconds=args.reduce_max_seconds,
                include_regressions=args.include_regressions,
            )
            print(f"Found {len(added)} unique new panic signature(s) not in {signatures_path}")

        should_propose = args.propose or args.bisect or args.file_issues
        if should_propose and drafts_path.is_file():
            binary = Path(binary_str)
            propose_panics(
                drafts_path=drafts_path,
                corpus_dir=corpus_dir or Path("target/panic-corpus"),
                out_dir=proposals_dir,
                gather=lambda tc, regresses_issue=None, servo_args=None: gather_evidence(
                    binary=binary,
                    testcase=tc,
                    servo_args=servo_args if servo_args is not None else resolved_triage_args,
                    attempts=args.attempts,
                    timeout=args.timeout,
                    bisect=args.bisect,
                    cache_dir=Path(args.cache_dir),
                    token=args.token,
                    regresses_issue=regresses_issue,
                    engine=engine,
                ),
                target_repo=args.repo,
                limit=args.max_panics,
                token=args.token,
                fixed_history_path=history_path,
            )

    if args.file_issues:
        issue_labels = [f"engine:{engine}"]
        if getattr(args, "source_label", None):
            issue_labels.append(args.source_label)
        records = file_upstream_issues(
            proposals_dir=proposals_dir,
            repo=args.repo,
            token=args.token,
            dry_run=args.dry_run,
            signatures_path=signatures_path,
            history_path=history_path,
            extra_labels=issue_labels,
        )
        summary = format_filing_summary(records, args.repo)
        print("\n" + summary)
        if args.summary:
            with open(args.summary, "a", encoding="utf-8") as summary_file:
                summary_file.write(summary)

    return 0


def _validate_signature_file(sig_path: Path) -> bool:
    try:
        sigs = load_signatures(sig_path)
        print(f"Signatures database {sig_path} is valid ({len(sigs)} signatures).")
        return True
    except Exception as exc:
        print(f"Validation failed for {sig_path}: {exc}")
        return False


def cmd_sync(args: argparse.Namespace) -> int:
    sig_path = Path(args.signatures)
    hist_path = Path(args.history) if args.history else None

    if args.validate_only:
        ok = _validate_signature_file(sig_path)
        if hist_path and hist_path.exists():
            ok = _validate_signature_file(hist_path) and ok
        return 0 if ok else 1

    result = sync_signatures_from_github(
        signatures_path=sig_path,
        history_path=hist_path or Path("signatures/fixed-history.json"),
        repo=args.repo,
        token=args.token,
        dry_run=args.dry_run,
    )
    summary = result.to_markdown(args.repo)
    print("\n" + summary)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as summary_file:
            summary_file.write(summary)

    if not args.dry_run:
        ok = _validate_signature_file(sig_path)
        if hist_path and hist_path.exists():
            ok = _validate_signature_file(hist_path) and ok
        return 0 if ok else 1
    return 0


def cmd_nightly(args: argparse.Namespace) -> int:
    engine = normalize_engine(args.engine)
    out_dir = Path(args.output or ("ladybird" if engine == "ladybird" else "servo"))
    try:
        if engine == "ladybird":
            if args.print_target:
                releases = fetch_ladybird_releases(releases_url=args.releases_url)
                rel = releases[0] if args.tag == "latest" else next(r for r in releases if r.get("version") == args.tag)
                item = select_ladybird_download(rel, os_override=args.os_override, arch_override=args.arch_override)
                print(f"engine=ladybird")
                print(f"version={rel.get('version')}")
                print(f"asset={item.get('name')}")
                print(f"url={item.get('url')}")
                print(f"sha256={item.get('sha256')}")
                return 0
            download_ladybird_nightly(
                output_dir=out_dir,
                tag=args.tag,
                releases_url=args.releases_url,
                os_override=args.os_override,
                arch_override=args.arch_override,
                verify=not args.no_verify,
                download_only=args.download_only,
                keep_archive=args.keep_archive,
                source=args.source,
                token=args.token,
            )
            return 0

        if args.print_target:
            target = detect_platform(os_override=args.os_override, arch_override=args.arch_override)
            url = nightly_download_url(target.asset_name, repo=args.repo, tag=args.tag)
            print(f"os={target.os_name}")
            print(f"arch={target.arch}")
            print(f"asset={target.asset_name}")
            print(f"format={target.archive_format}")
            print(f"binary={target.binary_name}")
            print(f"url={url}")
            if target.note:
                print(f"note={target.note}")
            return 0

        download_latest_nightly(
            output_dir=out_dir,
            tag=args.tag,
            repo=args.repo,
            os_override=args.os_override,
            arch_override=args.arch_override,
            token=args.token,
            verify=not args.no_verify,
            download_only=args.download_only,
            keep_archive=args.keep_archive,
        )
        return 0
    except Exception as exc:
        print(f"Error downloading {engine} nightly: {exc}", file=sys.stderr)
        return 1


def cmd_bundle(args: argparse.Namespace) -> int:
    binary = Path(args.binary) if args.binary else None
    pack_bundle(
        source_dir=Path(args.source),
        output_tar=Path(args.output),
        max_tests=args.max_tests,
        filter_timeouts_with_binary=binary,
        timeout=args.timeout,
        from_triage=Path(args.from_triage) if args.from_triage else None,
        jobs=args.jobs,
        include_timeouts=args.timeouts == "include",
        max_timeout_tests=args.max_timeout_tests,
        per_generator=args.per_generator,
        version=args.version,
        servo_version=args.servo_version,
    )
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="servo-fuzzing",
        description="Servo Fuzzing Command Line Interface",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # 1. run
    p_run = subparsers.add_parser("run", help="Replay testcases or a bundle against servoshell or ladybird")
    p_run.add_argument("--engine", choices=SUPPORTED_ENGINES, default="servo", help="Browser engine (servo or ladybird)")
    p_run.add_argument("--binary", default=None, help="Path to browser binary (default: ./servo/servoshell or ./ladybird/ladybird)")
    p_run.add_argument("--config", default=None, help="Path to config file")
    p_run.add_argument("--signatures", default=None, help="Path to signatures file")
    p_run.add_argument("--output", default="target/fuzzing", help="Artifacts directory")
    p_run.add_argument("--testcases", nargs="*", default=None, help="Direct testcase directories or HTML files")
    p_run.add_argument("--bundle", default=None, help="Path, tag, or URL to testcase bundle (.tar.gz)")
    p_run.add_argument("--force-download", action="store_true", help="Force re-downloading bundle")
    p_run.add_argument("--timeouts", choices=["include", "exclude"], default="include")
    p_run.add_argument("-j", "--jobs", type=int, default=None, help="Parallel worker threads")
    p_run.add_argument("--timeout", type=float, default=None, help="Per-test timeout in seconds")
    p_run.add_argument("--profile", default=None, help="Fuzzing profile(s): name, comma-list, 'all', or 'random:N'")
    p_run.add_argument("--list-profiles", action="store_true", help="List available profiles for --engine and exit")
    p_run.add_argument("--pref", action="append", default=None, help="Extra --pref key=val (repeatable)")
    p_run.add_argument("--servo-arg", action="append", default=None, help="Extra raw browser CLI arg (repeatable)")
    p_run.add_argument("--pref-combos", type=int, default=0, help="Append N randomized --pref combination profiles")
    p_run.add_argument("--seed", type=int, default=None, help="Random seed for --pref combination sampling")
    p_run.add_argument("--target-timeout-rate", type=float, default=None, help="Target max timeout rate (e.g. 0.15)")
    p_run.add_argument("--generator-timeout", action="append", default=None, help="Per-generator timeout override, e.g. freedom=1.5")
    p_run.add_argument("--timeout-adapt-mode", choices=["cap", "expand"], default="cap")
    p_run.add_argument("--max-duration", type=float, default=None, help="Max total wall-clock seconds for the run")
    p_run.add_argument("--generate", action="store_true", help="Generate fresh tests before running")
    p_run.add_argument("--generate-count", type=int, default=100, help="Test cases per tool if --generate is set")
    p_run.add_argument("--dry-run", action="store_true", help="Validate config without running tests")
    p_run.set_defaults(func=cmd_run)

    # 2. fuzz
    p_fuzz = subparsers.add_parser("fuzz", help="Generate DOM testcases and/or run continuous fuzzing")
    p_fuzz.add_argument("--engine", choices=SUPPORTED_ENGINES, default="servo", help="Browser engine (servo or ladybird)")
    p_fuzz.add_argument("--binary", default=None, help="Path to browser binary")
    p_fuzz.add_argument("--signatures", default=None, help="Path to signatures file")
    p_fuzz.add_argument("-o", "--output", default=None, help="Output directory (target/generated or target/campaign)")
    p_fuzz.add_argument("--corpus", default="target/panic-corpus", help="Directory for preserved new panic inputs")
    p_fuzz.add_argument("-n", "--count", type=int, default=None, help="Testcases per generator (100 generate-only, 30 campaign)")
    p_fuzz.add_argument("--tool", choices=["domato", "freedom", "minerva"], help="Specific generator (with --generate-only)")
    p_fuzz.add_argument("--generate-only", action="store_true", help="Only generate testcases without running browser")
    p_fuzz.add_argument("--setup-only", action="store_true", help="Only clone/setup generators and exit")
    p_fuzz.add_argument("--status", action="store_true", help="Show generator installation status and exit")
    p_fuzz.add_argument("--no-clone", action="store_true", help="Do not auto-clone missing generators")
    p_fuzz.add_argument("--iterations", type=int, default=0, help="Campaign rounds to run (0 = continuous)")
    p_fuzz.add_argument("-j", "--jobs", type=int, default=4, help="Parallel worker threads")
    p_fuzz.add_argument("--timeout", type=float, default=5.0, help="Per-test timeout in seconds")
    p_fuzz.add_argument("--pause", type=float, default=1.0, help="Seconds to pause between rounds")
    p_fuzz.add_argument("--servo-arg", action="append", help="Extra browser argument (repeatable)")
    p_fuzz.add_argument("--profile", default=None, help="Fuzzing profile(s): name, comma-list, 'all', or 'random:N'")
    p_fuzz.add_argument("--list-profiles", action="store_true", help="List available profiles for --engine and exit")
    p_fuzz.add_argument("--pref", action="append", default=None, help="Extra --pref key=val (repeatable)")
    p_fuzz.add_argument("--pref-combos", type=int, default=0, help="Append N randomized --pref combination profiles")
    p_fuzz.add_argument("--seed", type=int, default=None, help="Random seed for --pref combination sampling")
    p_fuzz.add_argument("--target-timeout-rate", type=float, default=None, help="Target max timeout rate (e.g. 0.15)")
    p_fuzz.add_argument("--generator-timeout", action="append", default=None, help="Per-generator timeout override, e.g. freedom=1.5")
    p_fuzz.add_argument("--timeout-adapt-mode", choices=["cap", "expand"], default="cap")
    p_fuzz.add_argument("--generators-dir", default=None)
    p_fuzz.add_argument("--domato-path", default=None)
    p_fuzz.add_argument("--freedom-path", default=None)
    p_fuzz.add_argument("--minerva-path", default=None)
    p_fuzz.set_defaults(func=cmd_fuzz)

    # 3. triage
    p_triage = subparsers.add_parser("triage", help="Import, deduplicate, minimize, bisect, propose, and file crashes")
    p_triage.add_argument("source", nargs="?", default=None, help="Crash directory, HTML file, or archive (.tar.gz/.zip)")
    p_triage.add_argument("--engine", choices=SUPPORTED_ENGINES, default="servo", help="Browser engine (servo or ladybird)")
    p_triage.add_argument("--from-triage", default=None, help="Deduplicate from an existing `run` output directory")
    p_triage.add_argument("--from-proposals", default=None, help="File issues directly from an existing proposals directory")
    p_triage.add_argument("--sync", action="store_true", help="Refresh signatures from servo/servo before triaging")
    p_triage.add_argument("--binary", default=None, help="Path to browser binary")
    p_triage.add_argument("--signatures", default=None, help="Active signatures JSON")
    p_triage.add_argument("--history", default=None, help="Fixed history JSON")
    p_triage.add_argument("--corpus", default="target/panic-corpus", help="Output directory for minimized reproducers")
    p_triage.add_argument("--output", default="target/triage", help="Triage reports output directory")
    p_triage.add_argument("--drafts", default=None, help="Draft signatures JSON (default: <output>/draft-signatures.json)")
    p_triage.add_argument("--proposals", default="target/proposals", help="Proposals output directory")
    p_triage.add_argument("-j", "--jobs", type=int, default=4, help="Parallel worker threads")
    p_triage.add_argument("--timeout", type=float, default=6.0, help="Per-test timeout in seconds")
    p_triage.add_argument("--attempts", type=int, default=3, help="Max attempts per suspect testcase")
    p_triage.add_argument("--max-tests", type=int, default=None, help="Maximum number of testcases to process")
    p_triage.add_argument("--no-reduce", action="store_true", help="Disable reproducer minimization")
    p_triage.add_argument("--reduce-timeout", type=float, default=None, help="Per-run timeout during minimization")
    p_triage.add_argument("--reduce-max-seconds", type=float, default=120.0, help="Time budget in seconds per reduced panic")
    p_triage.add_argument("--include-regressions", action="store_true", help="Include fixed-history regressions in drafts")
    p_triage.add_argument("--lookup-github", action="store_true", help="Search upstream issues during deduplication")
    p_triage.add_argument("--propose", action="store_true", help="Build evidence packs & issue drafts")
    p_triage.add_argument("--bisect", action="store_true", help="Bisect nightlies for each proposal (implies --propose)")
    p_triage.add_argument("--max-panics", type=int, default=5, help="Maximum panics to propose per run")
    p_triage.add_argument("--cache-dir", default="target/bisect", help="Directory for downloaded bisect nightlies")
    p_triage.add_argument("--servo-args", default=None, help="Arguments passed to browser binary")
    p_triage.add_argument("--profile", default=None, help="Fuzzing profile name")
    p_triage.add_argument("--pref", action="append", default=None, help="Extra --pref key=val (repeatable)")
    p_triage.add_argument("--file-issues", action="store_true", help="File GitHub issues and update signature JSONs")
    p_triage.add_argument(
        "--source-label",
        default=None,
        help="Origin label added to filed issues (e.g. source:daily, source:continuous, source:external)",
    )
    p_triage.add_argument("--repo", default="servo/servo", help="Target GitHub repo for dedup lookup / issue filing")
    p_triage.add_argument("--token", default=None, help="GitHub token")
    p_triage.add_argument("--dry-run", action="store_true", help="Preview issue filing without creating issues")
    p_triage.add_argument("--summary", default=None, help="Append Markdown filing summary to this file")
    p_triage.set_defaults(func=cmd_triage)

    # 4. sync
    p_sync = subparsers.add_parser("sync", help="Sync and validate signature files from upstream B-fuzzing issues")
    p_sync.add_argument("--signatures", default="signatures/rust-panic.json", help="Active signatures JSON")
    p_sync.add_argument("--history", default="signatures/fixed-history.json", help="Fixed history JSON")
    p_sync.add_argument("--repo", default="servo/servo", help="Upstream GitHub repo")
    p_sync.add_argument("--token", default=None, help="GitHub token")
    p_sync.add_argument("--dry-run", action="store_true", help="Print summary without writing files")
    p_sync.add_argument("--validate-only", action="store_true", help="Validate signature JSONs without querying GitHub")
    p_sync.add_argument("--summary", default=None, help="Append Markdown summary to this file")
    p_sync.set_defaults(func=cmd_sync)

    # 5. nightly
    p_nightly = subparsers.add_parser("nightly", help="Detect OS/arch and download the latest Servo or Ladybird nightly")
    p_nightly.add_argument("--engine", choices=SUPPORTED_ENGINES, default="servo", help="Browser engine (servo or ladybird)")
    p_nightly.add_argument("-o", "--output", default=None, help="Destination directory (default: servo or ladybird)")
    p_nightly.add_argument("--tag", default="latest", help="Nightly release tag/version (default: latest)")
    p_nightly.add_argument("--repo", default=DEFAULT_NIGHTLY_REPO, help="GitHub releases repo (Servo)")
    p_nightly.add_argument("--releases-url", default=LADYBIRD_RELEASES_URL, help="Ladybird releases.json URL")
    p_nightly.add_argument("--source", choices=["auto", "github", "releases"], default="auto", help="Ladybird nightly source (auto prefers GitHub nightly-lagom.yml)")
    p_nightly.add_argument("--os", dest="os_override", default=None, help="Override OS (linux, macos, windows)")
    p_nightly.add_argument("--arch", dest="arch_override", default=None, help="Override arch (x86_64, aarch64)")
    p_nightly.add_argument("--token", default=None, help="GitHub token")
    p_nightly.add_argument("--no-verify", action="store_true", help="Skip .sha256 checksum verification")
    p_nightly.add_argument("--download-only", action="store_true", help="Save archive without extracting")
    p_nightly.add_argument("--keep-archive", action="store_true", help="Keep downloaded archive after extraction")
    p_nightly.add_argument("--print-target", action="store_true", help="Print detected target and URL without downloading")
    p_nightly.set_defaults(func=cmd_nightly)

    # 6. bundle
    p_bundle = subparsers.add_parser("bundle", help="Pack a versioned balanced testcase bundle (.tar.gz)")
    p_bundle.add_argument("--source", default="target/generated", help="Source directory containing HTML testcases")
    p_bundle.add_argument("--output", default="target/fuzz-bundle-latest.tar.gz", help="Output tarball path")
    p_bundle.add_argument("--max-tests", type=int, default=1200, help="Maximum tests to bundle (default: 1200)")
    p_bundle.add_argument("--per-generator", type=int, default=None, help="Quota per generator subdirectory")
    p_bundle.add_argument("--version", default=None, help="Bundle version tag recorded in manifest.json")
    p_bundle.add_argument("--servo-version", default=None, help="Servo binary version recorded in manifest.json")
    p_bundle.add_argument("--binary", default=None, help="Binary to classify passing/timing-out cases")
    p_bundle.add_argument("--timeout", type=float, default=2.0, help="Timeout threshold in seconds")
    p_bundle.add_argument("--timeouts", choices=("exclude", "include"), default="exclude")
    p_bundle.add_argument("--max-timeout-tests", type=int, default=DEFAULT_MAX_TIMEOUT_TESTS)
    p_bundle.add_argument("--from-triage", default=None, help="Triage directory to reuse existing results")
    p_bundle.add_argument("-j", "--jobs", type=int, default=4, help="Concurrency for filtering timeouts")
    p_bundle.set_defaults(func=cmd_bundle)

    parsed = parser.parse_args(argv)
    if not hasattr(parsed, "func") or not parsed.func:
        parser.print_help()
        return 1

    return parsed.func(parsed)


if __name__ == "__main__":
    sys.exit(main())
