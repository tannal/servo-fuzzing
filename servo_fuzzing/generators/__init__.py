"""Data-driven DOM testcase generators (domato, freedom, minerva)."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

_SPECS: dict[str, dict[str, object]] = {
    "domato": {
        "repo_url": "https://github.com/googleprojectzero/domato.git",
        "script": "generator.py",
        "argv": lambda script, out, n: [sys.executable, str(script), "-o", str(out), "-n", str(n)],
    },
    "freedom": {
        "repo_url": "https://github.com/sslab-gatech/freedom.git",
        "script": "main.py",
        "argv": lambda script, out, n: [sys.executable, str(script), "-i", "1", "-m", "generate", "-n", str(n), "-o", str(out)],
    },
    "minerva": {
        "repo_url": "https://github.com/ChijinZ/Minerva.git",
        "script": "generator.py",
        "argv": lambda script, out, n: [sys.executable, str(script), "--output_dir", str(out), "--no_of_files", str(n)],
    },
}


class BaseGenerator:
    """Data-driven wrapper around a single DOM fuzzing generator."""

    def __init__(
        self,
        name: str,
        repo_url: Optional[str] = None,
        local_path: Optional[Path] = None,
        mem_dep_json_path: Optional[Path] = None,
    ):
        spec = _SPECS.get(name, {})
        self.name = name
        self.repo_url = repo_url or str(spec.get("repo_url", ""))
        self.mem_dep_json_path = mem_dep_json_path
        repo_root = Path(__file__).resolve().parent.parent.parent
        if local_path is not None:
            self.local_path = Path(local_path).resolve()
        else:
            candidates = (repo_root / "generators" / name, repo_root / name, Path.cwd() / "generators" / name)
            self.local_path = next((c.resolve() for c in candidates if c.is_dir()), repo_root / "generators" / name)

    @property
    def is_installed(self) -> bool:
        return self.local_path.is_dir()

    def clone(self, target_dir: Optional[Path] = None) -> bool:
        dest = Path(target_dir).resolve() if target_dir else self.local_path
        if dest.is_dir() and any(dest.iterdir()):
            return True
        dest.parent.mkdir(parents=True, exist_ok=True)
        print(f"Cloning {self.name} from {self.repo_url} into {dest}...")
        try:
            subprocess.run(["git", "clone", "--depth", "1", self.repo_url, str(dest)], check=True)
            self.local_path = dest
            return True
        except Exception as exc:
            print(f"Warning: Failed to clone {self.name}: {exc}")
            return False

    def generate(self, output_dir: Path, count: int = 100) -> list[Path]:
        spec = _SPECS[self.name]
        output_dir = Path(output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        script = (self.local_path / str(spec["script"])).resolve()
        if not script.exists():
            raise FileNotFoundError(f"{self.name} script not found at {script}")

        env = os.environ.copy()
        if self.name == "minerva":
            mem_dep = Path(self.mem_dep_json_path).resolve() if self.mem_dep_json_path else (self.local_path / "mod_ref_helper" / "mem_dep.json")
            if mem_dep.exists():
                env["MEM_DEP_JSON_PATH"] = str(mem_dep)

        cmd = spec["argv"](script, output_dir, count)  # type: ignore[operator]
        try:
            subprocess.run(cmd, check=True, cwd=str(self.local_path), env=env, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or str(exc)).strip()
            if "No module named 'cffi'" in err:
                print("Error: Minerva requires 'cffi' (pip install cffi)")
            raise
        return sorted(output_dir.glob("*.html"))


class GeneratorManager:
    def __init__(
        self,
        generators_dir: Optional[Path] = None,
        domato_path: Optional[Path] = None,
        freedom_path: Optional[Path] = None,
        minerva_path: Optional[Path] = None,
        minerva_mem_dep: Optional[Path] = None,
    ):
        base = generators_dir or (Path(__file__).resolve().parent.parent.parent / "generators")
        self.domato = BaseGenerator("domato", local_path=domato_path or (base / "domato"))
        self.freedom = BaseGenerator("freedom", local_path=freedom_path or (base / "freedom"))
        self.minerva = BaseGenerator("minerva", local_path=minerva_path or (base / "minerva"), mem_dep_json_path=minerva_mem_dep)
        self.generators: dict[str, BaseGenerator] = {
            "domato": self.domato,
            "freedom": self.freedom,
            "minerva": self.minerva,
        }

    def clone_all(self) -> dict[str, bool]:
        return {name: (True if gen.is_installed else gen.clone()) for name, gen in self.generators.items()}

    def get_status(self) -> dict[str, dict[str, str | bool]]:
        return {
            name: {"installed": gen.is_installed, "path": str(gen.local_path), "repo_url": gen.repo_url}
            for name, gen in self.generators.items()
        }

    def generate_all(
        self,
        output_dir: Path,
        count_per_generator: int = 100,
        auto_clone: bool = False,
        max_workers: Optional[int] = None,
    ) -> dict[str, list[Path]]:
        output_dir = Path(output_dir).resolve()
        if auto_clone:
            self.clone_all()
        active = [(name, gen, output_dir / name) for name, gen in self.generators.items() if gen.is_installed]
        if not active:
            return {}
        workers = len(active) if not max_workers or max_workers <= 0 else min(len(active), max_workers)

        def _run_one(name: str, gen: BaseGenerator, gen_out: Path) -> tuple[str, list[Path], float]:
            print(f"Running {name} to generate {count_per_generator} testcases in {gen_out}...", flush=True)
            t0 = time.perf_counter()
            return name, gen.generate(output_dir=gen_out, count=count_per_generator), time.perf_counter() - t0

        collected: dict[str, list[Path]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_one, name, gen, gen_out): name for name, gen, gen_out in active}
            for fut in as_completed(futs):
                name = futs[fut]
                try:
                    _, cases, elapsed = fut.result()
                    collected[name] = cases
                    print(f"Generated {len(cases)} testcases for {name} in {elapsed:.2f}s.", flush=True)
                except Exception as exc:
                    print(f"Error running generator '{name}': {exc}", flush=True)
        return {name: collected[name] for name, _, _ in active if name in collected}


__all__ = ["BaseGenerator", "GeneratorManager"]
