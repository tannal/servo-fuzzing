from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Callable, Optional, TypedDict

from .parser import (
    CrashInfo,
    generate_descriptive_name,
    is_actionable_crash,
    is_generic_crash_message,
    normalize_panic_message,
    normalize_source_path,
)


class CrashSignature(TypedDict, total=False):
    id: str
    message: str
    source_file: str
    stack_frames: list[str]
    issue: str
    line: int


def load_signatures(path: Path) -> list[CrashSignature]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("schema_version"), int)
        or data["schema_version"] != 1
        or not isinstance(data.get("signatures"), list)
    ):
        raise ValueError("Unsupported signature database")

    seen = set()
    for entry in data["signatures"]:
        if not isinstance(entry, dict):
            raise ValueError("Each signature must be an object")
        for field in ("id", "message", "source_file", "issue"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError(f"Signature needs nonempty {field}")
        frames = entry.get("stack_frames")
        if not isinstance(frames, list) or not all(isinstance(f, str) and f.strip() for f in frames):
            raise ValueError("Signature needs a stack_frames list of nonempty strings")
        if entry["id"] in seen:
            raise ValueError("Duplicate signature id")
        seen.add(entry["id"])

    return data["signatures"]


def save_signatures(path: Path, signatures: list[CrashSignature]) -> None:
    data = {
        "schema_version": 1,
        "signatures": signatures,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def match(crash: CrashInfo, signatures: list[CrashSignature]) -> Optional[str]:
    """Return the id of the first signature whose message, source file and frames fit `crash`.

    `stack_frames` must appear in order in the backtrace; an empty list places no
    constraint on it.
    """
    crash_norm = normalize_source_path(crash.source_file)
    crash_msg_norm = normalize_panic_message(crash.message)
    for entry in signatures:
        if entry["message"] != crash.message and normalize_panic_message(entry["message"]) != crash_msg_norm:
            continue
        if entry["source_file"] != crash.source_file and normalize_source_path(entry["source_file"]) != crash_norm:
            continue

        wanted_frames = [f for f in entry["stack_frames"] if f != "<fill_in_distinctive_frame>"]
        if (
            not wanted_frames
            and is_generic_crash_message(crash.message)
            and entry.get("line") is not None
            and crash.line is not None
            and int(entry["line"]) != int(crash.line)
        ):
            continue
        frames = iter(crash.stack_frames)
        if all(any(actual == wanted or wanted in actual for actual in frames) for wanted in wanted_frames):
            return entry["id"]

    return None


def find_signature_by_id(signatures: list[CrashSignature], signature_id: str) -> Optional[CrashSignature]:
    return next((s for s in signatures if s["id"] == signature_id), None)


def find_signature_by_issue(signatures: list[CrashSignature], issue: str) -> Optional[CrashSignature]:
    issue_target = f"/{issue.lstrip('#')}"
    return next((s for s in signatures if s["issue"] == issue or s["issue"].rstrip("/").endswith(issue_target)), None)


def default_fixed_history_path(signatures_path: Path) -> Path:
    p = Path(signatures_path)
    if "ladybird" in p.name.lower():
        return p.with_name("ladybird-fixed-history.json")
    return p.with_name("fixed-history.json")


def find_matching_signature_entry(
    message: str,
    source_file: str,
    signatures: list[CrashSignature],
    *,
    line: Optional[int] = None,
    stack_frames: Optional[list[str]] = None,
) -> Optional[CrashSignature]:
    msg_norm = normalize_panic_message(message)
    src_norm = normalize_source_path(source_file)
    generic = is_generic_crash_message(message)
    real_query_frames = [f for f in (stack_frames or []) if f and f != "<fill_in_distinctive_frame>"]
    for s in signatures:
        if not (
            (s["message"] == message or normalize_panic_message(s["message"]) == msg_norm)
            and normalize_source_path(s["source_file"]) == src_norm
        ):
            continue
        sig_frames = [f for f in (s.get("stack_frames") or []) if f and f != "<fill_in_distinctive_frame>"]
        if generic:
            if sig_frames and real_query_frames:
                frames_iter = iter(real_query_frames)
                if not all(any(actual == wanted or wanted in actual for actual in frames_iter) for wanted in sig_frames):
                    continue
            elif not sig_frames and line is not None and s.get("line") is not None:
                if int(s["line"]) != int(line):
                    continue
        return s
    return None


def _unique_signature_id(
    draft: dict,
    msg: str,
    src: str,
    existing_sigs: list[CrashSignature],
    taken: Callable[[str], bool] = lambda _id: False,
) -> str:
    draft_id = str(draft.get("id", "")).strip()
    if not draft_id or draft_id.startswith(("panic-", "sign-", "sig-")):
        base_id = generate_descriptive_name(CrashInfo(message=msg, source_file=src))
    else:
        base_id = draft_id
    sig_id = base_id
    counter = 1
    while any(s["id"] == sig_id for s in existing_sigs) or taken(sig_id):
        sig_id = f"{base_id}-{counter}"
        counter += 1
    return sig_id


def _probe_reproducibility(
    binary: str | Path,
    testcase: Path,
    entry: CrashSignature,
    timeout: float,
    args: list[str],
    probes: int = 3,
) -> int:
    from .executor import run_single_test

    engine = "ladybird" if "ladybird" in Path(binary).name.lower() else "servo"
    hits = 0
    for _ in range(probes):
        res = run_single_test(binary=binary, testcase=testcase, servo_args=args, timeout=timeout, engine=engine)
        if res.crash_info is not None and match(res.crash_info, [entry]) == entry["id"]:
            hits += 1
    return hits


def _save_corpus_repro(
    crash_dir: Path,
    corpus_path: Path,
    entry: CrashSignature,
    reduce_binary: Optional[str | Path],
    reduce_timeout: float,
    args: list[str],
    reduce_max_seconds: Optional[float] = None,
) -> dict[str, object]:
    repro_files = [
        f for f in crash_dir.iterdir()
        if f.is_file() and (f.suffix.lower() in (".html", ".htm") or f.name.endswith(".html"))
    ]
    if not repro_files:
        return {"flaky": False, "hits": 0, "probes": 0}
    repro_file = repro_files[0]
    target_html = corpus_path / f"{entry['id']}.html"
    orig_log = crash_dir / "output.log"
    if orig_log.is_file():
        shutil.copy2(orig_log, corpus_path / f"{entry['id']}.log")

    if reduce_binary and Path(reduce_binary).exists():
        hits = 0
        probes = 0
        is_flaky = False
        try:
            hits = _probe_reproducibility(reduce_binary, repro_file, entry, reduce_timeout, args, probes=3)
            probes = 3
            if hits == 0:
                # Extra burst for timing-sensitive flaky crashes before marking unverified-flaky
                extra_hits = _probe_reproducibility(reduce_binary, repro_file, entry, reduce_timeout, args, probes=5)
                hits += extra_hits
                probes += 5
                print(
                    f"Skipping delta reduction for flaky panic {entry['id']} ({hits}/{probes} repros); "
                    f"preserving original reproducer: {target_html.name}"
                )
                shutil.copy2(repro_file, target_html)
                return {"flaky": True, "hits": hits, "probes": probes}
            if hits == 1:
                print(
                    f"Skipping delta reduction for intermittent panic {entry['id']} (1/3 repros); "
                    f"preserving original reproducer: {target_html.name}"
                )
                shutil.copy2(repro_file, target_html)
                return {"flaky": True, "hits": hits, "probes": probes}

            is_flaky = hits < probes
            budget = min(reduce_max_seconds or 45.0, 45.0) if is_flaky else reduce_max_seconds
            engine = "ladybird" if "ladybird" in Path(reduce_binary).name.lower() else "servo"
            print(f"Minimizing reproducer for {entry['id']} ({hits}/{probes} repros) -> {target_html.name}...")
            from .reducer import minimize_pref_args, reduce_delta_lines
            reduce_delta_lines(
                binary=reduce_binary,
                testcase=repro_file,
                target_signature=entry,
                output_path=target_html,
                timeout=reduce_timeout,
                servo_args=args,
                attempts=1 if hits >= 3 else 2,
                max_seconds=budget,
                engine=engine,
            )
            meta: dict[str, object] = {"flaky": is_flaky, "hits": hits, "probes": probes}
            exp_prefs = [a for a in args if a.startswith("--pref=") and not a.startswith("--pref=network_connection_timeout=")]
            if exp_prefs and target_html.is_file():
                minimal_args = minimize_pref_args(
                    binary=reduce_binary,
                    testcase=target_html,
                    target_signature=entry,
                    args=args,
                    timeout=reduce_timeout,
                    engine=engine,
                )
                if len(minimal_args) < len(args):
                    print(f"Minimized CLI args for {entry['id']}: {len(args)} -> {len(minimal_args)} flags")
                    meta["minimized_args"] = minimal_args
            return meta
        except Exception as e:
            print(f"Reduction failed ({e}), saving original reproducer: {target_html.name}")
            shutil.copy2(repro_file, target_html)
            return {"flaky": is_flaky if probes else True, "hits": hits, "probes": probes}
    else:
        shutil.copy2(repro_file, target_html)
        return {"flaky": False, "hits": 0, "probes": 0}


def _load_crash_args(crash_dir: Path, fallback: list[str]) -> list[str]:
    args_file = crash_dir / "servo_args.json"
    if args_file.is_file():
        try:
            data = json.loads(args_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("args"), list) and data["args"]:
                return [str(a) for a in data["args"]]
        except (OSError, ValueError):
            pass
    return list(fallback)


def _save_corpus_args(
    corpus_path: Path,
    sig_id: str,
    crash_dir: Path,
    args: list[str],
    probe_meta: Optional[dict[str, object]] = None,
) -> None:
    args_file = crash_dir / "servo_args.json"
    payload: dict = {"args": list(args)}
    if args_file.is_file():
        try:
            data = json.loads(args_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                payload = data
        except (OSError, ValueError):
            pass
    if probe_meta:
        payload.update(probe_meta)
        if isinstance(probe_meta.get("minimized_args"), list):
            payload["args"] = probe_meta["minimized_args"]
    (corpus_path / f"{sig_id}.args.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _load_corpus_drafts(corpus_path: Path) -> list[CrashSignature]:
    """Drafts stored beside the reproducers of earlier runs as `<id>.json`."""
    entries: list[CrashSignature] = []
    for sidecar in sorted(corpus_path.glob("*.json")):
        try:
            entry = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("id") == sidecar.stem and entry.get("message") and entry.get("source_file"):
            entries.append(entry)
    return entries


def default_drafts_path(triage_dir: Path) -> Path:
    return Path(triage_dir) / "draft-signatures.json"


def sync_draft_signatures(
    triage_dir: Path,
    signatures_path: Path,
    corpus_out_dir: Optional[Path] = None,
    drafts_path: Optional[Path] = None,
    reduce_binary: Optional[str | Path] = None,
    reduce_timeout: float = 2.0,
    servo_args: Optional[list[str]] = None,
    fixed_history_path: Optional[Path] = None,
    lookup_github: bool = False,
    repo: str = "servo/servo",
    token: Optional[str] = None,
    reduce_max_seconds: Optional[float] = None,
    include_regressions: bool = False,
) -> list[CrashSignature]:
    """Deduplicate the new crashes of a triage run into `drafts_path`.

    The known signatures and the fixed history are only read: they are regenerated
    from upstream issues by `sync-issues`, so a crash becomes known once its issue
    is filed with the B-fuzzing label.

    `drafts_path` describes this run only and is removed when the run has no new
    panic. `corpus_out_dir` may be shared between runs: each reproducer `<id>.html`
    has its draft beside it as `<id>.json`, so a panic seen before keeps its id and
    a different panic never takes over an existing file.
    """
    signatures_path = Path(signatures_path)
    drafts_path = Path(drafts_path) if drafts_path else default_drafts_path(triage_dir)
    history_path = Path(fixed_history_path) if fixed_history_path else default_fixed_history_path(signatures_path)
    existing_sigs = load_signatures(signatures_path) if signatures_path.exists() else []
    fixed_sigs = load_signatures(history_path) if history_path.exists() else []
    new_crashes_dir = Path(triage_dir) / "new_crashes"

    drafts_path.unlink(missing_ok=True)
    if not new_crashes_dir.is_dir():
        return []

    corpus_path = Path(corpus_out_dir).resolve() if corpus_out_dir else None
    corpus_drafts: list[CrashSignature] = []
    if corpus_path:
        corpus_path.mkdir(parents=True, exist_ok=True)
        corpus_drafts = _load_corpus_drafts(corpus_path)

    def id_taken_in_corpus(sig_id: str) -> bool:
        return corpus_path is not None and any((corpus_path / f"{sig_id}{ext}").exists() for ext in (".html", ".json"))

    added: list[CrashSignature] = []
    seen_regressions: set[tuple[str, str]] = set()
    args = servo_args if servo_args is not None else ["-xfz", "--enable-experimental-web-platform-features"]

    for crash_dir in sorted(new_crashes_dir.iterdir()):
        if not crash_dir.is_dir():
            continue
        draft_file = crash_dir / "signature_draft.json"
        if not draft_file.is_file():
            continue
        case_args = _load_crash_args(crash_dir, args)

        try:
            draft = json.loads(draft_file.read_text(encoding="utf-8"))
        except Exception:
            continue

        msg = draft.get("message", "").strip()
        src = normalize_source_path(draft.get("source_file", "").strip())
        draft_line = draft.get("line") if isinstance(draft.get("line"), int) else None
        draft_frames = draft.get("stack_frames") or []
        if not is_actionable_crash(msg, src, draft_frames):
            print(f"[SKIP] Opaque crash without source_file or stack_frames: {msg or crash_dir.name}")
            continue

        if find_matching_signature_entry(msg, src, existing_sigs, line=draft_line, stack_frames=draft_frames):
            continue

        fixed_match = find_matching_signature_entry(msg, src, fixed_sigs, line=draft_line, stack_frames=draft_frames)
        if fixed_match:
            reg_key = (normalize_panic_message(msg), src)
            if reg_key not in seen_regressions:
                seen_regressions.add(reg_key)
                print(f"[REGRESSION] {fixed_match['id']} matches previously closed issue: {fixed_match['issue']}")
                reg_entry: CrashSignature = {
                    "id": fixed_match["id"],
                    "message": msg,
                    "source_file": src,
                    "stack_frames": draft.get("stack_frames") or fixed_match.get("stack_frames") or [],
                    "issue": fixed_match["issue"],
                }
                if corpus_path:
                    probe_meta = _save_corpus_repro(
                        crash_dir,
                        corpus_path,
                        reg_entry,
                        reduce_binary,
                        reduce_timeout,
                        case_args,
                        reduce_max_seconds=reduce_max_seconds,
                    )
                    _save_corpus_args(corpus_path, reg_entry["id"], crash_dir, case_args, probe_meta=probe_meta)
                if include_regressions:
                    if corpus_path:
                        (corpus_path / f"{reg_entry['id']}.json").write_text(
                            json.dumps(reg_entry, indent=2) + "\n", encoding="utf-8"
                        )
                    added.append(reg_entry)
            continue

        issue_url = draft.get("issue") or "https://github.com/servo/servo/issues/TODO"
        if lookup_github and issue_url.endswith("/TODO"):
            from .github_sync import find_upstream_issue
            upstream = find_upstream_issue(msg, src, repo=repo, token=token)
            if upstream:
                issue_url = upstream["url"]
                if upstream["state"] == "closed":
                    print(f"[REGRESSION] Panic matches closed upstream issue: {issue_url}")
                else:
                    print(f"[DEDUP] Linked panic to existing open upstream issue: {issue_url}")

        earlier = find_matching_signature_entry(msg, src, corpus_drafts, line=draft_line, stack_frames=draft_frames)
        if earlier:
            sig_id = earlier["id"]
        else:
            sig_id = _unique_signature_id(draft, msg, src, existing_sigs + fixed_sigs, id_taken_in_corpus)
        new_entry: CrashSignature = {
            "id": sig_id,
            "message": msg,
            "source_file": src,
            "stack_frames": draft_frames,
            "issue": issue_url,
        }
        if draft_line is not None:
            new_entry["line"] = draft_line
        existing_sigs.append(new_entry)
        added.append(new_entry)
        print(f"New panic signature draft: {sig_id} ({src}) -> {issue_url}")

        if corpus_path:
            probe_meta = _save_corpus_repro(
                crash_dir,
                corpus_path,
                new_entry,
                reduce_binary,
                reduce_timeout,
                case_args,
                reduce_max_seconds=reduce_max_seconds,
            )
            _save_corpus_args(corpus_path, sig_id, crash_dir, case_args, probe_meta=probe_meta)
            (corpus_path / f"{sig_id}.json").write_text(json.dumps(new_entry, indent=2) + "\n", encoding="utf-8")

    if added:
        save_signatures(drafts_path, added)
        print(f"Wrote {len(added)} draft signature(s) to {drafts_path}")

    return added
