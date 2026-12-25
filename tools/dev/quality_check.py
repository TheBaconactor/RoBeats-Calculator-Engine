"""Cross-platform local/CI quality check: bytecode compile, Ruff, Pyright, and pytest."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run(label: str, cmd: list[str]) -> None:
    print(f"\n== {label} ==", flush=True)
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        raise SystemExit(f"{label} failed with exit code {result.returncode}")


def _pyright_cmd() -> list[str]:
    if shutil.which("pyright"):
        return ["pyright", "--pythonpath", sys.executable]
    check = subprocess.run([sys.executable, "-m", "pyright", "--version"], capture_output=True)
    if check.returncode == 0:
        return [sys.executable, "-m", "pyright"]
    if shutil.which("npx"):
        return ["npx", "--yes", "pyright@1.1.408", "--pythonpath", sys.executable]
    raise SystemExit("pyright not found (install pyright==1.1.408 or ensure npx is on PATH)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fix", action="store_true", help="Apply ruff autofixes")
    parser.add_argument("--ci", action="store_true", help="Run full CPU-only test suite (not gpu)")
    parser.add_argument("--full", action="store_true", help="Run full test suite including GPU tests")
    parser.add_argument("--skip-pyright", action="store_true", help="Skip Pyright type check")
    args = parser.parse_args()

    _run(
        "compileall",
        [sys.executable, "-m", "compileall", "-q", "gear_optimizer", "general_meta", "tools", "tests", "main.py"],
    )
    ruff_cmd = [sys.executable, "-m", "ruff", "check", "."]
    if args.fix:
        ruff_cmd.append("--fix")
    _run("ruff check", ruff_cmd)

    if not args.skip_pyright:
        _run("pyright", _pyright_cmd())

    if args.full:
        _run("pytest (full)", [sys.executable, "-m", "pytest", "tests/", "-q", "--tb=short"])
    elif args.ci:
        _run("pytest (CPU)", [sys.executable, "-m", "pytest", "-m", "not gpu", "tests/", "-q", "--tb=short"])
    else:
        _run(
            "pytest (quick)",
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/test_repo_guardrails.py",
                "tests/test_import_cycles.py",
                "tests/test_pipeline_canonical.py",
                "tests/test_pipeline_solve.py",
                "tests/test_gpu_executor.py",
                "-q",
                "--tb=short",
            ],
        )

    print("\nOK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
