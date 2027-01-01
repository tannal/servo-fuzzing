"""Download and extract the latest Servo nightly binary for the current host."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from .bundle import download_bundle

DEFAULT_NIGHTLY_REPO = "servo/servo-nightly-builds"
LADYBIRD_RELEASES_URL = "https://download.ladybird.org/releases.json"
LADYBIRD_GITHUB_REPO = "LadybirdBrowser/ladybird"
LADYBIRD_NIGHTLY_WORKFLOW = "nightly-lagom.yml"


@dataclass(frozen=True)
class PlatformTarget:
    os_name: str
    arch: str
    asset_name: str
    archive_format: str
    binary_name: str
    note: Optional[str] = None


_TARGETS: dict[tuple[str, str], PlatformTarget] = {
    ("linux", "x86_64"): PlatformTarget(
        os_name="linux",
        arch="x86_64",
        asset_name="servo-x86_64-linux-gnu.tar.gz",
        archive_format="tar.gz",
        binary_name="servoshell",
    ),
    ("linux", "aarch64"): PlatformTarget(
        os_name="linux",
        arch="aarch64",
        asset_name="servo-aarch64-linux-gnu.tar.gz",
        archive_format="tar.gz",
        binary_name="servoshell",
    ),
    ("macos", "aarch64"): PlatformTarget(
        os_name="macos",
        arch="aarch64",
        asset_name="servo-aarch64-apple-darwin.dmg",
        archive_format="dmg",
        binary_name="servoshell",
    ),
    ("macos", "x86_64"): PlatformTarget(
        os_name="macos",
        arch="x86_64",
        asset_name="servo-x86_64-apple-darwin.dmg",
        archive_format="dmg",
        binary_name="servoshell",
    ),
    ("windows", "x86_64"): PlatformTarget(
        os_name="windows",
        arch="x86_64",
        asset_name="servo-x86_64-windows-msvc.zip",
        archive_format="zip",
        binary_name="servoshell.exe",
    ),
    ("windows", "aarch64"): PlatformTarget(
        os_name="windows",
        arch="aarch64",
        asset_name="servo-x86_64-windows-msvc.zip",
        archive_format="zip",
        binary_name="servoshell.exe",
        note="No native Windows ARM64 Servo nightly asset; using x86_64 build (runs via Windows x64 emulation).",
    ),
}


def normalize_os(raw: str) -> str:
    value = raw.strip().lower()
    if value == "linux":
        return "linux"
    if value in {"darwin", "macos", "osx", "mac"}:
        return "macos"
    if value in {"windows", "win32", "win64", "cygwin", "msys"} or value.startswith(("mingw", "msys", "cygwin")):
        return "windows"
    raise ValueError(f"Unsupported operating system: {raw!r} (expected linux, macos, or windows)")


def normalize_arch(raw: str) -> str:
    value = raw.strip().lower()
    if value in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    if value in {"aarch64", "arm64", "armv8", "armv8l", "armv8b"}:
        return "aarch64"
    raise ValueError(f"Unsupported CPU architecture: {raw!r} (expected x86_64/amd64 or aarch64/arm64)")


def _macos_is_arm64_host() -> bool:
    try:
        res = subprocess.run(
            ["sysctl", "-n", "hw.optional.arm64"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return res.returncode == 0 and res.stdout.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        return False


def detect_platform(
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
) -> PlatformTarget:
    os_name = normalize_os(os_override if os_override is not None else platform.system())
    arch = normalize_arch(arch_override if arch_override is not None else platform.machine())

    if os_override is None and arch_override is None and os_name == "macos" and arch == "x86_64":
        if _macos_is_arm64_host():
            arch = "aarch64"

    target = _TARGETS.get((os_name, arch))
    if target is None:
        raise ValueError(f"Unsupported platform combination: {os_name}/{arch}")
    return target


def default_nightly_asset() -> str:
    try:
        return detect_platform().asset_name
    except ValueError:
        return _TARGETS[("linux", "x86_64")].asset_name


def nightly_download_url(
    asset_name: str,
    repo: str = DEFAULT_NIGHTLY_REPO,
    tag: str = "latest",
) -> str:
    tag_clean = tag.strip() if tag else "latest"
    if tag_clean.lower() == "latest":
        return f"https://github.com/{repo}/releases/latest/download/{asset_name}"
    return f"https://github.com/{repo}/releases/download/{tag_clean}/{asset_name}"


def fetch_expected_sha256(
    asset_url: str,
    token: Optional[str] = None,
    timeout: float = 30.0,
) -> Optional[str]:
    for proto in ("http", "https"):
        upper = os.environ.get(f"{proto.upper()}_PROXY")
        if upper and not os.environ.get(f"{proto}_proxy"):
            os.environ[f"{proto}_proxy"] = upper

    headers = {"User-Agent": "servo-fuzzing-nightly/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(f"{asset_url}.sha256", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise

    match = re.search(r"\b([0-9a-fA-F]{64})\b", text)
    return match.group(1).lower() if match else None


def verify_sha256(archive_path: Path, expected: str) -> None:
    expected_clean = expected.strip().lower()
    digest = hashlib.sha256()
    with Path(archive_path).open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    if actual != expected_clean:
        raise ValueError(f"SHA256 mismatch for {archive_path.name}: expected {expected_clean}, got {actual}")


def _validate_member_path(name: str) -> None:
    if not name or name.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", name):
        raise ValueError(f"Unsafe archive entry path: {name!r}")
    parts = [part for part in re.split(r"[\\/]", name) if part]
    if ".." in parts:
        raise ValueError(f"Unsafe archive traversal path: {name!r}")


def _unwrap_single_root(stage_dir: Path) -> Path:
    entries = [p for p in stage_dir.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].name.endswith(".app"):
        return entries[0]
    return stage_dir


def find_servoshell_binary(root: Path) -> Path:
    root = Path(root)
    for rel in (
        Path("servoshell"),
        Path("servoshell.exe"),
        Path("servo") / "servoshell",
        Path("servo") / "servoshell.exe",
        Path("Servo.app") / "Contents" / "MacOS" / "servoshell",
    ):
        cand = root / rel
        if cand.is_file():
            return cand

    for name in ("servoshell", "servoshell.exe"):
        for match in sorted(root.rglob(name)):
            if match.is_file():
                return match
    raise FileNotFoundError(f"servoshell binary not found in {root}")


def _extract_tar_gz(archive: Path, stage_dir: Path) -> None:
    resolved_stage = stage_dir.resolve()
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            _validate_member_path(member.name)
            if member.issym() or member.islnk():
                link = member.linkname
                if link.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", link):
                    raise ValueError(f"Unsafe archive symlink target: {link!r}")
                if member.issym():
                    link_dest = (resolved_stage / PurePosixPath(member.name).parent / link).resolve()
                else:
                    link_dest = (resolved_stage / link).resolve()
                if not link_dest.is_relative_to(resolved_stage):
                    raise ValueError(f"Unsafe archive link escaping target directory: {link!r}")
        tar.extractall(stage_dir, members=members)


def _extract_zip(archive: Path, stage_dir: Path) -> None:
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            _validate_member_path(info.filename)
        zf.extractall(stage_dir)


def _extract_dmg(archive: Path, stage_dir: Path) -> None:
    if sys.platform != "darwin":
        raise RuntimeError(
            "Cannot extract macOS .dmg archives on a non-macOS host; pass --download-only to save the .dmg file."
        )

    mount_dir = Path(tempfile.mkdtemp(prefix="servo-dmg-mount-"))
    try:
        subprocess.run(
            ["hdiutil", "attach", str(archive), "-nobrowse", "-readonly", "-mountpoint", str(mount_dir)],
            check=True,
        )
        apps = sorted(p for p in mount_dir.iterdir() if p.is_dir() and p.name.endswith(".app"))
        if not apps:
            raise FileNotFoundError(f"No .app bundle found inside mounted DMG: {archive}")
        app_src = next((p for p in apps if p.name.lower() == "servo.app"), apps[0])
        app_dest = stage_dir / app_src.name
        if shutil.which("ditto"):
            subprocess.run(["ditto", str(app_src), str(app_dest)], check=True)
        else:
            shutil.copytree(app_src, app_dest, symlinks=True)

        macos_dir = app_dest / "Contents" / "MacOS"
        if not macos_dir.is_dir():
            raise FileNotFoundError(f"Missing Contents/MacOS directory inside {app_dest}")

        exe = macos_dir / "servoshell"
        if not exe.is_file():
            candidates = sorted(p for p in macos_dir.iterdir() if p.is_file() and os.access(p, os.X_OK))
            if not candidates:
                candidates = sorted(p for p in macos_dir.iterdir() if p.is_file())
            if not candidates:
                raise FileNotFoundError(f"No executable found in {macos_dir}")
            exe = candidates[0]

        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        try:
            subprocess.run(
                ["xattr", "-dr", "com.apple.quarantine", str(app_dest)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

        wrapper = stage_dir / "servoshell"
        wrapper.write_text(
            f'#!/bin/sh\nexec "$(dirname "$0")/{app_dest.name}/Contents/MacOS/{exe.name}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    finally:
        for detach_cmd in (
            ["hdiutil", "detach", str(mount_dir), "-quiet"],
            ["hdiutil", "detach", str(mount_dir), "-force", "-quiet"],
        ):
            try:
                res = subprocess.run(detach_cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if res.returncode == 0:
                    break
            except OSError:
                break
        if mount_dir.exists() and not any(mount_dir.iterdir()):
            mount_dir.rmdir()


def extract_nightly_archive(
    archive: Path,
    dest_dir: Path,
    archive_format: Optional[str] = None,
) -> Path:
    archive = Path(archive).resolve()
    dest_dir = Path(dest_dir).resolve()
    dest_dir.parent.mkdir(parents=True, exist_ok=True)

    fmt = archive_format
    if not fmt:
        lower = archive.name.lower()
        if lower.endswith((".tar.gz", ".tgz")):
            fmt = "tar.gz"
        elif lower.endswith(".zip"):
            fmt = "zip"
        elif lower.endswith(".dmg"):
            fmt = "dmg"
        else:
            raise ValueError(f"Unsupported archive format: {archive.name}")

    with tempfile.TemporaryDirectory(prefix=".servo-extract-", dir=dest_dir.parent) as tmp_dir:
        stage = Path(tmp_dir) / "stage"
        stage.mkdir(parents=True, exist_ok=True)
        if fmt == "tar.gz":
            _extract_tar_gz(archive, stage)
        elif fmt == "zip":
            _extract_zip(archive, stage)
        elif fmt == "dmg":
            _extract_dmg(archive, stage)
        else:
            raise ValueError(f"Unsupported archive format: {fmt}")

        payload_root = _unwrap_single_root(stage)
        find_servoshell_binary(payload_root)

        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        shutil.move(str(payload_root), str(dest_dir))

    binary = find_servoshell_binary(dest_dir)
    if os.name != "nt":
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return binary


def download_latest_nightly(
    output_dir: Path = Path("servo"),
    tag: str = "latest",
    repo: str = DEFAULT_NIGHTLY_REPO,
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
    token: Optional[str] = None,
    verify: bool = True,
    download_only: bool = False,
    keep_archive: bool = False,
) -> Path:
    target = detect_platform(os_override=os_override, arch_override=arch_override)
    url = nightly_download_url(target.asset_name, repo=repo, tag=tag)
    output_dir = Path(output_dir).resolve()

    print(f"Detected platform: {target.os_name}/{target.arch} -> {target.asset_name}")
    if target.note:
        print(f"Note: {target.note}")
    print(f"Release URL: {url}")

    if download_only:
        output_dir.mkdir(parents=True, exist_ok=True)
        archive_path = output_dir / target.asset_name
    else:
        archive_path = output_dir.parent / target.asset_name

    token_val = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    download_bundle(url=url, output_path=archive_path, token=token_val, timeout=120.0)

    if verify:
        expected = fetch_expected_sha256(url, token=token_val)
        if expected:
            verify_sha256(archive_path, expected)
            print(f"Verified SHA256: {expected}")
        else:
            print(f"Warning: {target.asset_name}.sha256 not available; skipping checksum verification.")

    if download_only:
        print(f"Saved nightly archive to {archive_path}")
        return archive_path

    try:
        binary = extract_nightly_archive(archive_path, output_dir, archive_format=target.archive_format)
    finally:
        if not keep_archive and archive_path.exists():
            archive_path.unlink()

    print(f"Installed servoshell binary at {binary}")
    return binary


def fetch_ladybird_releases(
    releases_url: str = LADYBIRD_RELEASES_URL,
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """Fetch and parse Ladybird releases from `releases.json` (newest first)."""
    for proto in ("http", "https"):
        upper = os.environ.get(f"{proto.upper()}_PROXY")
        if upper and not os.environ.get(f"{proto}_proxy"):
            os.environ[f"{proto}_proxy"] = upper

    req = urllib.request.Request(releases_url, headers={"User-Agent": "servo-fuzzing-nightly/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, list):
        raise ValueError(f"Unexpected Ladybird releases.json schema from {releases_url}")
    return releases


def select_ladybird_download(
    release: dict[str, Any],
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
    prefer_deb: bool = True,
    ubuntu_version: Optional[str] = None,
) -> dict[str, Any]:
    """Select the matching download entry from a Ladybird release object."""
    os_name = normalize_os(os_override if os_override is not None else platform.system())
    arch = normalize_arch(arch_override if arch_override is not None else platform.machine())
    if os_override is None and arch_override is None and os_name == "macos" and arch == "x86_64":
        if _macos_is_arm64_host():
            arch = "aarch64"

    want_platform = {"linux": "linux", "macos": "macos", "windows": "windows"}.get(os_name, os_name)
    want_arches = {"x86_64": {"x86_64", "amd64"}, "aarch64": {"aarch64", "arm64"}}.get(arch, {arch})

    matches = [
        item for item in release.get("downloads", [])
        if str(item.get("platform", "")).strip().lower() == want_platform
        and str(item.get("architecture", "")).strip().lower() in want_arches
    ]
    if not matches:
        raise ValueError(
            f"No Ladybird download found for {os_name}/{arch} in release {release.get('version', 'unknown')}"
        )

    if os_name == "linux":
        if prefer_deb:
            host_ubuntu = ubuntu_version if ubuntu_version is not None else (
                _detect_ubuntu_version() if os_override is None else None
            )
            if host_ubuntu:
                tag_pat = f"ubuntu{host_ubuntu}"
                for item in matches:
                    name = str(item.get("name", "")).lower()
                    if name.endswith(".deb") and tag_pat in name:
                        return item
        else:
            for item in matches:
                if str(item.get("name", "")).lower().endswith(".appimage"):
                    return item

    return matches[0]


def derive_ladybird_apt_dbgsym_url(deb_url: str) -> Optional[str]:
    """Derive the public apt.ladybird.org debug-symbols .deb URL from a main .deb URL."""
    m = re.match(r"^(https?://apt\.ladybird\.org/pool/)main(/l/ladybird/)ladybird_(.+\.deb)$", deb_url.strip())
    if not m:
        return None
    return f"{m.group(1)}debug{m.group(2)}ladybird-dbgsym_{m.group(3)}"


def _gh_available() -> bool:
    return shutil.which("gh") is not None


def fetch_ladybird_github_runs(
    repo: str = LADYBIRD_GITHUB_REPO,
    workflow: str = LADYBIRD_NIGHTLY_WORKFLOW,
    token: Optional[str] = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Fetch successful Ladybird nightly-lagom.yml workflow runs from GitHub (newest first)."""
    if _gh_available() and not token:
        res = subprocess.run(
            [
                "gh", "run", "list",
                "--repo", repo,
                "--workflow", workflow,
                "--status", "success",
                "--limit", str(limit),
                "--json", "databaseId,headSha,createdAt,displayTitle",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            raw_runs = json.loads(res.stdout)
            return [
                {
                    "id": r["databaseId"],
                    "head_sha": r.get("headSha"),
                    "created_at": r.get("createdAt"),
                    "name": r.get("displayTitle"),
                }
                for r in raw_runs
            ]

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "servo-fuzzing-nightly/1.0"}
    tok = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs?status=success&per_page={limit}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [
        {
            "id": r["id"],
            "head_sha": r.get("head_sha"),
            "created_at": r.get("created_at"),
            "name": r.get("name"),
        }
        for r in data.get("workflow_runs", [])
    ]


def fetch_ladybird_run_artifacts(
    run_id: int,
    repo: str = LADYBIRD_GITHUB_REPO,
    token: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Fetch non-expired artifacts for a Ladybird GitHub Actions run."""
    if _gh_available() and not token:
        res = subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            return [a for a in data.get("artifacts", []) if not a.get("expired")]

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "servo-fuzzing-nightly/1.0"}
    tok = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [a for a in data.get("artifacts", []) if not a.get("expired")]


def _detect_ubuntu_version() -> Optional[str]:
    """Return host Ubuntu VERSION_ID (e.g. '26.04', '24.04') if running on Ubuntu."""
    os_release = Path("/etc/os-release")
    if not os_release.is_file():
        return None
    try:
        text = os_release.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not re.search(r'(?m)^ID=(?:"?ubuntu"?)$', text, re.I):
        return None
    m = re.search(r'(?m)^VERSION_ID="?(\d+\.\d+)"?$', text)
    return m.group(1) if m else None


def select_ladybird_github_artifact(
    artifacts: list[dict[str, Any]],
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
    ubuntu_version: Optional[str] = None,
) -> dict[str, Any]:
    """Select the best binary artifact from a Ladybird nightly-lagom.yml run."""
    os_name = normalize_os(os_override if os_override is not None else platform.system())
    arch = normalize_arch(arch_override if arch_override is not None else platform.machine())
    if os_override is None and arch_override is None and os_name == "macos" and arch == "x86_64":
        if _macos_is_arm64_host():
            arch = "aarch64"

    names = {a.get("name", ""): a for a in artifacts if not a.get("expired")}

    def _pick(patterns: list[str]) -> Optional[dict[str, Any]]:
        for pat in patterns:
            rx = re.compile(pat, re.IGNORECASE)
            for name, art in names.items():
                if rx.search(name):
                    return art
        return None

    if os_name == "linux":
        deb_arch = "amd64" if arch == "x86_64" else "arm64"
        patterns: list[str] = []
        host_ubuntu = ubuntu_version if ubuntu_version is not None else (
            _detect_ubuntu_version() if os_override is None else None
        )
        if host_ubuntu:
            patterns.append(rf"^ladybird_[^/]*ubuntu{re.escape(host_ubuntu)}_{deb_arch}\.deb$")
        patterns.extend([
            rf"^ladybird_[^/]*ubuntu26\.04_{deb_arch}\.deb$",
            rf"^ladybird_[^/]*ubuntu24\.04_{deb_arch}\.deb$",
            rf"^ladybird_[^/]*ubuntu\d+\.\d+_{deb_arch}\.deb$",
            rf"^ladybird-.*Linux-{arch}\.AppImage$",
        ])
        picked = _pick(patterns)
    elif os_name == "macos":
        picked = _pick([r"^ladybird-macOS-arm64\.tar\.xz$", r"^ladybird-macOS-.*\.dmg$"])
    else:
        picked = _pick([r"^ladybird-Windows-x64\.zip$"])

    if picked is None:
        raise ValueError(f"No matching Ladybird GitHub artifact found for {os_name}/{arch}")
    return picked


def select_ladybird_dbgsym_artifact(
    artifacts: list[dict[str, Any]],
    main_artifact: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Return the matching ladybird-dbgsym .deb artifact for a selected Linux .deb, if present."""
    main_name = str(main_artifact.get("name", ""))
    if not main_name.lower().startswith("ladybird_") or not main_name.lower().endswith(".deb"):
        return None
    expected = "ladybird-dbgsym_" + main_name[len("ladybird_"):]
    for art in artifacts:
        if not art.get("expired") and str(art.get("name", "")) == expected:
            return art
    return None


def find_ladybird_binary(root: Path) -> Path:
    root = Path(root)
    for rel in (
        Path("ladybird"),
        Path("AppRun"),
        Path("squashfs-root") / "AppRun",
        Path("usr") / "bin" / "ladybird",
        Path("usr") / "bin" / "Ladybird",
        Path("Ladybird.app") / "Contents" / "MacOS" / "Ladybird",
        Path("Ladybird.exe"),
    ):
        cand = root / rel
        if cand.is_file():
            return cand
    for name in ("AppRun", "ladybird", "Ladybird", "Ladybird.exe"):
        for match in sorted(root.rglob(name)):
            if match.is_file():
                return match
    raise FileNotFoundError(f"ladybird binary not found in {root}")


def extract_ladybird_archive(archive: Path, dest_dir: Path) -> Path:
    """Extract a Ladybird AppImage, .deb, .tar.xz, .zip, or .dmg into `dest_dir`."""
    archive = Path(archive).resolve()
    dest_dir = Path(dest_dir).resolve()
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    lower = archive.name.lower()

    if lower.endswith(".appimage"):
        archive.chmod(archive.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        with tempfile.TemporaryDirectory(prefix=".ladybird-extract-", dir=dest_dir.parent) as tmp_dir:
            tmp_path = Path(tmp_dir)
            subprocess.run([str(archive), "--appimage-extract"], cwd=str(tmp_path), check=True, capture_output=True)
            extracted = tmp_path / "squashfs-root"
            if not extracted.is_dir():
                raise FileNotFoundError(f"AppImage extraction did not produce squashfs-root: {archive}")
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            shutil.move(str(extracted), str(dest_dir))

        apprun = dest_dir / "AppRun"
        if apprun.is_file():
            apprun.chmod(apprun.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            wrapper = dest_dir / "ladybird"
            wrapper.write_text(
                '#!/bin/sh\nexec "$(dirname "$0")/AppRun" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            return wrapper
        return find_ladybird_binary(dest_dir)

    if lower.endswith(".deb"):
        with tempfile.TemporaryDirectory(prefix=".ladybird-deb-", dir=dest_dir.parent) as tmp_dir:
            stage = Path(tmp_dir) / "stage"
            stage.mkdir(parents=True, exist_ok=True)
            subprocess.run(["dpkg-deb", "-x", str(archive), str(stage)], check=True, capture_output=True)
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            shutil.move(str(stage), str(dest_dir))

        inner_bin = find_ladybird_binary(dest_dir)
        inner_bin.chmod(inner_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        rel_bin = inner_bin.relative_to(dest_dir)
        wrapper = dest_dir / "ladybird"
        if wrapper.resolve() != inner_bin.resolve():
            wrapper.write_text(
                '#!/bin/sh\n'
                'DIR="$(cd "$(dirname "$0")" && pwd)"\n'
                'export LD_LIBRARY_PATH="$DIR/usr/lib:$DIR/usr/lib/x86_64-linux-gnu:$DIR/usr/lib/aarch64-linux-gnu:${LD_LIBRARY_PATH:-}"\n'
                'export XDG_DATA_DIRS="$DIR/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"\n'
                f'exec "$DIR/{rel_bin.as_posix()}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            return wrapper
        return inner_bin

    if lower.endswith(".tar.xz") or lower.endswith(".tar.gz") or lower.endswith(".tgz"):
        with tempfile.TemporaryDirectory(prefix=".ladybird-tar-", dir=dest_dir.parent) as tmp_dir:
            stage = Path(tmp_dir) / "stage"
            stage.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive, "r:*") as tar:
                tar.extractall(stage)
            payload = _unwrap_single_root(stage)
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            shutil.move(str(payload), str(dest_dir))
        return find_ladybird_binary(dest_dir)

    if lower.endswith(".zip"):
        with tempfile.TemporaryDirectory(prefix=".ladybird-zip-", dir=dest_dir.parent) as tmp_dir:
            stage = Path(tmp_dir) / "stage"
            stage.mkdir(parents=True, exist_ok=True)
            _extract_zip(archive, stage)
            # GitHub Actions artifact zips often wrap a single .deb/.tar.xz/.AppImage
            inner_files = [p for p in stage.rglob("*") if p.is_file()]
            if len(inner_files) == 1 and inner_files[0].name.lower().endswith(
                (".deb", ".appimage", ".tar.xz", ".tar.gz", ".dmg")
            ):
                return extract_ladybird_archive(inner_files[0], dest_dir)
            payload = _unwrap_single_root(stage)
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            shutil.move(str(payload), str(dest_dir))
        return find_ladybird_binary(dest_dir)

    if lower.endswith(".dmg"):
        with tempfile.TemporaryDirectory(prefix=".ladybird-extract-", dir=dest_dir.parent) as tmp_dir:
            stage = Path(tmp_dir) / "stage"
            stage.mkdir(parents=True, exist_ok=True)
            _extract_dmg(archive, stage)
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            shutil.move(str(stage), str(dest_dir))
        return find_ladybird_binary(dest_dir)

    raise ValueError(f"Unsupported Ladybird archive format: {archive.name}")


def _download_ladybird_from_github(
    output_dir: Path,
    tag: str = "latest",
    repo: str = LADYBIRD_GITHUB_REPO,
    workflow: str = LADYBIRD_NIGHTLY_WORKFLOW,
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
    token: Optional[str] = None,
    download_only: bool = False,
    keep_archive: bool = False,
) -> Path:
    runs = fetch_ladybird_github_runs(repo=repo, workflow=workflow, token=token, limit=20)
    if not runs:
        raise ValueError(f"No successful {workflow} runs found in {repo}")

    tag_clean = (tag or "latest").strip()
    if tag_clean.lower() == "latest":
        run = runs[0]
    else:
        run = next(
            (r for r in runs if str(r["id"]) == tag_clean or (r.get("head_sha") or "").startswith(tag_clean)),
            None,
        )
        if run is None:
            raise ValueError(f"Ladybird GitHub run {tag_clean!r} not found in recent {workflow} runs")

    artifacts = fetch_ladybird_run_artifacts(run["id"], repo=repo, token=token)
    art = select_ladybird_github_artifact(artifacts, os_override=os_override, arch_override=arch_override)
    dbgsym_art = select_ladybird_dbgsym_artifact(artifacts, art)
    art_name = art["name"]
    print(f"Ladybird GitHub nightly run {run['id']} ({(run.get('head_sha') or '')[:10]}) -> {art_name}")

    output_dir = Path(output_dir).resolve()
    output_dir.parent.mkdir(parents=True, exist_ok=True)

    def _install_dbgsym(dbgsym_file: Path) -> None:
        try:
            with tempfile.TemporaryDirectory(prefix=".ladybird-dbgsym-", dir=output_dir.parent) as tmp_dbg:
                dbg_path = Path(tmp_dbg)
                if dbgsym_file.name.lower().endswith(".zip"):
                    _extract_zip(dbgsym_file, dbg_path)
                    debs = [p for p in dbg_path.rglob("*.deb") if p.is_file()]
                    if not debs:
                        return
                    dbgsym_file = debs[0]
                subprocess.run(["dpkg-deb", "-x", str(dbgsym_file), str(output_dir)], check=True, capture_output=True)
                print(f"Installed Ladybird debug symbols into {output_dir / 'usr' / 'lib' / 'debug'}")
        except Exception as exc:
            print(f"Notice: could not extract Ladybird dbgsym ({exc}); continuing without debug symbols")

    if _gh_available() and not token:
        with tempfile.TemporaryDirectory(prefix=".ladybird-gh-", dir=output_dir.parent) as tmp_dl:
            subprocess.run(
                [
                    "gh", "run", "download", str(run["id"]),
                    "--repo", repo,
                    "--name", art_name,
                    "--dir", tmp_dl,
                ],
                check=True,
            )
            dl_files = [p for p in Path(tmp_dl).rglob("*") if p.is_file()]
            if not dl_files:
                raise FileNotFoundError(f"gh run download produced no files for artifact {art_name}")
            target_file = dl_files[0]
            if download_only:
                output_dir.mkdir(parents=True, exist_ok=True)
                dest = output_dir / target_file.name
                shutil.move(str(target_file), str(dest))
                print(f"Saved Ladybird artifact to {dest}")
                return dest
            binary = extract_ladybird_archive(target_file, output_dir)
            if dbgsym_art:
                with tempfile.TemporaryDirectory(prefix=".ladybird-gh-dbg-", dir=output_dir.parent) as tmp_dbg_dl:
                    res = subprocess.run(
                        [
                            "gh", "run", "download", str(run["id"]),
                            "--repo", repo,
                            "--name", dbgsym_art["name"],
                            "--dir", tmp_dbg_dl,
                        ],
                        check=False,
                    )
                    if res.returncode == 0:
                        dbg_files = [p for p in Path(tmp_dbg_dl).rglob("*") if p.is_file()]
                        if dbg_files:
                            _install_dbgsym(dbg_files[0])
            print(f"Installed ladybird binary at {binary}")
            return binary

    tok = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not tok:
        raise ValueError("GitHub token or authenticated `gh` CLI is required to download GitHub Actions artifacts")

    archive_url = f"https://api.github.com/repos/{repo}/actions/artifacts/{art['id']}/zip"
    archive_path = (output_dir if download_only else output_dir.parent) / f"{art_name}.zip"
    if download_only:
        output_dir.mkdir(parents=True, exist_ok=True)
    download_bundle(url=archive_url, output_path=archive_path, token=tok, timeout=180.0)
    if download_only:
        print(f"Saved Ladybird artifact zip to {archive_path}")
        return archive_path
    try:
        binary = extract_ladybird_archive(archive_path, output_dir)
    finally:
        if not keep_archive and archive_path.exists():
            archive_path.unlink()
    if dbgsym_art:
        dbg_url = f"https://api.github.com/repos/{repo}/actions/artifacts/{dbgsym_art['id']}/zip"
        dbg_zip = output_dir.parent / f"{dbgsym_art['name']}.zip"
        try:
            download_bundle(url=dbg_url, output_path=dbg_zip, token=tok, timeout=180.0)
            _install_dbgsym(dbg_zip)
        except Exception as exc:
            print(f"Notice: could not download Ladybird dbgsym ({exc}); continuing without debug symbols")
        finally:
            if not keep_archive and dbg_zip.exists():
                dbg_zip.unlink()
    print(f"Installed ladybird binary at {binary}")
    return binary


def download_ladybird_nightly(
    output_dir: Path = Path("ladybird"),
    tag: str = "latest",
    releases_url: str = LADYBIRD_RELEASES_URL,
    os_override: Optional[str] = None,
    arch_override: Optional[str] = None,
    verify: bool = True,
    download_only: bool = False,
    keep_archive: bool = False,
    source: str = "auto",
    token: Optional[str] = None,
) -> Path:
    """Download Ladybird nightly, preferring GitHub `nightly-lagom.yml` via `gh`/API with `releases.json` fallback."""
    src = (source or "auto").strip().lower()
    if src in ("auto", "github"):
        try:
            return _download_ladybird_from_github(
                output_dir=output_dir,
                tag=tag,
                os_override=os_override,
                arch_override=arch_override,
                token=token,
                download_only=download_only,
                keep_archive=keep_archive,
            )
        except Exception as exc:
            if src == "github":
                raise
            print(f"Notice: GitHub nightly-lagom.yml download unavailable ({exc}); falling back to {releases_url}")

    releases = fetch_ladybird_releases(releases_url=releases_url)
    if not releases:
        raise ValueError(f"No Ladybird releases found at {releases_url}")

    tag_clean = (tag or "latest").strip()
    if tag_clean.lower() == "latest":
        release = releases[0]
    else:
        release = next((r for r in releases if r.get("version") == tag_clean), None)
        if release is None:
            avail = ", ".join(r.get("version", "?") for r in releases[:5])
            raise ValueError(f"Ladybird release {tag_clean!r} not found (available: {avail})")

    item = select_ladybird_download(
        release,
        os_override=os_override,
        arch_override=arch_override,
        prefer_deb=(src != "appimage"),
    )
    url = item["url"]
    name = item["name"]
    expected_sha = item.get("sha256")
    output_dir = Path(output_dir).resolve()

    print(f"Ladybird release: {release.get('version')} ({release.get('published', '')})")
    print(f"Release URL: {url}")

    if download_only:
        output_dir.mkdir(parents=True, exist_ok=True)
        archive_path = output_dir / name
    else:
        archive_path = output_dir.parent / name

    download_bundle(url=url, output_path=archive_path, timeout=180.0)

    if verify and expected_sha:
        verify_sha256(archive_path, expected_sha)
        print(f"Verified SHA256: {expected_sha}")

    if download_only:
        print(f"Saved Ladybird archive to {archive_path}")
        return archive_path

    try:
        binary = extract_ladybird_archive(archive_path, output_dir)
    finally:
        if not keep_archive and archive_path.exists():
            archive_path.unlink()

    dbgsym_url = derive_ladybird_apt_dbgsym_url(url)
    if dbgsym_url:
        dbg_path = output_dir.parent / Path(dbgsym_url).name
        try:
            print(f"Downloading Ladybird debug symbols: {dbgsym_url}")
            download_bundle(url=dbgsym_url, output_path=dbg_path, timeout=180.0)
            subprocess.run(["dpkg-deb", "-x", str(dbg_path), str(output_dir)], check=True, capture_output=True)
            print(f"Installed Ladybird debug symbols into {output_dir / 'usr' / 'lib' / 'debug'}")
        except Exception as exc:
            print(f"Notice: could not install Ladybird dbgsym ({exc}); continuing without debug symbols")
        finally:
            if not keep_archive and dbg_path.exists():
                dbg_path.unlink()

    print(f"Installed ladybird binary at {binary}")
    return binary

