"""Engine specifications, fuzzing profiles, and --pref combinatorial sampling.

Invariant: all engine-specific defaults (binary, signatures, history, upstream repo,
CLI profiles) live in `ENGINES` so callers never branch on `engine == "ladybird"`.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Optional

SUPPORTED_ENGINES = ("servo", "ladybird")

SERVO_BASE = ("-xfz", "--temporary-storage", "--pref=network_connection_timeout=1")
SERVO_EXP = (*SERVO_BASE, "--enable-experimental-web-platform-features")

LADYBIRD_BASE = (
    "--headless=layout-tree",
    "--temporary-profile",
    "--disable-sandbox",
    "--force-cpu-painting",
    "--web-content-memory-limit",
    "2048",
)
LADYBIRD_EXP = (*LADYBIRD_BASE, "--expose-experimental-interfaces")


@dataclass(frozen=True)
class FuzzProfile:
    name: str
    engine: str
    args: tuple[str, ...]
    description: str = ""
    timeout_multiplier: float = 1.0


def _p(name: str, engine: str, args: tuple[str, ...], desc: str, mult: float = 1.0) -> FuzzProfile:
    return FuzzProfile(name=name, engine=engine, args=args, description=desc, timeout_multiplier=mult)


SERVO_PROFILES: dict[str, FuzzProfile] = {
    p.name: p
    for p in (
        _p("default", "servo", SERVO_EXP, "Experimental features + isolated storage"),
        _p("stable", "servo", SERVO_BASE, "Default/stable prefs without experimental"),
        _p(
            "layout-unstable",
            "servo",
            (
                *SERVO_EXP,
                "--pref=layout_css_anchor_positioning_enabled=true",
                "--pref=mathml_core_enabled=true",
                "--pref=layout_css_webkit_text_fill_color_enabled=true",
                "--pref=layout_style_sharing_cache_enabled=false",
            ),
            "Unstable CSS/Layout (anchor positioning, MathML, uncached style sharing)",
        ),
        _p(
            "parallel-layout",
            "servo",
            (
                *SERVO_EXP,
                "--pref=layout_threads=4",
                "--pref=layout_parallelism_job_count_minimum=1",
                "--pref=layout_parallelism_job_size_minimum=1",
                "--pref=layout_css_anchor_positioning_enabled=true",
                "--pref=mathml_core_enabled=true",
            ),
            "Aggressive parallel layout on small DOM subtrees",
        ),
        _p(
            "accessibility",
            "servo",
            (
                *SERVO_EXP,
                "--pref=accessibility_enabled=true",
                "--pref=expensive_accessibility_test_assertions_enabled=true",
            ),
            "Accessibility tree + expensive integrity assertions",
        ),
        _p(
            "dom-unstable",
            "servo",
            (
                *SERVO_EXP,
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
            "Unstable DOM & Web APIs outside experimental",
        ),
        _p("multiprocess", "servo", (*SERVO_EXP, "-M", "-I"), "Multiprocess + forced IPC", 1.5),
        _p(
            "mobile-touch",
            "servo",
            (
                *SERVO_EXP,
                "--window-size=320x480",
                "--device-pixel-ratio=2.0",
                "--simulate-touch-events",
                "--pref=viewport_meta_enabled=true",
                "--pref=dom_touch_events_legacy_apis_enabled=true",
            ),
            "Mobile viewport, 2x DPR, touch simulation",
        ),
        _p("zealous-gc", "servo", (*SERVO_EXP, "--zealous-gc"), "SpiderMonkey zealous GC", 2.0),
        _p(
            "hardening",
            "servo",
            (*SERVO_EXP, "--random-pipeline-closure-probability=0.25", "--random-pipeline-closure-seed=42"),
            "Constellation random pipeline closure",
        ),
    )
}

LADYBIRD_PROFILES: dict[str, FuzzProfile] = {
    p.name: p
    for p in (
        _p("default", "ladybird", LADYBIRD_EXP, "Headless layout-tree + experimental IDL"),
        _p("stable", "ladybird", LADYBIRD_BASE, "Headless layout-tree + stable IDL"),
        _p(
            "test-internals",
            "ladybird",
            (*LADYBIRD_EXP, "--test-mode", "--expose-internals-object", "--allow-popups", "--enable-autoplay", "--tuple-file-origins"),
            "Test mode + internals object + popups + autoplay",
        ),
        _p("text-mode", "ladybird", ("--headless=text", *LADYBIRD_EXP[1:]), "Headless text dump"),
        _p("mobile", "ladybird", (*LADYBIRD_EXP, "--window-width", "320", "--window-height", "480", "--disable-scrollbar-painting"), "Compact 320x480 viewport"),
        _p(
            "no-cache-no-zygote",
            "ladybird",
            (*LADYBIRD_EXP, "--disable-http-memory-cache", "--disable-http-disk-cache", "--disable-content-blocker", "--disable-zygote"),
            "Caches, blocker, and zygote disabled",
        ),
        _p("zealous-gc", "ladybird", (*LADYBIRD_EXP, "--collect-garbage-on-every-allocation"), "GC on every allocation", 4.0),
    )
}

ENGINES: dict[str, dict[str, object]] = {
    "servo": {
        "binary": "./servo/servoshell",
        "signatures": "signatures/rust-panic.json",
        "history": "signatures/fixed-history.json",
        "upstream_repo": "servo/servo",
        "profiles": SERVO_PROFILES,
    },
    "ladybird": {
        "binary": "./ladybird/ladybird",
        "signatures": "signatures/ladybird-crash.json",
        "history": "signatures/ladybird-fixed-history.json",
        "upstream_repo": "LadybirdBrowser/ladybird",
        "profiles": LADYBIRD_PROFILES,
    },
}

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
    if val not in ENGINES:
        raise ValueError(f"Unsupported engine: {engine!r} (expected {', '.join(SUPPORTED_ENGINES)})")
    return val


def get_profiles(engine: str = "servo") -> dict[str, FuzzProfile]:
    return ENGINES[normalize_engine(engine)]["profiles"]  # type: ignore[return-value]


def default_args_for_engine(engine: str = "servo") -> list[str]:
    return list(get_profiles(engine)["default"].args)


def default_binary_for_engine(engine: str = "servo") -> str:
    return str(ENGINES[normalize_engine(engine)]["binary"])


def default_signatures_for_engine(engine: str = "servo") -> str:
    return str(ENGINES[normalize_engine(engine)]["signatures"])


def default_history_for_engine(engine: str = "servo") -> str:
    return str(ENGINES[normalize_engine(engine)]["history"])


def default_upstream_repo_for_engine(engine: str = "servo") -> str:
    return str(ENGINES[normalize_engine(engine)]["upstream_repo"])


def format_pref_args(engine: str, prefs: list[str]) -> list[str]:
    """Convert `--pref` specs into engine-specific CLI args."""
    eng = normalize_engine(engine)
    out: list[str] = []
    for item in (p.strip() for p in prefs if p and p.strip()):
        if eng == "servo":
            out.append(item if item.startswith("--pref") else (f"--pref={item}" if "=" in item else f"--pref={item}=true"))
        elif item.startswith("-"):
            out.append(item)
        elif item.startswith("feature:"):
            name, _, val = item[8:].partition("=")
            flag = "--disable-features" if val.strip().lower() in ("false", "0", "off") else "--force-enable-features"
            out.append(f"{flag}={name.strip()}")
        elif "=" in item:
            key, val = item.split("=", 1)
            vlow = val.strip().lower()
            if vlow in ("true", "1", "on"):
                out.append(f"--{key.strip().replace('_', '-')}")
            elif vlow in ("false", "0", "off"):
                out.append(f"--disable-features={key.strip()}")
            else:
                out.extend([f"--{key.strip().replace('_', '-')}", val.strip()])
        else:
            out.append(f"--{item.replace('_', '-')}")
    return out


def generate_pref_combinations(
    engine: str = "servo",
    count: int = 4,
    seed: Optional[int] = None,
    prefs_per_combo: int = 4,
) -> list[FuzzProfile]:
    eng = normalize_engine(engine)
    rng = random.Random(seed)
    out: list[FuzzProfile] = []
    if eng == "servo":
        for idx in range(max(1, count)):
            chosen = rng.sample(SERVO_COMBINATORIAL_PREFS, min(max(1, prefs_per_combo), len(SERVO_COMBINATORIAL_PREFS)))
            args = list(SERVO_EXP if idx % 3 != 2 else SERVO_BASE)
            for key, vals in chosen:
                val = vals[0] if rng.random() < 0.75 else rng.choice(vals)
                args.append(f"--pref={key}={val}")
                if key == "accessibility_enabled" and val == "true":
                    args.append("--pref=expensive_accessibility_test_assertions_enabled=true")
            out.append(_p(f"pref-combo-{idx + 1}", "servo", tuple(args), f"Random pref combo #{idx + 1}"))
    else:
        for idx in range(max(1, count)):
            chosen = rng.sample(LADYBIRD_COMBINATORIAL_FLAGS, min(max(1, prefs_per_combo), len(LADYBIRD_COMBINATORIAL_FLAGS)))
            args = list(LADYBIRD_BASE)
            for grp in chosen:
                args.extend(grp)
            out.append(_p(f"pref-combo-{idx + 1}", "ladybird", tuple(args), f"Random flag combo #{idx + 1}"))
    return out


def resolve_profiles(
    engine: str = "servo",
    profile_spec: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
    prefs: Optional[list[str]] = None,
    pref_combos: int = 0,
    seed: Optional[int] = None,
) -> list[FuzzProfile]:
    eng = normalize_engine(engine)
    registry = get_profiles(eng)
    selected: list[FuzzProfile] = []

    for token in [t.strip() for t in (profile_spec or "default").split(",") if t.strip()]:
        low = token.lower()
        if low == "all":
            selected.extend(registry.values())
        elif low.startswith(("random:", "combo:")):
            _, _, n_str = token.partition(":")
            selected.extend(generate_pref_combinations(eng, count=int(n_str) if n_str.isdigit() else 4, seed=seed))
        elif token in registry:
            selected.append(registry[token])
        else:
            raise ValueError(f"Unknown {eng} profile {token!r}. Available: {', '.join(sorted(registry))}, all, random:N")

    if pref_combos > 0:
        selected.extend(generate_pref_combinations(eng, count=pref_combos, seed=seed))
    if not selected:
        selected = [registry["default"]]

    extra = list(extra_args or []) + format_pref_args(eng, list(prefs or []))
    return [FuzzProfile(p.name, p.engine, (*p.args, *extra), p.description, p.timeout_multiplier) for p in selected] if extra else selected
