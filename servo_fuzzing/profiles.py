"""Engine-aware CLI profiles, --pref combinations, and argument resolution."""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Optional

SUPPORTED_ENGINES = ("servo", "ladybird")

SERVO_BASE_ARGS: list[str] = [
    "-xfz",
    "--temporary-storage",
    "--pref=network_connection_timeout=1",
]

SERVO_EXPERIMENTAL_ARGS: list[str] = [
    *SERVO_BASE_ARGS,
    "--enable-experimental-web-platform-features",
]

LADYBIRD_BASE_ARGS: list[str] = [
    "--headless=layout-tree",
    "--temporary-profile",
    "--disable-sandbox",
    "--force-cpu-painting",
    "--web-content-memory-limit",
    "512",
]

LADYBIRD_EXPERIMENTAL_ARGS: list[str] = [
    *LADYBIRD_BASE_ARGS,
    "--expose-experimental-interfaces",
]


@dataclass(frozen=True)
class FuzzProfile:
    name: str
    engine: str
    args: tuple[str, ...]
    description: str
    timeout_multiplier: float = 1.0


SERVO_PROFILES: dict[str, FuzzProfile] = {
    "default": FuzzProfile(
        name="default",
        engine="servo",
        args=tuple(SERVO_EXPERIMENTAL_ARGS),
        description="Experimental web platform features with isolated storage and fast network timeout",
    ),
    "stable": FuzzProfile(
        name="stable",
        engine="servo",
        args=tuple(SERVO_BASE_ARGS),
        description="Default/stable Servo preferences without --enable-experimental-web-platform-features",
    ),
    "layout-unstable": FuzzProfile(
        name="layout-unstable",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--pref=layout_css_anchor_positioning_enabled=true",
            "--pref=mathml_core_enabled=true",
            "--pref=layout_css_webkit_text_fill_color_enabled=true",
            "--pref=layout_style_sharing_cache_enabled=false",
        ),
        description="Unstable CSS/Layout features (anchor positioning, MathML, uncached style sharing)",
    ),
    "parallel-layout": FuzzProfile(
        name="parallel-layout",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--pref=layout_threads=4",
            "--pref=layout_parallelism_job_count_minimum=1",
            "--pref=layout_parallelism_job_size_minimum=1",
            "--pref=layout_css_anchor_positioning_enabled=true",
            "--pref=mathml_core_enabled=true",
        ),
        description="Aggressive parallel layout threading on small DOM subtrees",
    ),
    "accessibility": FuzzProfile(
        name="accessibility",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--pref=accessibility_enabled=true",
            "--pref=expensive_accessibility_test_assertions_enabled=true",
        ),
        description="Accessibility tree enabled with expensive integrity assertions",
    ),
    "dom-unstable": FuzzProfile(
        name="dom-unstable",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--pref=dom_adoptedstylesheet_enabled=true",
            "--pref=dom_web_animations_enabled=true",
            "--pref=dom_visual_viewport_enabled=true",
            "--pref=dom_serviceworker_enabled=true",
            "--pref=dom_servoparser_async_html_tokenizer_enabled=true",
            "--pref=dom_worklet_enabled=true",
            "--pref=dom_webrtc_enabled=true",
            "--pref=dom_webrtc_transceiver_enabled=true",
            "--pref=dom_canvas_capture_enabled=true",
            "--pref=dom_composition_event_enabled=true",
            "--pref=dom_speech_synthesis_enabled=true",
            "--pref=container_timing_enabled=true",
            "--pref=largest_contentful_paint_enabled=true",
            "--pref=viewport_meta_enabled=true",
        ),
        description="Unstable DOM and Web APIs outside --enable-experimental-web-platform-features",
    ),
    "multiprocess": FuzzProfile(
        name="multiprocess",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "-M",
            "-I",
        ),
        description="Multiprocess mode with forced IPC channels",
        timeout_multiplier=1.5,
    ),
    "mobile-touch": FuzzProfile(
        name="mobile-touch",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--window-size=320x480",
            "--device-pixel-ratio=2.0",
            "--simulate-touch-events",
            "--pref=viewport_meta_enabled=true",
            "--pref=dom_touch_events_legacy_apis_enabled=true",
        ),
        description="Mobile viewport, high DPR, touch simulation, and viewport meta",
    ),
    "zealous-gc": FuzzProfile(
        name="zealous-gc",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--zealous-gc",
        ),
        description="SpiderMonkey zealous GC stress mode (catches rooting/lifetime bugs)",
        timeout_multiplier=2.0,
    ),
    "hardening": FuzzProfile(
        name="hardening",
        engine="servo",
        args=(
            *SERVO_EXPERIMENTAL_ARGS,
            "--random-pipeline-closure-probability=0.25",
            "--random-pipeline-closure-seed=42",
        ),
        description="Constellation hardening with random pipeline closures",
    ),
}

