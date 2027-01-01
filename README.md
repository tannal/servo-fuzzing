# Browser Fuzzing (Servo & Ladybird)

Automated DOM fuzzing, `--pref` matrix exploration, timeout-rate control, 2-stage bisection, and crash triage harness for **Servo** and **Ladybird**.

## Quick Start

```bash
pip install -e .[generators]

# Download latest nightly (Servo default, or Ladybird via GitHub nightly-lagom.yml + releases.json fallback)
servo-fuzzing nightly --engine servo
servo-fuzzing nightly --engine ladybird
```

## CLI (6 Commands)

| Command | Purpose |
| --- | --- |
| `servo-fuzzing nightly` | Download latest Servo or Ladybird nightly (`--engine servo\|ladybird`) |
| `servo-fuzzing fuzz` | Generate DOM testcases (`domato`/`freedom`/`minerva`) or run continuous fuzzing |
| `servo-fuzzing run` | Replay testcases/bundles with `--profile` (`default`, `all`, `random:N`), `--pref`, `--target-timeout-rate`, `--max-duration` |
| `servo-fuzzing triage` | Unified crash pipeline: reproduce, dedup, minimize (preserving `flaky`), 2-stage bisect, file issues |
| `servo-fuzzing sync` | Sync `signatures/rust-panic.json` & `fixed-history.json` from `servo/servo` `B-fuzzing` issues |
| `servo-fuzzing bundle` | Pack versioned balanced testcase bundles (`.tar.gz`, archived to GitHub Releases) |

### Common Workflows

```bash
# Multi-profile fuzzing with timeout-rate control
servo-fuzzing run --engine servo --profile default,layout-unstable,accessibility,random:2 \
  --testcases target/generated --timeout 2.0 --target-timeout-rate 0.15 --generator-timeout freedom=1.5

# Continuous fuzzing (uploads corpus & triggers triage.yml with source:continuous)
./fuzz-continuous.sh --engine servo --profile default,layout-unstable --jobs 4 --count 400

# Ingest any external crash repo/archive via GitHub Actions (no manual gh issue create)
gh workflow run triage.yml -f engine=servo -f source=source:external \
  -f bundle_url="https://github.com/<owner>/<repo>/archive/refs/heads/main.tar.gz"
```

## GitHub Workflows & Issue KPI Taxonomy

- **`.github/workflows/ci.yml`**: Unit tests + `actionlint` + dual-engine (`servo` & `ladybird`) daily fuzzing smoke test.
- **`.github/workflows/fuzz.yml`**: Daily multi-profile matrix (`engine`: `servo` default / `ladybird` selectable, configurable `max_minutes=60`), 2-stage bisect (nightly → per-PR `main.yml` CI artifact), issue filing (`source:daily`), and versioned Release bundle archival.
- **`.github/workflows/triage.yml`**: Unified triage for `incoming` continuous corpora (`source:continuous`) and external archives (`source:external`).
- **Labels**: `source:daily` / `source:continuous` / `source:external` (KPI: drive non-daily unique findings toward 0), `engine:servo` / `engine:ladybird`, `flaky`, `regression`, `B-fuzzing`, `I-panic`, `C-has-manual-testcase`.
