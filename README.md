# Browser Fuzzing

Automated DOM fuzzing, bundle replay, crash triage, bisection, and upstream issue management harness for the [Servo](https://github.com/servo/servo) browser engine.

## Quick Start

### Install

```bash
# Replay, triage, minimization, bisection, and reporting (stdlib-only)
pip install -e .

# Also enable DOM generators (installs cffi for Minerva)
pip install -e .[generators]
```

On Linux, `servoshell` requires GStreamer and XKB runtime libraries:

```bash
sudo apt-get install -y \
  libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 libgstreamer-plugins-bad1.0-0 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
  gstreamer1.0-gl libxkbcommon0
```

Download the latest `servoshell` nightly for your OS and CPU architecture (`linux` x86_64/aarch64, `macos` Apple Silicon/Intel, `windows` x86_64) into `./servo/`:

```bash
servo-fuzzing nightly
# Or: python3 download-latest-nightly.py
```

## CLI Commands

| Command | Purpose |
| --- | --- |
| `servo-fuzzing nightly` | Detect OS/arch and download the latest Servo nightly into `./servo/` |
| `servo-fuzzing fuzz` | Clone/manage DOM generators, generate testcases (`--generate-only`), or run continuous fuzzing |
| `servo-fuzzing run` | Replay testcases or a versioned bundle against `servoshell` (`python -m servo_fuzzing.runner` is stdlib-only for Servo `./mach test-fuzzing`) |
| `servo-fuzzing triage` | Unified crash pipeline: `--sync`, replay, deduplicate, minimize, `--propose`, `--bisect`, and `--file-issues` |
| `servo-fuzzing sync` | Sync `signatures/rust-panic.json` and `signatures/fixed-history.json` from `servo/servo` `B-fuzzing` issues (or `--validate-only`) |
| `servo-fuzzing bundle` | Pack a versioned balanced testcase bundle (`.tar.gz`) |

### Common Local Workflows

```bash
# Continuous fuzzing (auto-clones generators on first run)
servo-fuzzing fuzz --binary ./servo/servoshell --jobs 4 --count 400

# Or fuzz + upload target/panic-corpus to the `incoming` release and trigger triage.yml
./fuzz-continuous.sh --binary ./servo/servoshell --jobs 4 --count 400

# Triage preserved crashes end-to-end (sync, dedup, minimize, bisect, preview issues)
servo-fuzzing triage target/panic-corpus \
  --sync --bisect --file-issues --dry-run \
  --corpus target/triaged-corpus \
  --repo tannal/servo-fuzzing \
  --token "$(gh auth token)"

# Replay the latest CI bundle
servo-fuzzing run --binary ./servo/servoshell --bundle latest
```

## GitHub Actions Workflows

- `.github/workflows/ci.yml`: Unit tests, workflow lint, signature validation, and bundle replay on PRs.
- `.github/workflows/fuzz.yml`: Daily upstream signature sync, fuzzing campaign, versioned bundle release, and issue filing.
- `.github/workflows/triage.yml`: Automated triage, minimization, bisection, and issue filing for uploaded crash corpora (`incoming` release, issue `/triage`, or manual dispatch).