LADYBIRD_PROFILES: dict[str, FuzzProfile] = {
    "default": FuzzProfile(
        name="default",
        engine="ladybird",
        args=tuple(LADYBIRD_EXPERIMENTAL_ARGS),
        description="Headless layout-tree mode with experimental IDL interfaces and 512 MiB memory cap",
    ),
    "stable": FuzzProfile(
        name="stable",
        engine="ladybird",
        args=tuple(LADYBIRD_BASE_ARGS),
        description="Headless layout-tree mode with default stable interfaces",
    ),
    "test-internals": FuzzProfile(
        name="test-internals",
        engine="ladybird",
        args=(
            *LADYBIRD_EXPERIMENTAL_ARGS,
            "--test-mode",
            "--expose-internals-object",
            "--allow-popups",
            "--enable-autoplay",
            "--tuple-file-origins",
        ),
        description="Test mode with internals object, popups, autoplay, and tuple file origins",
    ),
    "text-mode": FuzzProfile(
        name="text-mode",
        engine="ladybird",
        args=(
            "--headless=text",
            "--temporary-profile",
            "--disable-sandbox",
            "--force-cpu-painting",
            "--web-content-memory-limit",
            "512",
            "--expose-experimental-interfaces",
        ),
        description="Headless text dump mode",
    ),
    "mobile": FuzzProfile(
        name="mobile",
        engine="ladybird",
        args=(
            *LADYBIRD_EXPERIMENTAL_ARGS,
            "--window-width",
            "320",
            "--window-height",
            "480",
            "--disable-scrollbar-painting",
        ),
        description="Compact 320x480 viewport with scrollbar painting disabled",
    ),
    "no-cache-no-zygote": FuzzProfile(
        name="no-cache-no-zygote",
        engine="ladybird",
        args=(
            *LADYBIRD_EXPERIMENTAL_ARGS,
            "--disable-http-memory-cache",
            "--disable-http-disk-cache",
            "--disable-content-blocker",
            "--disable-zygote",
        ),
        description="Caches, content blocker, and zygote disabled",
    ),
    "zealous-gc": FuzzProfile(
        name="zealous-gc",
        engine="ladybird",
        args=(
            *LADYBIRD_EXPERIMENTAL_ARGS,
            "--collect-garbage-on-every-allocation",
        ),
        description="Collect garbage on every JS heap allocation",
        timeout_multiplier=2.0,
    ),
}

# Toggleable preferences/flags sampled by combinatorial --pref generation.
SERVO_COMBINATORIAL_PREFS: list[tuple[str, list[str]]] = [
    ("layout_css_anchor_positioning_enabled", ["true", "false"]),
    ("mathml_core_enabled", ["true", "false"]),
    ("layout_css_webkit_text_fill_color_enabled", ["true", "false"]),
    ("layout_style_sharing_cache_enabled", ["false", "true"]),
    ("layout_threads", ["1", "4"]),
    ("layout_parallelism_job_count_minimum", ["1", "4"]),
    ("layout_parallelism_job_size_minimum", ["1", "16"]),
    ("accessibility_enabled", ["true", "false"]),
    ("dom_adoptedstylesheet_enabled", ["true", "false"]),
    ("dom_web_animations_enabled", ["true", "false"]),
    ("dom_visual_viewport_enabled", ["true", "false"]),
    ("dom_servoparser_async_html_tokenizer_enabled", ["true", "false"]),
    ("dom_serviceworker_enabled", ["true", "false"]),
    ("dom_worklet_enabled", ["true", "false"]),
    ("dom_webrtc_enabled", ["true", "false"]),
    ("dom_canvas_capture_enabled", ["true", "false"]),
    ("dom_composition_event_enabled", ["true", "false"]),
    ("container_timing_enabled", ["true", "false"]),
    ("largest_contentful_paint_enabled", ["true", "false"]),
    ("viewport_meta_enabled", ["true", "false"]),
    ("dom_touch_events_legacy_apis_enabled", ["true", "false"]),
    ("dom_parallel_css_parsing_enabled", ["false", "true"]),
]

