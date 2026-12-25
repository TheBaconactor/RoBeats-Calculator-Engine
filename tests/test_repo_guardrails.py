"""
Repo guardrails.

These tests exist to prevent removed GPU paths from quietly reappearing and to keep
production scoring code importing through the intended public GPU modules.

Rationale:
- Removed GPU APIs (old batch gem solver) were expensive (host transfers + VRAM) and
  easy to accidentally re-wire back into production.
- The CPU layers (frontiers, traces, scoring, the store) work without Taichi: only the GPU execution paths load it.
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKIP_DIR_PARTS = {".git", ".venv", ".calc", "bin", "node_modules", "venv"}
_GITHUB_MATH_TEXT_UNDERSCORE = re.compile(r"\\text\{[^}]*_[^}]*\}")
_SENSITIVE_PLAYER_EXPORT_KEY = re.compile(
    r'"(?:localPlayerId|playerId|playerName)"\s*:'
)
_MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_REPOSITORY_PATH_LITERAL = re.compile(
    r"`((?:gear_optimizer|general_meta|tools|scripts|tests|docs)/[^`\s]+)`"
)
_MAINTAINED_DOCS = (
    "README.md",
    "Data/README.md",
    ".github/CONTRIBUTING.md",
    ".github/GOVERNANCE.md",
    ".github/SECURITY.md",
    ".github/SUPPORT.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "docs/README.md",
    "docs/ARCHITECTURE.md",
    "docs/DATABASE_SCHEMA.md",
    "docs/ENGINEERING_PRINCIPLES.md",
    "docs/MAINTENANCE_PLAYBOOK.md",
    "docs/NAVIGATION.md",
    "docs/math/FEVER_TIMELINE_MATH.md",
    "docs/math/EXACT_LOADOUT_SEARCH.md",
    "docs/math/FORMULA_REFERENCE.md",
    "docs/math/ON_DEMAND_TEAM_BUFF_TIER_SCORING.md",
    "docs/math/TIMING_ENVELOPE_EXACT_FRONTIER.md",
    "tools/verify/reference_oracle/README.md",
)


def test_github_math_text_labels_do_not_use_underscores() -> None:
    offenders: list[str] = []
    for path in sorted(_REPO_ROOT.rglob("*.md")):
        if any(part in _SKIP_DIR_PARTS for part in path.relative_to(_REPO_ROOT).parts):
            continue
        for line_number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(),
            start=1,
        ):
            if _GITHUB_MATH_TEXT_UNDERSCORE.search(line):
                rel = path.relative_to(_REPO_ROOT)
                offenders.append(f"{rel}:{line_number}")

    assert not offenders, (
        "GitHub strips Markdown underscore escapes inside LaTeX "
        r"\text{...} labels; use spaces in displayed labels instead:"
        "\n" + "\n".join(offenders)
    )


def test_repository_does_not_contain_player_identity_exports() -> None:
    offenders: list[str] = []
    for path in sorted(_REPO_ROOT.rglob("*.json")):
        if any(part in _SKIP_DIR_PARTS for part in path.relative_to(_REPO_ROOT).parts):
            continue
        if _SENSITIVE_PLAYER_EXPORT_KEY.search(
            path.read_text(encoding="utf-8", errors="ignore")
        ):
            offenders.append(str(path.relative_to(_REPO_ROOT)))

    assert not offenders, (
        "Player-identity exports must stay outside the repository:\n"
        + "\n".join(offenders)
    )


def _github_heading_slug(heading: str) -> str:
    text = re.sub(r"<[^>]+>", "", heading)
    text = re.sub(r"[`*_~]", "", text).strip().lower()
    text = re.sub(r"[^a-z0-9 _-]", "", text)
    return re.sub(r"\s+", "-", text)


def _heading_slugs(path: Path) -> set[str]:
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
        if not match:
            continue
        base = _github_heading_slug(match.group(1))
        occurrence = counts.get(base, 0)
        counts[base] = occurrence + 1
        slugs.add(base if occurrence == 0 else f"{base}-{occurrence}")
    return slugs


def test_repository_document_links_resolve() -> None:
    offenders: list[str] = []
    for relative_path in _MAINTAINED_DOCS:
        assert (_REPO_ROOT / relative_path).is_file(), (
            f"Maintained document is missing: {relative_path}"
        )

    for source in sorted(_REPO_ROOT.rglob("*.md")):
        if any(part in _SKIP_DIR_PARTS for part in source.relative_to(_REPO_ROOT).parts):
            continue
        relative_path = str(source.relative_to(_REPO_ROOT))
        text = source.read_text(encoding="utf-8")
        for match in _MARKDOWN_LINK.finditer(text):
            raw_target = match.group(1).strip().strip("<>")
            if not raw_target or raw_target.startswith(
                ("#", "http://", "https://", "mailto:")
            ):
                continue
            target_text, _, fragment = raw_target.partition("#")
            target = (source.parent / unquote(target_text)).resolve()
            try:
                target.relative_to(_REPO_ROOT)
            except ValueError:
                offenders.append(f"{relative_path}: link escapes repository: {raw_target}")
                continue
            if not target.exists():
                offenders.append(f"{relative_path}: missing target: {raw_target}")
                continue
            if fragment and target.is_file() and target.suffix.lower() == ".md":
                decoded_fragment = unquote(fragment).lower()
                if decoded_fragment not in _heading_slugs(target):
                    offenders.append(
                        f"{relative_path}: missing heading #{fragment} in "
                        f"{target.relative_to(_REPO_ROOT)}"
                    )

    assert not offenders, "Repository documentation has broken links:\n" + "\n".join(
        offenders
    )


def test_maintained_document_code_paths_resolve() -> None:
    offenders: list[str] = []
    for relative_path in _MAINTAINED_DOCS:
        text = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")
        for match in _REPOSITORY_PATH_LITERAL.finditer(text):
            raw_target = match.group(1)
            target_text = raw_target.split("::", 1)[0].rstrip(".,;:)")
            if any(char in target_text for char in "*{}<>"):
                continue
            if not (_REPO_ROOT / target_text).exists():
                offenders.append(f"{relative_path}: missing code path: {raw_target}")

    assert not offenders, "Maintained documentation has stale code paths:\n" + "\n".join(
        offenders
    )


def test_maintained_documentation_does_not_reference_retired_surfaces() -> None:
    retired = (
        "gear_optimizer/solver/genetic.py",
        "gear_optimizer/data/database.py",
        "gear_optimizer.data.db_manager",
        "EvolutionDbManager",
        "native_inflight_stages.py",
        "gpu_profiler.py",
        "force_greats/bellman_fixed.py",
        "bench_gpu_native_ga_eval.py",
        "METAFINDER_EVOLUTION_DB",
        "FEVER_FIX_PLAN.md",
        "implementation records",
    )
    offenders: list[str] = []
    for relative_path in _MAINTAINED_DOCS:
        text = (_REPO_ROOT / relative_path).read_text(
            encoding="utf-8",
            errors="ignore",
        )
        hits = [token for token in retired if token in text]
        if hits:
            offenders.append(f"{relative_path}: {', '.join(hits)}")

    assert not offenders, (
        "Maintained documentation references retired code or policy surfaces:\n"
        + "\n".join(offenders)
    )


def test_the_section_kernels_name_the_producer_kernels_they_compile_in() -> None:
    """Numba's cache does not follow calls into another file: an edit to the producer has to change section_kernels.py,
    or the cached section kernels keep running the old producer code."""
    from gear_optimizer.trace import section_kernels

    from gear_optimizer.frontier.cache import FRONTIER_PRODUCER_SOURCES
    source = b"".join(p.read_bytes().replace(b"\r\n", b"\n") for p in FRONTIER_PRODUCER_SOURCES
                      if p.name.startswith("producer_"))
    assert section_kernels._PRODUCER_KERNELS_SHA256 == hashlib.sha256(source).hexdigest()


def test_the_cpu_layers_never_load_taichi() -> None:
    imports = "import gear_optimizer.trace.note_graph, gear_optimizer.frontier.timeline_cache, gear_optimizer.store.db"
    tiers = "import gear_optimizer.pipeline.team_buff_tiers, gear_optimizer.solver.scoring.exact_rescore"
    code = f"{imports}; {tiers}; import sys; assert 'taichi' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], cwd=_REPO_ROOT, check=True)


def test_runtime_numba_modules_route_through_jit_setup() -> None:
    """Every non-producer module using Numba must import jit_setup before numba so NUMBA_CACHE_DIR is active."""
    producer_exempt = {
        Path("gear_optimizer/frontier/producer_activation.py"),
        Path("gear_optimizer/frontier/producer_region.py"),
        Path("gear_optimizer/frontier/producer_cone.py"),
        Path("gear_optimizer/frontier/producer_body.py"),
        Path("gear_optimizer/frontier/producer_state.py"),
        Path("gear_optimizer/frontier/producer_dp.py"),
        Path("gear_optimizer/frontier/producer_precompute.py"),
        Path("gear_optimizer/frontier/producer_reducer.py"),
    }
    jit_setup_path = Path("gear_optimizer/core/jit_setup.py")
    offenders: list[str] = []
    for path in sorted((_REPO_ROOT / "gear_optimizer").rglob("*.py")):
        rel = path.relative_to(_REPO_ROOT)
        if rel in producer_exempt or rel == jit_setup_path:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
        saw_jit_setup = False
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("jit_setup"):
                saw_jit_setup = True
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("numba"):
                if node.module == "numba" or not saw_jit_setup:
                    offenders.append(f"{rel}: imports from {node.module} before or instead of jit_setup")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "numba" and not saw_jit_setup:
                        offenders.append(f"{rel}: imports numba before gear_optimizer.core.jit_setup")
    assert not offenders, "Numba cache isolation bypassed:\n" + "\n".join(offenders)


def _imports(path: Path, tree: ast.Module):
    """Resolve relative and deferred imports, including from package import module."""
    from importlib.util import resolve_name

    package = ".".join(path.parent.relative_to(_REPO_ROOT).parts)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            yield from (f"{base}.{alias.name}" for alias in node.names)


def test_runtime_dependencies_flow_to_lower_layers():
    levels = (
        {"settings", "rules", "app_stop_control"},
        {"gamedata"},
        {"chart", "stats", "data", "ui"},
        {"core"},
        {"score"},
        {"domain"},
        {"frontier"},
        {"store", "solver"},
        {"trace", "gpu"},
        {"pipeline", "reverse"},
        {"app"},
        {"cli"},
        {"service"},
        {"robeatsmeta_service"},
    )
    layer = {package: i for i, packages in enumerate(levels) for package in packages}
    violations = []
    root = _REPO_ROOT / "gear_optimizer"
    for path in root.rglob("*.py"):
        owner = path.relative_to(root).with_suffix("").parts[0]
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for target in _imports(path, tree):
            parts = target.split(".")
            dep = parts[1] if parts[0] == "gear_optimizer" and len(parts) > 1 else None
            if dep in layer and dep != owner and layer[dep] >= layer[owner]:
                violations.append(f"{path.name} imports {target}")
            if owner != "gpu" and (parts[0] == "taichi" or parts[:3] == ["gear_optimizer", "gpu", "runtime"]):
                violations.append(f"{path.name} bypasses the GPU API with {target}")
            if owner != "store" and parts[0] == "sqlite3":
                violations.append(f"{path.name} imports {target} outside store")
            if owner != "settings" and target in ("os.environ", "os.getenv"):
                violations.append(f"{path.name} imports {target} outside settings")
        if owner != "settings":
            os_names = {alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
                        for alias in node.names if alias.name == "os"}
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                        and node.value.id in os_names and node.attr in ("environ", "getenv")):
                    violations.append(f"{path.name}:{node.lineno} accesses os.{node.attr} outside settings")
    assert not violations, "\n".join(violations)


def test_all_taichi_kernel_sources_participate_in_offline_cache_key():
    from gear_optimizer.gpu import runtime

    gpu = _REPO_ROOT / "gear_optimizer" / "gpu"
    expected = {
        p.resolve()
        for p in gpu.rglob("*.py")
        if any(tok in p.read_text(encoding="utf-8") for tok in ("@ti.kernel", "@ti.func", "ti.types.struct"))
    }
    assert expected and (gpu / "reverse_loadouts.py").resolve() in expected
    all_sources = set(runtime._kernel_source_paths("all"))
    solver_sources = set(runtime._kernel_source_paths("solver"))
    reverse_sources = set(runtime._kernel_source_paths("reverse"))
    assert expected <= all_sources
    # Pure-Python host orchestration modules must NOT invalidate compiled Taichi kernels.
    for host_only in ("batches.py", "exact_search.py", "executor.py", "fg_scoring.py", "runtime.py"):
        assert (gpu / host_only).resolve() not in all_sources
    # Solver and reverse profiles must remain decoupled.
    assert (gpu / "reverse_lines.py").resolve() not in solver_sources
    assert (gpu / "pincer_kernels.py").resolve() not in reverse_sources
    assert runtime._get_offline_cache_dir("solver") != runtime._get_offline_cache_dir("reverse")
