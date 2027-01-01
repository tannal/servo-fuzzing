# Browser Fuzzing (Servo & Ladybird)

Automated DOM fuzzing, `--pref` matrix exploration, timeout-rate control, 2-stage bisection, and crash triage for **Servo** and **Ladybird**. Zero bash scripts; stdlib-only core.

## Quick Start

```bash
pip install -e .[generators]

servo-fuzzing nightly --engine servo     # Servo nightly
servo-fuzzing nightly --engine ladybird  # Ladybird nightly (GitHub nightly-lagom.yml -> releases.json)
```

## CLI (6 Commands)

| Command | Purpose |
| --- | --- |
| `servo-fuzzing nightly` | Download latest Servo or Ladybird nightly (`--engine servo\|ladybird`) |
| `servo-fuzzing fuzz` | Generate DOM testcases (`domato`/`freedom`/`minerva`) or run continuous fuzzing (`--upload` triggers `triage.yml`) |
| `servo-fuzzing run` | Run testcases/bundles with `--profile` (`default`, `all`, `random:N`), `--pref`, `--target-timeout-rate`, `--max-duration` |
| `servo-fuzzing triage` | Unified crash pipeline: reproduce, dedup, minimize (preserving `flaky`), propose, file issues |
| `servo-fuzzing sync` | Sync `signatures/rust-panic.json` & `fixed-history.json` from `servo/servo` `B-fuzzing` issues |
| `servo-fuzzing bundle` | Pack versioned balanced testcase bundles (`.tar.gz`, archived to GitHub Releases) |

### Examples

```bash
# Multi-profile fuzzing with adaptive timeout control
servo-fuzzing run --engine servo --profile default,layout-unstable,accessibility,random:2 \
  --testcases target/generated --timeout 2.0 --target-timeout-rate 0.15 --generator-timeout freedom=1.5

# Continuous fuzzing on a17 (auto-uploads new crashes & triggers triage.yml with source:continuous)
servo-fuzzing fuzz --engine servo --profile default,layout-unstable --jobs 4 --count 400 --upload
```

## Workflows (4 Only) & KPI Labels

- **`ci.yml`**: Unit tests + `actionlint` + dual-engine (`servo` & `ladybird`) daily fuzzing smoke.
- **`fuzz.yml`**: Daily multi-profile matrix (`engine`: `servo` default / `ladybird` selectable, `max_minutes=60`), issue filing (`source:daily`), and Release bundle archival.
- **`triage.yml`**: Unified triage for `incoming` continuous corpora (`source:continuous`) and external archives (`source:external`).
- **`bisect.yml`**: Event-driven 2-stage bisect (nightly → per-PR CI artifact) triggered automatically on `issues: [opened]` or `/bisect` comment.
- **Labels**: `source:daily` / `source:continuous` / `source:external`, `engine:servo` / `engine:ladybird`, `flaky`, `regression`.