LADYBIRD_COMBINATORIAL_FLAGS: list[list[str]] = [
    ["--expose-experimental-interfaces"],
    ["--expose-internals-object"],
    ["--test-mode"],
    ["--allow-popups"],
    ["--enable-autoplay"],
    ["--tuple-file-origins"],
    ["--disable-http-memory-cache"],
    ["--disable-http-disk-cache"],
    ["--disable-content-blocker"],
    ["--disable-scrollbar-painting"],
    ["--disable-zygote"],
    ["--window-width", "320", "--window-height", "480"],
]


def normalize_engine(engine: Optional[str]) -> str:
    val = (engine or "servo").strip().lower()
    if val not in SUPPORTED_ENGINES:
        raise ValueError(f"Unsupported engine: {engine!r} (expected one of {', '.join(SUPPORTED_ENGINES)})")
    return val


def get_profiles(engine: str = "servo") -> dict[str, FuzzProfile]:
    eng = normalize_engine(engine)
    return SERVO_PROFILES if eng == "servo" else LADYBIRD_PROFILES


def default_args_for_engine(engine: str = "servo") -> list[str]:
    return list(get_profiles(engine)["default"].args)


def default_binary_for_engine(engine: str = "servo") -> str:
    eng = normalize_engine(engine)
    return "./ladybird/ladybird" if eng == "ladybird" else "./servo/servoshell"


def default_signatures_for_engine(engine: str = "servo") -> str:
    eng = normalize_engine(engine)
    return "signatures/ladybird-crash.json" if eng == "ladybird" else "signatures/rust-panic.json"


def default_history_for_engine(engine: str = "servo") -> str:
    eng = normalize_engine(engine)
    return "signatures/ladybird-fixed-history.json" if eng == "ladybird" else "signatures/fixed-history.json"


def default_upstream_repo_for_engine(engine: str = "servo") -> str:
    eng = normalize_engine(engine)
    return "LadybirdBrowser/ladybird" if eng == "ladybird" else "servo/servo"


def format_pref_args(engine: str, prefs: list[str]) -> list[str]:
    """Convert `--pref` specifications into engine-specific CLI arguments.

    For Servo:
      `key=val` -> `--pref=key=val`, `key` -> `--pref=key=true`.
    For Ladybird:
      - `flag` or `flag=true` where `flag` starts with `--` -> passed through
      - `feature:name=true` -> `--force-enable-features=name`
      - `feature:name=false` -> `--disable-features=name`
      - `key=true` -> `--key` (with underscores normalized to dashes)
      - `key=false` -> `--disable-features=key` if not a CLI flag
      - `key=val` -> `--key=val` (with underscores normalized to dashes)
    """
    eng = normalize_engine(engine)
    out: list[str] = []
    for raw in prefs:
        item = raw.strip()
        if not item:
            continue
        if eng == "servo":
            if item.startswith("--pref"):
                out.append(item)
            elif "=" in item:
                out.append(f"--pref={item}")
            else:
                out.append(f"--pref={item}=true")
        else:
            if item.startswith("-"):
                out.append(item)
            elif item.startswith("feature:"):
                feat_spec = item[len("feature:"):]
                feat_name, _, feat_val = feat_spec.partition("=")
                if feat_val.strip().lower() in ("false", "0", "off"):
                    out.append(f"--disable-features={feat_name.strip()}")
                else:
                    out.append(f"--force-enable-features={feat_name.strip()}")
            elif "=" in item:
                key, val = item.split("=", 1)
                flag = key.strip().replace("_", "-")
                val_low = val.strip().lower()
                if val_low in ("true", "1", "on"):
                    out.append(f"--{flag}")
                elif val_low in ("false", "0", "off"):
                    out.append(f"--disable-features={key.strip()}")
                else:
                    out.extend([f"--{flag}", val.strip()])
            else:
                out.append(f"--{item.replace('_', '-')}")
    return out


