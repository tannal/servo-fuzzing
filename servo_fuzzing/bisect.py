"""Bisect a crash across Servo nightly builds to find the upstream commit range."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .bundle import download_bundle
from .executor import DEFAULT_SERVO_ARGS, TestStatus, run_single_test
from .github_sync import _github_headers
from .nightly import (
    DEFAULT_NIGHTLY_REPO,
    LADYBIRD_RELEASES_URL,
    default_nightly_asset,
    detect_platform,
    extract_ladybird_archive,
    extract_nightly_archive,
    fetch_ladybird_releases,
    find_ladybird_binary,
    find_servoshell_binary,
    select_ladybird_download,
)
from .parser import normalize_panic_message, normalize_source_path

DEFAULT_ASSET = default_nightly_asset()
UPSTREAM_REPO = "servo/servo"
LADYBIRD_UPSTREAM_REPO = "LadybirdBrowser/ladybird"
SERVO_CI_WORKFLOW = "main.yml"
_SHA_RE = re.compile(r"servo/servo@([0-9a-f]{7,40})")
_NIGHTLY_TAG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class Nightly:
    tag: str
    sha: Optional[str]
    asset_url: str
    engine: str = "servo"
    sha256: Optional[str] = None
    is_ci_artifact: bool = False
    run_id: Optional[int] = None
    artifact_name: Optional[str] = None


@dataclass
class BisectResult:
    last_good: Nightly
    first_bad: Nightly
    tested: dict[str, bool | str]
    stage: str = "nightly"
    pre_existing: bool = False

    @property
    def compare_url(self) -> Optional[str]:
        if self.pre_existing:
            return None
        if self.last_good.engine == "ladybird":
            return f"https://github.com/{LADYBIRD_UPSTREAM_REPO}/compare/{self.last_good.tag}...{self.first_bad.tag}"
        if self.last_good.sha and self.first_bad.sha:
            return f"https://github.com/{UPSTREAM_REPO}/compare/{self.last_good.sha}...{self.first_bad.sha}"
        return None


def _get_json(url: str, token: Optional[str]) -> object:
    tok = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not tok and shutil.which("gh") and url.startswith("https://api.github.com/"):
        path = url[len("https://api.github.com/"):]
        res = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=30, check=False)
        if res.returncode == 0 and res.stdout.strip():
            return json.loads(res.stdout)
    request = urllib.request.Request(url, headers=_github_headers(tok, user_agent="servo-fuzzing-bisect"))
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_release(release: dict, asset_name: str) -> Optional[Nightly]:
    if not _NIGHTLY_TAG_RE.match(release.get("tag_name", "")):
        return None
    asset = next((a for a in release.get("assets", []) if a.get("name") == asset_name), None)
    if asset is None:
        return None
    match = _SHA_RE.search(release.get("body") or "")
    return Nightly(
        tag=release["tag_name"],
        sha=match.group(1) if match else None,
        asset_url=asset["browser_download_url"],
    )


def fetch_nightlies(
    repo: str = DEFAULT_NIGHTLY_REPO,
    asset_name: str = DEFAULT_ASSET,
    token: Optional[str] = None,
    oldest: Optional[str] = None,
    max_pages: int = 20,
) -> list[Nightly]:
    """Return nightlies that ship `asset_name`, oldest first, stopping once older than `oldest`."""
    nightlies: list[Nightly] = []
    for page in range(1, max_pages + 1):
        try:
            releases = _get_json(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}", token)
        except urllib.error.HTTPError as error:
            # Without a token GitHub lists only the newest 1000 releases and answers 422 beyond them.
            if error.code != 422 or page == 1:
                raise
            print("GitHub lists only the newest 1000 releases without a token; older nightlies are skipped.")
            break
        if not releases:
            break
        for release in releases:
            if release.get("draft"):
                continue
            nightly = parse_release(release, asset_name)
            if nightly:
                nightlies.append(nightly)
        if oldest and any(r["tag_name"] < oldest for r in releases):
            break
    nightlies.sort(key=lambda n: n.tag)
    return nightlies


def fetch_ladybird_nightlies(
    releases_url: str = LADYBIRD_RELEASES_URL,
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
) -> list[Nightly]:
    """Return Ladybird builds from `releases.json`, oldest first."""
    releases = fetch_ladybird_releases(releases_url=releases_url)
    nightlies: list[Nightly] = []
    for rel in releases:
        version = rel.get("version")
        if not version:
            continue
        try:
            dl = select_ladybird_download(rel, os_override=os_override, arch_override=arch_override)
        except ValueError:
            continue
        nightlies.append(
            Nightly(
                tag=str(version),
                sha=str(version),
                asset_url=dl["url"],
                engine="ladybird",
                sha256=dl.get("sha256"),
            )
        )
    # releases.json is newest-first; reverse so oldest is first
    nightlies.reverse()
    return nightlies


def _find_servoshell(root: Path) -> Path:
    return find_servoshell_binary(root)


def _archive_suffix(asset_url: str) -> str:
    lower = asset_url.rsplit("/", 1)[-1].lower()
    for ext in (".tar.gz", ".tgz", ".zip", ".dmg", ".appimage"):
        if lower.endswith(ext):
            return ext
    return Path(lower).suffix or ".tar.gz"


def _servo_ci_artifact_name() -> str:
    try:
        plat = detect_platform()
        if plat.os_name == "macos":
            return "production-binary-macos-arm64"
        if plat.os_name == "windows":
            return "production-binary-windows"
    except ValueError:
        pass
    return "production-binary-linux"


def fetch_servo_ci_builds(
    good_sha: str,
    bad_sha: str,
    token: Optional[str] = None,
    artifact_name: Optional[str] = None,
    good_date: Optional[str] = None,
    bad_date: Optional[str] = None,
) -> list[Nightly]:
    """Fetch per-commit `servo/servo` `main.yml` CI binary artifacts between `good_sha` and `bad_sha` (oldest first)."""
    tok = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not tok and not shutil.which("gh"):
        return []

    target_art = artifact_name or _servo_ci_artifact_name()

    def _api(path: str) -> object:
        return _get_json(f"https://api.github.com/{path.lstrip('/')}", tok)

    compare = _api(f"repos/{UPSTREAM_REPO}/compare/{good_sha}...{bad_sha}?per_page=100")
    commits = compare.get("commits", []) if isinstance(compare, dict) else []
    if len(commits) <= 1:
        return []
    commit_order = {c["sha"]: idx for idx, c in enumerate(commits)}
    commit_order[good_sha] = -1

    # Narrow GitHub Actions workflow runs query by date window when nightly tags (YYYY-MM-DD) are known
    date_filter = ""
    if good_date and bad_date and _NIGHTLY_TAG_RE.match(good_date) and _NIGHTLY_TAG_RE.match(bad_date):
        from datetime import date, timedelta
        try:
            d0 = date.fromisoformat(good_date) - timedelta(days=1)
            d1 = date.fromisoformat(bad_date) + timedelta(days=1)
            date_filter = f"&created={d0.isoformat()}..{d1.isoformat()}"
        except ValueError:
            date_filter = ""

    runs_by_sha: dict[str, dict] = {}
    for page in range(1, 6):
        data = _api(
            f"repos/{UPSTREAM_REPO}/actions/workflows/{SERVO_CI_WORKFLOW}/runs"
            f"?branch=main&status=success&per_page=100&page={page}{date_filter}"
        )
        runs = data.get("workflow_runs", []) if isinstance(data, dict) else []
        if not runs:
            break
        for r in runs:
            sha = r.get("head_sha")
            if sha in commit_order and sha not in runs_by_sha:
                runs_by_sha[sha] = r
        if len(runs_by_sha) >= len(commit_order):
            break

    ci_builds: list[tuple[int, Nightly]] = []
    for sha, run in runs_by_sha.items():
        run_id = run["id"]
        try:
            arts_data = _api(f"repos/{UPSTREAM_REPO}/actions/runs/{run_id}/artifacts?per_page=100")
        except Exception:
            continue
        arts = arts_data.get("artifacts", []) if isinstance(arts_data, dict) else []
        art = next((a for a in arts if a.get("name") == target_art and not a.get("expired")), None)
        if not art:
            continue
        ci_builds.append(
            (
                commit_order[sha],
                Nightly(
                    tag=f"ci-{sha[:10]}",
                    sha=sha,
                    asset_url=f"https://api.github.com/repos/{UPSTREAM_REPO}/actions/artifacts/{art['id']}/zip",
                    engine="servo",
                    is_ci_artifact=True,
                    run_id=run_id,
                    artifact_name=target_art,
                ),
            )
        )

    ci_builds.sort(key=lambda item: item[0])
    return [n for _, n in ci_builds]


def build_dir_for(nightly: Nightly, cache_dir: Path) -> Path:
    if nightly.is_ci_artifact:
        return cache_dir / "servo_ci" / (nightly.artifact_name or "binary") / nightly.tag
    if nightly.engine == "ladybird":
        asset = nightly.asset_url.rsplit("/", 1)[-1]
        return cache_dir / "ladybird" / asset / nightly.tag
    owner_repo = "/".join(nightly.asset_url.split("/")[3:5])
    asset = nightly.asset_url.rsplit("/", 1)[-1]
    return cache_dir / owner_repo.replace("/", "_") / asset / nightly.tag


def _extract_servo_ci_zip(archive: Path, build_dir: Path) -> Path:
    build_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".servo-ci-", dir=build_dir.parent) as tmp:
        tmp_path = Path(tmp)
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(tmp_path)
        inner_archives = [
            p for p in tmp_path.rglob("*")
            if p.is_file() and p.name.lower().endswith((".tar.gz", ".tgz", ".zip", ".dmg"))
        ]
        if inner_archives:
            return extract_nightly_archive(inner_archives[0], build_dir)
        if build_dir.exists():
            shutil.rmtree(build_dir)
        shutil.move(str(tmp_path), str(build_dir))
    binary = find_servoshell_binary(build_dir)
    if os.name != "nt":
        binary.chmod(binary.stat().st_mode | 0o111)
    return binary


def install_nightly(nightly: Nightly, cache_dir: Path, token: Optional[str] = None) -> Path:
    build_dir = build_dir_for(nightly, cache_dir)
    finder = find_ladybird_binary if nightly.engine == "ladybird" else _find_servoshell
    try:
        return finder(build_dir)
    except FileNotFoundError:
        pass
    if nightly.is_ci_artifact:
        tok = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if shutil.which("gh") and not tok and nightly.run_id and nightly.artifact_name:
            build_dir.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".servo-ci-gh-", dir=build_dir.parent) as tmp_dl:
                subprocess.run(
                    [
                        "gh", "run", "download", str(nightly.run_id),
                        "--repo", UPSTREAM_REPO,
                        "--name", nightly.artifact_name,
                        "--dir", tmp_dl,
                    ],
                    check=True,
                )
                inner_archives = [
                    p for p in Path(tmp_dl).rglob("*")
                    if p.is_file() and p.name.lower().endswith((".tar.gz", ".tgz", ".zip", ".dmg"))
                ]
                if inner_archives:
                    return extract_nightly_archive(inner_archives[0], build_dir)
                if build_dir.exists():
                    shutil.rmtree(build_dir)
                shutil.move(tmp_dl, str(build_dir))
            binary = find_servoshell_binary(build_dir)
            if os.name != "nt":
                binary.chmod(binary.stat().st_mode | 0o111)
            return binary
        archive = download_bundle(
            nightly.asset_url,
            build_dir.with_name(f"{nightly.tag}.zip"),
            token=tok,
            timeout=180,
        )
        try:
            return _extract_servo_ci_zip(archive, build_dir)
        finally:
            if archive.exists():
                archive.unlink()

    suffix = _archive_suffix(nightly.asset_url)
    archive = download_bundle(
        nightly.asset_url,
        build_dir.with_name(f"{nightly.tag}{suffix}"),
        token=token if nightly.engine != "ladybird" else None,
        timeout=180,
    )
    try:
        if nightly.engine == "ladybird":
            return extract_ladybird_archive(archive, build_dir)
        return extract_nightly_archive(archive, build_dir)
    finally:
        if archive.exists():
            archive.unlink()


def reproduces(
    binary: Path,
    testcase: Path,
    pattern: Optional[str] = None,
    attempts: int = 3,
    timeout: float = 10.0,
    servo_args: Optional[list[str]] = None,
    target_message: Optional[str] = None,
    target_source_file: Optional[str] = None,
) -> bool:
    regex = re.compile(pattern) if pattern else None
    norm_msg = normalize_panic_message(target_message) if target_message else None
    norm_src = normalize_source_path(target_source_file) if target_source_file else None
    args = servo_args if servo_args is not None else list(DEFAULT_SERVO_ARGS)
    for _ in range(attempts):
        result = run_single_test(binary=binary, testcase=testcase, servo_args=args, timeout=timeout)
        if result.status == TestStatus.ERROR or result.exit_code == 127:
            detail = result.error_message or (result.combined_output or "").strip()[-500:]
            raise ValueError(f"Failed to launch {binary}: {detail}")
        if norm_msg and norm_src:
            if result.crash_info is not None:
                actual_src = normalize_source_path(result.crash_info.source_file)
                same_file = actual_src == norm_src or Path(actual_src).name == Path(norm_src).name
                if normalize_panic_message(result.crash_info.message) == norm_msg and same_file:
                    return True
            continue
        if regex is None:
            if result.crash_info is not None or result.status == TestStatus.NEW_CRASH:
                return True
        elif regex.search(result.combined_output or (result.stdout + result.stderr)):
            return True
    return False


def bisect_nightlies(
    nightlies: list[Nightly],
    is_bad: Callable[[Nightly], bool | str],
    good: Optional[str] = None,
    bad: Optional[str] = None,
    allow_pre_existing: bool = False,
    initial_tested: Optional[dict[str, bool | str]] = None,
) -> BisectResult:
    """Find the first bad build with exponential backoff, binary search, and broken-build skipping."""
    if not nightlies:
        raise ValueError("No nightlies available")
    tags = [n.tag for n in nightlies]
    tested: dict[str, bool | str] = dict(initial_tested or {})

    def check(index: int) -> str:
        nightly = nightlies[index]
        if nightly.tag not in tested:
            print(f"Testing build {nightly.tag} ({(nightly.sha or 'unknown')[:10]})...")
            try:
                raw = is_bad(nightly)
                verdict = ("bad" if raw else "good") if isinstance(raw, bool) else str(raw).lower()
            except Exception as exc:
                print(f"  -> SKIP ({exc})")
                verdict = "skip"
            if verdict == "skip":
                tested[nightly.tag] = "skip"
            else:
                tested[nightly.tag] = verdict == "bad"
                print(f"  -> {'BAD (reproduces)' if verdict == 'bad' else 'GOOD'}")
        val = tested[nightly.tag]
        return "skip" if val == "skip" else ("bad" if val else "good")

    def index_of(tag: str) -> int:
        if tag not in tags:
            raise ValueError(f"Nightly {tag} not found (available: {tags[0]} .. {tags[-1]})")
        return tags.index(tag)

    bad_idx = index_of(bad) if bad else len(nightlies) - 1
    bad_verdict = check(bad_idx)
    if bad_verdict != "bad" and not bad:
        # Try up to 2 slightly older builds in case the newest build was broken or just fixed
        for offset in (1, 2):
            if bad_idx - offset >= 0 and check(bad_idx - offset) == "bad":
                bad_idx = bad_idx - offset
                bad_verdict = "bad"
                break
    if bad_verdict != "bad":
        probed = [tags[bad_idx - off] for off in ((0,) if bad else (0, 1, 2)) if bad_idx - off >= 0]
        if probed and all(tested.get(t) == "skip" for t in probed):
            raise ValueError(
                f"Failed to launch/download bad nightly {tags[bad_idx]} "
                f"(all probed builds skipped: {', '.join(probed)})"
            )
        raise ValueError(f"Testcase does not reproduce on bad nightly {tags[bad_idx]}")

    if good:
        good_idx = index_of(good)
        if good_idx >= bad_idx:
            raise ValueError("Good nightly must be older than bad nightly")
        if check(good_idx) != "good":
            raise ValueError(f"Testcase also reproduces on good nightly {tags[good_idx]}")
    else:
        step = 1
        good_idx = bad_idx
        while True:
            candidate = max(bad_idx - step, 0)
            v = check(candidate)
            if v == "skip":
                # Probe a neighbor if this build was broken
                if candidate > 0:
                    candidate -= 1
                    v = check(candidate)
            if v == "good":
                good_idx = candidate
                break
            if v == "bad":
                bad_idx = candidate
            if candidate == 0:
                if allow_pre_existing:
                    return BisectResult(
                        last_good=nightlies[0],
                        first_bad=nightlies[0],
                        tested=tested,
                        pre_existing=True,
                    )
                raise ValueError(f"Testcase reproduces on the oldest available nightly {tags[0]}")
            step *= 2

    while bad_idx - good_idx > 1:
        mid = (good_idx + bad_idx) // 2
        v = check(mid)
        if v == "skip":
            # Find nearest untested index inside (good_idx, bad_idx)
            alt = None
            for delta in range(1, bad_idx - good_idx):
                for cand in (mid - delta, mid + delta):
                    if good_idx < cand < bad_idx and nightlies[cand].tag not in tested:
                        alt = cand
                        break
                if alt is not None:
                    break
            if alt is None:
                break
            mid = alt
            v = check(mid)
            if v == "skip":
                continue
        if v == "bad":
            bad_idx = mid
        else:
            good_idx = mid

    return BisectResult(last_good=nightlies[good_idx], first_bad=nightlies[bad_idx], tested=tested)


def fetch_commit_range(result: BisectResult, token: Optional[str] = None, max_pages: int = 30) -> list[str]:
    is_ladybird = result.last_good.engine == "ladybird"
    good_ref = result.last_good.tag if is_ladybird else result.last_good.sha
    bad_ref = result.first_bad.tag if is_ladybird else result.first_bad.sha
    if not (good_ref and bad_ref):
        return []
    repo = LADYBIRD_UPSTREAM_REPO if is_ladybird else UPSTREAM_REPO
    base = f"https://api.github.com/repos/{repo}/compare/{good_ref}...{bad_ref}"
    commits: list[dict] = []
    for page in range(1, max_pages + 1):
        data = _get_json(f"{base}?per_page=100&page={page}", token)
        batch = data.get("commits", [])
        commits.extend(batch)
        if not batch or len(commits) >= data.get("total_commits", 0):
            break
    return [f"{c['sha'][:10]} {c['commit']['message'].splitlines()[0]}" for c in commits]


def format_bisect_report(result: BisectResult, testcase: Path, commits: list[str]) -> str:
    lines = [
        f"## Nightly bisect for `{testcase.name}`",
        "",
        f"- Last good nightly: `{result.last_good.tag}` (servo/servo@{result.last_good.sha or 'unknown'})",
        f"- First bad nightly: `{result.first_bad.tag}` (servo/servo@{result.first_bad.sha or 'unknown'})",
    ]
    if result.compare_url:
        lines.append(f"- Commit range: {result.compare_url}")
    lines += ["", "| Nightly | Result |", "|---|---|"]
    lines += [f"| {tag} | {'bad' if bad else 'good'} |" for tag, bad in sorted(result.tested.items())]
    if commits:
        lines += ["", f"### Commits in range ({len(commits)})", ""]
        lines += [f"- {c}" for c in commits]
    return "\n".join(lines) + "\n"


def run_bisect(
    testcase: Path,
    pattern: Optional[str] = None,
    good: Optional[str] = None,
    bad: Optional[str] = None,
    attempts: int = 3,
    timeout: float = 10.0,
    servo_args: Optional[list[str]] = None,
    cache_dir: Path = Path("target/bisect"),
    repo: str = DEFAULT_NIGHTLY_REPO,
    asset_name: str = DEFAULT_ASSET,
    token: Optional[str] = None,
    keep_builds: bool = False,
    engine: str = "servo",
    target_message: Optional[str] = None,
    target_source_file: Optional[str] = None,
    refine_ci: bool = True,
) -> tuple[BisectResult, list[str]]:
    cache_dir = Path(cache_dir).resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    if engine == "ladybird":
        nightlies = fetch_ladybird_nightlies()
        if good:
            nightlies = [n for n in nightlies if n.tag >= good]
        if bad:
            nightlies = [n for n in nightlies if n.tag <= bad]
    else:
        nightlies = fetch_nightlies(repo=repo, asset_name=asset_name, token=token, oldest=good)
        if bad:
            nightlies = [n for n in nightlies if n.tag <= bad]
    if not nightlies:
        raise ValueError(f"No {engine} nightlies available for bisect")
    print(f"Found {len(nightlies)} {engine} nightlies: {nightlies[0].tag} .. {nightlies[-1].tag}")

    def is_bad(nightly: Nightly) -> bool:
        binary = install_nightly(nightly, cache_dir, token=token)
        try:
            return reproduces(
                binary,
                testcase,
                pattern=pattern,
                attempts=attempts,
                timeout=timeout,
                servo_args=servo_args,
                target_message=target_message,
                target_source_file=target_source_file,
            )
        finally:
            if not keep_builds:
                shutil.rmtree(build_dir_for(nightly, cache_dir), ignore_errors=True)

    result = bisect_nightlies(nightlies, is_bad, good=good, bad=bad, allow_pre_existing=True)

    # Stage 2: refine a 1-day Servo nightly range down to a single PR/commit using main.yml CI artifacts
    if (
        engine == "servo"
        and refine_ci
        and not result.pre_existing
        and result.last_good.sha
        and result.first_bad.sha
        and result.last_good.sha != result.first_bad.sha
    ):
        try:
            ci_builds = fetch_servo_ci_builds(
                result.last_good.sha,
                result.first_bad.sha,
                token=token,
                good_date=result.last_good.tag,
                bad_date=result.first_bad.tag,
            )
            if len(ci_builds) >= 2:
                print(
                    f"Stage 2 (per-commit CI bisect): refining {result.last_good.tag}..{result.first_bad.tag} "
                    f"across {len(ci_builds)} main.yml builds..."
                )
                # Anchor with known-good and known-bad nightlies on the ends
                chain = [result.last_good, *[b for b in ci_builds if b.sha not in {result.last_good.sha, result.first_bad.sha}], result.first_bad]
                if len(chain) > 2:
                    refined = bisect_nightlies(
                        chain,
                        is_bad,
                        good=chain[0].tag,
                        bad=chain[-1].tag,
                        initial_tested=result.tested,
                    )
                    merged_tested = {**result.tested, **refined.tested}
                    result = BisectResult(
                        last_good=refined.last_good,
                        first_bad=refined.first_bad,
                        tested=merged_tested,
                        stage="ci-commit",
                    )
        except Exception as exc:
            print(f"Notice: Stage 2 per-commit CI refinement skipped ({exc}); keeping Stage 1 nightly range.")

    try:
        commits = fetch_commit_range(result, token=token) if not result.pre_existing else []
    except Exception as exc:
        print(f"Warning: could not fetch commit range: {exc}")
        commits = []
    return result, commits