def generate_pref_combinations(
    engine: str = "servo",
    count: int = 4,
    seed: Optional[int] = None,
    prefs_per_combo: int = 4,
) -> list[FuzzProfile]:
    """Generate deterministic or randomized combinatorial --pref profiles."""
    eng = normalize_engine(engine)
    rng = random.Random(seed)
    profiles: list[FuzzProfile] = []

    if eng == "servo":
        pool = list(SERVO_COMBINATORIAL_PREFS)
        for idx in range(max(1, count)):
            k = min(max(1, prefs_per_combo), len(pool))
            chosen = rng.sample(pool, k)
            # First combo bias: enable experimental base on odd, mix with stable on some combos
            base = list(SERVO_EXPERIMENTAL_ARGS if idx % 3 != 2 else SERVO_BASE_ARGS)
            pref_args: list[str] = []
            for key, values in chosen:
                val = values[0] if rng.random() < 0.75 else rng.choice(values)
                pref_args.append(f"--pref={key}={val}")
                if key == "accessibility_enabled" and val == "true":
                    pref_args.append("--pref=expensive_accessibility_test_assertions_enabled=true")
            profiles.append(
                FuzzProfile(
                    name=f"pref-combo-{idx + 1}",
                    engine="servo",
                    args=tuple(base + pref_args),
                    description=f"Combinatorial Servo pref sample #{idx + 1}",
                )
            )
    else:
        pool = list(LADYBIRD_COMBINATORIAL_FLAGS)
        for idx in range(max(1, count)):
            k = min(max(1, prefs_per_combo), len(pool))
            chosen = rng.sample(pool, k)
            args = list(LADYBIRD_BASE_ARGS)
            for flag_group in chosen:
                args.extend(flag_group)
            profiles.append(
                FuzzProfile(
                    name=f"pref-combo-{idx + 1}",
                    engine="ladybird",
                    args=tuple(args),
                    description=f"Combinatorial Ladybird flag sample #{idx + 1}",
                )
            )

    return profiles


def resolve_profiles(
    engine: str = "servo",
    profile_spec: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
    prefs: Optional[list[str]] = None,
    pref_combos: int = 0,
    seed: Optional[int] = None,
) -> list[FuzzProfile]:
    """Resolve a profile specification (e.g. 'default', 'all', 'a,b', 'random:4') into FuzzProfiles."""
    eng = normalize_engine(engine)
    registry = get_profiles(eng)
    selected: list[FuzzProfile] = []

    spec = (profile_spec or "default").strip()
    for token in [t.strip() for t in spec.split(",") if t.strip()]:
        low = token.lower()
        if low == "all":
            selected.extend(registry.values())
        elif low.startswith("random:") or low.startswith("combo:"):
            _, _, num_str = token.partition(":")
            n = int(num_str) if num_str.isdigit() else 4
            selected.extend(generate_pref_combinations(eng, count=n, seed=seed))
        elif token in registry:
            selected.append(registry[token])
        else:
            available = ", ".join(sorted(registry.keys()))
            raise ValueError(f"Unknown {eng} profile {token!r}. Available: {available}, all, random:N")

    if pref_combos > 0:
        selected.extend(generate_pref_combinations(eng, count=pref_combos, seed=seed))

    if not selected:
        selected = [registry["default"]]

    extra = list(extra_args or []) + format_pref_args(eng, list(prefs or []))
    if not extra:
        return selected

    return [
        FuzzProfile(
            name=p.name,
            engine=p.engine,
            args=tuple(list(p.args) + extra),
            description=p.description,
            timeout_multiplier=p.timeout_multiplier,
        )
        for p in selected
    ]
