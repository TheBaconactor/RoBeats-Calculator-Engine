"""The engine's proof gate: a fixed set of official charts through every surface a player or the website sees, each
output compared with a base tree's, and the solve's stages priced side by side.

  python tools/verify/gate.py record LABEL [--check-workers N]   this tree's outputs and costs, in <root>/runs/LABEL
  python tools/verify/gate.py compare BASE LABEL         what differs, what got slower; exit 1 on either
  python tools/verify/gate.py ab BASE_TREE [--rounds N]  records alternating between BASE_TREE and this tree, then compare

Surfaces: `main.py run` and the service's solve loop (the result rows), both frontier caches, the service's solve()
(warm, custom pool, uploaded chart), and what the website reads: loadout entries, TeamBuff tier replays, note graphs,
exact scores, the General Meta. A lossless change leaves every output identical, which needs no game oracle run; an
intended change fails here and goes through the game oracles and the owner's yes instead.

Trees share one frozen copy of the inputs and one frontier cache per cache version (the first run of a version builds
it, and a complete one must stay untouched), all under <root> (--root, default ~/engine-gate). A record runs the tree's
own copy of this file, so a commit that moves engine code moves the imports here with it. Nothing reads or writes
production: every process gets its own HOME, database and bin.

Speed: one solve pass in a fresh process, priced in wall time, CPU seconds of all its threads and instructions retired
(macOS). Instructions barely move with machine load, so they carry the speed verdict; GPU time shows only in the Base search
stage's wall time, so run `ab` for that.
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

import numpy as np

TREE = (
    Path(os.environ["GATE_TARGET_TREE"]).resolve()
    if os.environ.get("GATE_TARGET_TREE")
    else Path(__file__).resolve().parents[2]
)
sys.path.insert(0, str(TREE))

CHARTS = (
    "Easy/Back Out (Easy) by RiraN.txt",
    "Easy/LOVERS' OASIS (Easy) by dark cat.txt",  # one color, fewer notes than the combo ramp
    "Easy/Thorns (Easy) by Kawai Sprite.txt",
    "Easy/Yameen Yasar (Easy) by DJ Absi [Just Dance].txt",
    "Normal/BRODYAGA FUNK by Eternxlkz.txt",
    "Normal/Fairy Dance by UNDEAD CORPORATION.txt",
    "Normal/FREEDOM DiVE (Classic Map) [EXTENDED CUT] by xi (xi_com_giko_31).txt",
    "Normal/Welcome to Monday Night (DebugFill 1) by debug.txt",  # 9 notes
    "Hard/#include signalh (Hard) by Kurokotei.txt",
    "Hard/00 (Hard) by garlagan.txt",
    "Hard/Asteroid's Dream (Hard) by brz1128.txt",
    "Hard/Awaken (Hard) by Creo.txt",
    "Hard/Brilliant & Shining! (Hard) by Halv.txt",
    "Hard/Calamity Fortune (Hard) by LeaF (7eaF).txt",  # COMPLEXITY.md's reference chart
    "Hard/FREEDOM DiVE[METAL DIMENSIONS] (Hard) by xi (xi_com_giko_31) remixed by cosMo@bousouP.txt",
    "Hard/Sanctuary (Hard) by t+pazolite.txt",  # a mini's Song Target
)
_CONFIG = "[CalculateSong]\nLoopForever = false\n\n[IterationEngine]\nSongRepeats = 1\nWorkers = 1\n"
_TIER = "T5"
# Rewritten by every solve: not outputs.
_TIME_COLUMNS = {"last_updated", "meta_updated", "fg_updated"}
_SOLVE_STAGES = ("prepare", "ga", "fg", "finish", "store")
# Solve-stage instructions may rise this much before a change counts as slower: records of one tree differ by up to 0.4%.
_INSTRUCTION_NOISE = 0.005
# Aggregate solve-stage CPU time regression threshold (cross-platform; catches stalls/misses even when instructions are
# unchanged or unavailable off macOS).
_CPU_NOISE = 0.05
_THREAD_PIN_ENV = {
    "NUMBA_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
    "TI_ADVANCED_OPTIMIZATION": "0",
}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=_plain).encode()).hexdigest()[:24]


def _plain(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return [value.dtype.str, value.shape, hashlib.sha256(value.tobytes()).hexdigest()]
    if isinstance(value, np.generic):
        return value.item()
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, bytes):
        return hashlib.sha256(value).hexdigest()
    raise TypeError(f"no gate form for {type(value).__name__}")


_LIBSYSTEM = ctypes.CDLL(None) if sys.platform == "darwin" else None


def _process_counters() -> tuple[int, int]:
    """This process's instructions retired (macOS only; 0 elsewhere) and peak memory footprint bytes (cross-platform)."""
    if _LIBSYSTEM is not None:
        info = (ctypes.c_uint64 * 64)()
        if _LIBSYSTEM.proc_pid_rusage(os.getpid(), 4, info):
            raise OSError(ctypes.get_errno(), "proc_pid_rusage")
        return int(info[31]), int(info[30])
    peak = 0
    try:
        import psutil

        mem = psutil.Process().memory_info()
        peak = int(getattr(mem, "peak_wset", 0) or mem.rss)
    except Exception:
        peak = 0
    if sys.platform != "win32":
        try:
            import resource

            ru = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            peak = max(peak, ru * 1024)
        except Exception:
            pass
    return 0, peak


def _env_provenance() -> dict[str, str]:
    return {
        "platform": sys.platform,
        "machine": platform.machine(),
        "python": platform.python_version(),
        "ti_advanced_optimization": os.environ.get("TI_ADVANCED_OPTIMIZATION", ""),
        "numba_num_threads": os.environ.get("NUMBA_NUM_THREADS", ""),
    }


@contextmanager
def _track_gc_gen2():
    """Track generation-2 GC count and elapsed milliseconds during a timed window."""
    stats = {"count": 0, "ms": 0.0}
    started: list[float] = []

    def callback(phase: str, info: dict[str, Any]) -> None:
        if info.get("generation", 0) < 2:
            return
        if phase == "start":
            started.append(time.perf_counter())
        elif phase == "stop" and started:
            stats["count"] += 1
            stats["ms"] += (time.perf_counter() - started.pop()) * 1000.0

    gc.callbacks.append(callback)
    try:
        yield stats
    finally:
        if callback in gc.callbacks:
            gc.callbacks.remove(callback)


class _Clock:
    """What the process spends per stage (wall seconds, CPU seconds, instructions), charged to the innermost open
    stage, so a nested stage is not part of its parent's cost."""

    def __init__(self) -> None:
        self.costs: dict[str, list[float]] = {}
        self._open: list[str] = []
        self._last = self._now()

    @staticmethod
    def _now() -> tuple[float, float, float]:
        return time.perf_counter(), time.process_time(), float(_process_counters()[0])

    def _charge(self) -> None:
        now = self._now()
        if self._open:
            cost = self.costs.setdefault(self._open[-1], [0.0, 0.0, 0.0])
            for index, (after, before) in enumerate(zip(now, self._last)):
                cost[index] += after - before
        self._last = now

    @contextmanager
    def __call__(self, stage: str):
        self._charge()
        self._open.append(stage)
        try:
            yield
        finally:
            self._charge()
            self._open.pop()

    def priced(self, module: Any, name: str, stage: str) -> None:
        """Charge every call of module.name to `stage`."""
        inner = getattr(module, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with self(stage):
                return inner(*args, **kwargs)

        setattr(module, name, wrapper)


def _save(
    run: Path,
    step: str,
    outputs: dict[str, str],
    clock: _Clock | None = None,
    *,
    extra: dict[str, Any] | None = None,
) -> None:
    costs = clock.costs if clock else {}
    payload: dict[str, Any] = {"outputs": outputs, "costs": costs, "peak_mb": _process_counters()[1] / 2**20}
    if extra:
        payload.update(extra)
    (run / f"{step}.json").write_text(json.dumps(payload))


def versions(run: Path) -> None:
    """The tree's frontier cache versions."""
    from gear_optimizer.frontier.timeline_cache import TIMELINE_FRONTIER_CACHE
    from gear_optimizer.frontier.fg_cache_store import FG_RESPONSE_FRONTIER_CACHE

    (run / "versions.json").write_text(json.dumps([TIMELINE_FRONTIER_CACHE.version(), FG_RESPONSE_FRONTIER_CACHE.version()]))


def profile(run: Path) -> None:
    """The service worker's solve loop over the queue `main.py run` solves, in a fresh process, stage by stage."""
    clock = _Clock()
    with clock("startup"):
        from gear_optimizer import settings
        from gear_optimizer.domain.jobs import SharedRunContext
        from gear_optimizer.data.game_export import load_catalog
        from gear_optimizer.gamedata import stat_curves
        from gear_optimizer.pipeline import fg, prepare, solve
        from gear_optimizer.pipeline.queue import build_queue
        from gear_optimizer.pipeline.storing import store_solve
        from gear_optimizer.gpu.executor import start_gpu_executor
        from gear_optimizer.store import schema

        run_settings, paths = settings.read_run_settings(), settings.paths()
        catalog = load_catalog(paths.game_export)
        gears, minis = catalog.gears, catalog.minis
        schema.ensure(paths.database)
        tasks = build_queue(run_settings, SharedRunContext(curves=stat_curves(), gears=gears, minis=minis))
        executor = start_gpu_executor()
    with clock("warmup"):  # numba's and the kernels' first load belongs to no song
        solve.solve_song(tasks[0], executor)
    gc.collect()
    clock.priced(prepare, "prepare_native_song", "prepare")
    clock.priced(solve, "run_exact_search", "ga")
    clock.priced(fg, "fg_turn", "fg")
    clock.priced(solve, "finish_song", "finish")
    conn = schema.connect(paths.database, write=True)
    with _track_gc_gen2() as gc_stats:
        for task in tasks:
            solved = solve.solve_song(task, executor)
            with clock("store"):
                store_solve(conn, solved, gears, minis)
    conn.close()
    executor.stop()
    _save(run, "profile", {}, clock, extra={"gc_gen2": gc_stats})


def worker_bench(run: Path, passes: int = 4) -> None:
    """Steady-state single-worker CPU benchmark: 1 full 32-solve warmup pass, then `passes` GC-controlled timed passes."""
    from gear_optimizer import settings
    from gear_optimizer.data.game_export import load_catalog
    from gear_optimizer.domain.jobs import SharedRunContext
    from gear_optimizer.gamedata import stat_curves
    from gear_optimizer.gpu.executor import start_gpu_executor
    from gear_optimizer.pipeline.queue import build_queue
    from gear_optimizer.pipeline.solve import solve_song
    from gear_optimizer.pipeline.storing import store_solve
    from gear_optimizer.store import schema

    run_settings, engine_paths = settings.read_run_settings(), settings.paths()
    schema.ensure(engine_paths.database)
    catalog = load_catalog(engine_paths.game_export)
    gears, minis = catalog.gears, catalog.minis
    tasks = build_queue(run_settings, SharedRunContext(curves=stat_curves(), gears=gears, minis=minis))
    executor = start_gpu_executor()
    pass_thread_ms: list[float] = []
    pass_proc_ms: list[float] = []
    pass_wall_ms: list[float] = []
    pass_gc_ms: list[float] = []
    pass_gc_count: list[int] = []
    try:
        for pass_idx in range(passes + 1):
            db_path = run / f"bench_pass_{pass_idx}.db"
            if db_path.exists():
                db_path.unlink()
            schema.ensure(db_path)
            conn = schema.connect(db_path, write=True)
            gc.collect()
            with _track_gc_gen2() as gc_stats:
                t0 = time.thread_time_ns()
                p0 = time.process_time_ns()
                w0 = time.perf_counter_ns()
                for task in tasks:
                    solved = solve_song(task, executor)
                    store_solve(conn, solved, gears, minis)
                w1 = time.perf_counter_ns()
                p1 = time.process_time_ns()
                t1 = time.thread_time_ns()
            conn.close()
            if pass_idx > 0:
                pass_thread_ms.append((t1 - t0) / 1e6)
                pass_proc_ms.append((p1 - p0) / 1e6)
                pass_wall_ms.append((w1 - w0) / 1e6)
                pass_gc_ms.append(gc_stats["ms"])
                pass_gc_count.append(gc_stats["count"])
            if pass_idx < passes:
                db_path.unlink(missing_ok=True)
        rows = _rows(run / f"bench_pass_{passes}.db", "rows")
    finally:
        executor.stop()
    (run / "worker_bench.json").write_text(json.dumps({
        "env": _env_provenance(),
        "passes": passes,
        "thread_ms": pass_thread_ms,
        "process_ms": pass_proc_ms,
        "wall_ms": pass_wall_ms,
        "gc_ms": pass_gc_ms,
        "gc_count": pass_gc_count,
        "rows_digest": digest(rows),
        "row_count": len(rows),
    }))


def _frontier_outputs(chart_path: Path, mode: str, curves: Any) -> dict[str, str]:
    """Every array of the chart's frontier files in `mode` (a Non-Precise song has no timeline file)."""
    from gear_optimizer.frontier.timeline_cache import TIMELINE_FRONTIER_CACHE
    from gear_optimizer.frontier.fg_cache_store import FG_RESPONSE_FRONTIER_CACHE

    outputs = {}
    for cache in (TIMELINE_FRONTIER_CACHE, FG_RESPONSE_FRONTIER_CACHE):
        path = cache.chart_file(str(chart_path), curves, mode)
        if path.exists():
            with np.load(path, allow_pickle=False) as arrays:
                for name in arrays.files:
                    if name != "version":
                        outputs[f"frontier/{cache.name}/{mode}/{chart_path.stem}/{name}"] = digest(arrays[name])
    return outputs


def _graph_outputs(key: str, entry: Any, witness: Any, gears: Any, chart: Any, song: Any, curves: Any) -> dict[str, str]:
    """The entry's note graphs and exact scores, called as the website calls them."""
    from gear_optimizer.core.timing_modes import NON_PRECISE, PRECISE
    from gear_optimizer.domain.frontier_types import FgResponseSurface
    from gear_optimizer.gamedata import STATS, perfect_time_of
    from gear_optimizer.rules import MAX_STAT
    from gear_optimizer.domain.fever_timeline import calculate_fever_timeline_indices
    from gear_optimizer.trace.note_graph import (
        base_note_graph,
        force_greats_note_graph,
        timeline_frontier_note_graph,
    )
    from gear_optimizer.solver.scoring.exact_rescore import (
        score_force_greats_response_surface_exact,
        score_stats_exact,
        score_stats_fixed_timing_exact,
    )
    from gear_optimizer.domain.timing_envelope import fever_axes

    mode, hash_key = song.mode, f"{key}/{entry.loadout_hash}"
    timestamps, n = chart.timestamps, chart.total_notes
    arrays = dict(total_notes=n, note_types=chart.note_types, lanes=chart.lanes, timing_mode=mode,
                  perfect_time=perfect_time_of(entry.gear, gears))
    outputs = {}
    if entry.on_meta:
        stats = dict(zip(STATS, entry.meta.stats, strict=True))
        trace = (witness.meta or {}).get("frontier_trace")
        if trace:
            graph = timeline_frontier_note_graph(frontier_trace=trace, timestamps=timestamps, **arrays)
        else:
            durations, thresholds = fever_axes(chart.total_notes, chart.long_notes, chart.last_note_time, curves)
            duration = float(durations[min(MAX_STAT, stats["Fever Time"])])
            threshold = int(np.ceil(thresholds[min(MAX_STAT, stats["Fever Fill Rate"])]))
            mask = np.zeros(n, dtype=bool)
            calculate_fever_timeline_indices(timestamps, n, threshold, duration, mask)
            graph = base_note_graph(total_notes=n, timestamps=timestamps, is_fever_mask=mask)
        score = score_stats_fixed_timing_exact if mode == NON_PRECISE else score_stats_exact
        outputs[f"graphs/base/{hash_key}"] = digest(graph)
        outputs[f"scores/base/{hash_key}"] = digest(int(score(stats, song, curves)))
    if entry.on_fg:
        fg_timestamps = np.floor(np.asarray(timestamps, dtype=np.float64) * 1000.0 + 0.5) / 1000.0
        graph = force_greats_note_graph(frontier_trace=witness.fg["frontier_trace"], **arrays,
                                        timestamps=fg_timestamps if mode == PRECISE else timestamps)
        surface = FgResponseSurface(*entry.fg.surface)
        outputs[f"graphs/fg/{hash_key}"] = digest(graph)
        outputs[f"scores/fg/{hash_key}"] = digest(
            score_force_greats_response_surface_exact(dict(zip(STATS, entry.fg.stats, strict=True)), song, curves, surface)
        )
    return outputs


def surfaces(run: Path) -> None:
    """What the website reads of the run's result database, and both frontier caches."""
    clock = _Clock()
    from gear_optimizer.chart import load_chart
    from gear_optimizer.core.timing_modes import PRECISE, TIMING_MODES
    from gear_optimizer.data.game_export import load_catalog
    from gear_optimizer.gamedata import stat_curves
    from gear_optimizer.pipeline.team_buff_tiers import build_team_buff_tier_db_batches
    from gear_optimizer.settings import paths
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload
    from gear_optimizer.domain.timing_envelope import time_song
    from gear_optimizer.store import schema, db
    from gear_optimizer.store.boards import ranked_rows
    from gear_optimizer.store.records import leaderboard_payload
    from contextlib import closing
    from general_meta import run_general_meta

    database, curves = paths().database, stat_curves()
    catalog = load_catalog(paths().game_export)
    outputs: dict[str, str] = {}
    with clock("general-meta"):
        outputs["general-meta"] = digest(run_general_meta(database)["results"])
    for relative in CHARTS:
        chart_path = paths().data_dir / relative
        chart = load_chart(chart_path)
        for mode in TIMING_MODES:
            key = f"{mode}/{chart.name}"
            with clock("frontiers"):
                outputs |= _frontier_outputs(chart_path, mode, curves)
            song = time_song(chart, mode)
            if mode == PRECISE:
                build_or_load_timeline_frontier_payload(song, curves)
            with clock("entries"):
                with closing(schema.connect(database)) as conn:
                    boards = db.load_boards(conn, mode, chart.name, _TIER)
                    entries = boards.meta + [row for row in boards.fg if not row.on_meta]
                    traces = db.load_traces(conn, mode, chart.name, _TIER, [x.loadout_hash for x in entries])
                    payload = leaderboard_payload(ranked_rows(db.load_rows(conn, mode, chart.name, _TIER)))
                    assert [x["loadout_hash"] for x in payload["loadouts"]] == [x.loadout_hash for x in entries]
            # The complete encoded rows (apart from timestamps) are checked by _rows.
            outputs[f"entries/{key}"] = digest(([v["loadout_hash"] for v in payload["loadouts"]], payload["traces"]))
            with clock("graphs"):
                for entry in entries:
                    outputs |= _graph_outputs(key, entry, traces[entry.loadout_hash], catalog.gears, chart, song, curves)
            for color in dict.fromkeys((chart.primary, chart.secondary)):
                with clock("tiers"):
                    batches = build_team_buff_tier_db_batches(
                        entries=entries, traces=traces, catalog=catalog, song=song, curves=curves, base_team_color_override=chart.primary,
                        target_team_color_override=color,
                    )
                outputs |= {f"tiers/{key}/{color}/{tier}": digest(rows) for tier, rows in batches.items()}
    _save(run, "surfaces", outputs, clock)


def _service_requests(data: Path, excluded_gear: str) -> dict[str, dict]:
    """One request down each of the service's solve paths."""
    from gear_optimizer.chart import load_chart
    from gear_optimizer.core.timing_modes import NON_PRECISE, PRECISE

    easy = data / CHARTS[0]
    song = load_chart(easy).name
    return {
        "official": {"targetSongId": song, "timingMode": PRECISE},
        "official-strong": {"targetSongId": song, "timingMode": NON_PRECISE, "reasoning": "strong"},
        "custom-pool": {
            "targetSongId": song,
            "timingMode": PRECISE,
            "customGear": [{"name": "Gate Hat", "type": "Hat", "rush": 140, "ppoint": 60}],
            "customMinis": [{"name": "Gate Mini", "type": "Rush", "rush": 90, "fvfil": 30}],
            "excludeGear": [excluded_gear],
        },
        "uploaded-chart": {"chartText": easy.read_text(encoding="utf-8"), "timingMode": NON_PRECISE},
    }


def service(run: Path) -> None:
    """The service's solve(): official charts on the warm worker, a custom pool, and an uploaded chart's cold run."""
    clock = _Clock()
    from gear_optimizer.service import solves
    from gear_optimizer.data.game_export import load_catalog
    from gear_optimizer.settings import paths

    requests = _service_requests(paths().data_dir, min(load_catalog(paths().game_export).gears))
    outputs = {}
    for name, request in requests.items():
        with clock(f"service {name}"):
            outputs[f"service/{name}"] = digest(solves.solve({"jobId": name, **request}))
    _save(run, "service", outputs, clock)


def _rows(database: Path, prefix: str, *, local_order: bool = False) -> dict[str, str]:
    """Every row of a result database, keyed by its primary key, without the columns that hold write times."""
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    outputs = {}
    for table, key_columns in (("songs", 2), ("loadouts", 4)):
        source = "loadouts_v20" if table == "loadouts" and conn.execute("PRAGMA user_version").fetchone()[0] == 21 else table
        select = "*"
        if local_order and table == "loadouts":
            # Workers finish songs in any order. Preserve every in-song tie break, including NULL membership.
            names = [col[0] for col in conn.execute(f"SELECT * FROM {source} LIMIT 0").description]
            select = ", ".join(
                f"CASE WHEN {col} IS NOT NULL THEN rank() OVER "
                f"(PARTITION BY timing_mode, song_name, team_buff ORDER BY {col}) END AS {col}"
                if col in ("meta_seq", "fg_seq") else col for col in names
            )
        cursor = conn.execute(f"SELECT {select} FROM {source}")
        columns = [column[0] for column in cursor.description]
        kept = [index for index, column in enumerate(columns) if column not in _TIME_COLUMNS]
        for row in cursor:
            outputs[f"{prefix}/{table}/" + "/".join(row[:key_columns])] = digest([row[index] for index in kept])
    conn.close()
    return outputs


def _frozen_inputs(root: Path) -> Path:
    """The inputs every record reads, copied once from the first tree that records."""
    inputs = root / "inputs"
    if inputs.exists():
        return inputs
    staging = root / "inputs.staging"
    shutil.rmtree(staging, ignore_errors=True)
    for relative in CHARTS:
        (staging / "Data" / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(TREE / "Data" / relative, staging / "Data" / relative)
    shutil.copyfile(TREE / "Data" / "exported_game_data.json", staging / "Data" / "exported_game_data.json")
    (staging / "config.ini").write_text(_CONFIG, encoding="utf-8")
    staging.rename(inputs)
    return inputs


def _environment(inputs: Path, run: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROBEATSMETA_", "METAFINDER_"))}
    for key, default in _THREAD_PIN_ENV.items():
        env.setdefault(key, default)
    for directory in ("home", "bin"):
        (run / directory).mkdir(exist_ok=True)
    return env | {
        "HOME": str(run / "home"),
        "PYTHONPATH": str(TREE),
        "EVOLUTION_DB_PATH": str(run / "result.db"),
        "METAFINDER_CONFIG_PATH": str(inputs / "config.ini"),
        "METAFINDER_PROGRESS": "0",
        "ROBEATSMETA_OPTIMIZER_DATA_DIR": str(inputs / "Data"),
        "ROBEATSMETA_OPTIMIZER_BIN_DIR": str(run / "bin"),
        "ROBEATSMETA_OPTIMIZER_SERVICE_MODE": "1",
        "ROBEATSMETA_OPTIMIZER_SERVICE_MIN_FREE_MB": "0",
        "ROBEATSMETA_OPTIMIZER_SERVICE_RUN_DIR": str(run / "service"),
    }


def _execute(run: Path, name: str, command: list[str], env: dict[str, str], *, cwd: Path | None = None) -> float:
    """Run one process of the record (its output in <run>/<name>.log); its wall seconds. Fails loud."""
    started = time.perf_counter()
    with open(run / f"{name}.log", "w") as log:
        code = subprocess.run(command, cwd=cwd or TREE, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    if code:
        raise SystemExit(f"{name} failed with exit code {code}: see {run / f'{name}.log'}")
    return time.perf_counter() - started


def _listing(directory: Path) -> dict[str, tuple[int, int]]:
    return {str(path.relative_to(directory)): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in directory.rglob("*") if path.is_file() and path.name != "complete"}


def record(label: str, root: Path, check_workers: int | None = None) -> None:
    inputs = _frozen_inputs(root)
    run = root / "runs" / label
    shutil.rmtree(run, ignore_errors=True)
    run.mkdir(parents=True)
    env = _environment(inputs, run)

    def step(name: str, **overrides: str) -> float:
        return _execute(run, name, [sys.executable, __file__, name, str(run)], env | overrides)

    step("versions")
    cache_versions = json.loads((run / "versions.json").read_text())
    frontiers = root / "frontiers" / "--".join(cache_versions)
    env |= {"TIMELINE_FRONTIER_CACHE_DIR": str(frontiers / "timeline"), "FG_RESPONSE_FRONTIER_CACHE_DIR": str(frontiers / "fg")}
    complete = frontiers / "complete"
    before = _listing(frontiers) if complete.exists() else None
    cli_s = _execute(run, "cli", [sys.executable, "main.py", "run"], env)
    complete.touch()
    parallel_s = None
    if check_workers is not None:
        if check_workers < 2:
            raise ValueError("--check-workers needs at least two workers")
        config = run / "parallel.ini"
        config.write_text(_CONFIG.replace("Workers = 1", f"Workers = {check_workers}"))
        parallel = run / "parallel.db"
        parallel_s = _execute(run, "parallel", [sys.executable, "main.py", "run"], env | {
            "METAFINDER_CONFIG_PATH": str(config), "EVOLUTION_DB_PATH": str(parallel),
        })
        diff = _differing(*(_rows(db, "rows", local_order=True) for db in (run / "result.db", parallel)))
        if diff:
            _print_differences(diff)
            raise SystemExit(f"{check_workers} workers produced different loadouts")
        print(f"{check_workers} workers matched the single-worker run in {parallel_s:.2f} s", flush=True)
    step("profile", EVOLUTION_DB_PATH=str(run / "profile.db"))
    step("surfaces")
    step("service", EVOLUTION_DB_PATH=str(run / "service.db"))
    if before is not None and _listing(frontiers) != before:
        raise SystemExit(f"a run wrote into the complete frontier cache {frontiers}")

    rows = _rows(run / "result.db", "rows")
    if rows != _rows(run / "profile.db", "rows"):
        raise SystemExit("`main.py run` and the service's solve loop stored different rows")
    steps = {name: json.loads((run / f"{name}.json").read_text()) for name in ("profile", "surfaces", "service")}
    commit = subprocess.run(["git", "describe", "--always", "--dirty"], cwd=TREE, capture_output=True, text=True, check=True)
    (run / "record.json").write_text(json.dumps({
        "commit": commit.stdout.strip(),
        "env": _env_provenance(),
        "cache_versions": cache_versions,
        "cli_s": cli_s,
        "check_workers": check_workers, "parallel_s": parallel_s,
        "peak_mb": steps["profile"]["peak_mb"],
        "gc_gen2": steps["profile"].get("gc_gen2"),
        "costs": {stage: cost for result in steps.values() for stage, cost in result["costs"].items()},
        "outputs": {**rows, **steps["surfaces"]["outputs"], **steps["service"]["outputs"], **_rows(run / "service.db", "promoted")},
    }))
    print(f"{label}: {len(rows):,} rows, {cli_s:.0f} s `main.py run`, {commit.stdout.strip()}", flush=True)


def _records(root: Path, label: str) -> list[dict]:
    """The records named `label`, or `label-<round>` for each round of an `ab`."""
    runs = [root / "runs" / label] + sorted((root / "runs").glob(f"{label}-[0-9]*"))
    records = [json.loads((run / "record.json").read_text()) for run in runs if (run / "record.json").exists()]
    if not records:
        raise SystemExit(f"no record named {label} under {root / 'runs'}")
    return records


def _differing(a: dict[str, str], b: dict[str, str]) -> list[str]:
    return sorted(key for key in a.keys() | b.keys() if a.get(key) != b.get(key))


def _print_differences(differing: list[str]) -> None:
    groups = Counter(key.split("/")[0] for key in differing)
    print(f"outputs DIFFER: {sum(groups.values()):,} ({', '.join(f'{name} {count:,}' for name, count in groups.most_common())})")
    for name in groups:
        for key in [key for key in differing if key.startswith(f"{name}/") or key == name][:3]:
            print(f"  {key}")


def _medians(records: list[dict]) -> dict[str, list[float]]:
    stages = {stage for record_ in records for stage in record_["costs"]}
    return {stage: [statistics.median(r["costs"][stage][i] for r in records if stage in r["costs"]) for i in range(3)]
                    for stage in stages}


def _print_costs(base: dict[str, list[float]], candidate: dict[str, list[float]]) -> None:
    print(f"{'stage':<26}{'wall s':>17}{'CPU s':>17}{'CPU chg':>9}{'G instructions':>17}{'inst chg':>10}")
    for stage in sorted(base.keys() | candidate.keys(), key=lambda s: (s not in _SOLVE_STAGES, _stage_rank(s), s)):
        a, b = base.get(stage, [0.0] * 3), candidate.get(stage, [0.0] * 3)
        cpu_chg = f"{(b[1] / a[1] - 1) * 100:+.2f}%" if a[1] else ""
        inst_chg = f"{(b[2] / a[2] - 1) * 100:+.2f}%" if a[2] else ""
        print(f"{stage:<26}{a[0]:>8.2f}{b[0]:>9.2f}{a[1]:>8.2f}{b[1]:>9.2f}{cpu_chg:>9}{a[2] / 1e9:>8.2f}{b[2] / 1e9:>9.2f}{inst_chg:>10}")


def _stage_rank(stage: str) -> int:
    return _SOLVE_STAGES.index(stage) if stage in _SOLVE_STAGES else 0


def compare(
    base_label: str,
    candidate_label: str,
    root: Path,
    *,
    max_cpu_regression: float = _CPU_NOISE,
) -> int:
    base, candidate = _records(root, base_label), _records(root, candidate_label)
    failed = False
    for name, group in ((base_label, base), (candidate_label, candidate)):
        for later in group[1:]:
            if differing := _differing(group[0]["outputs"], later["outputs"]):
                print(f"{name} is not deterministic:")
                _print_differences(differing)
                failed = True
    differing = _differing(base[0]["outputs"], candidate[0]["outputs"])
    if differing:
        _print_differences(differing)
        failed = True
    else:
        print(f"outputs IDENTICAL: {len(base[0]['outputs']):,} ({base[0]['commit']} vs {candidate[0]['commit']})")
    if base[0]["cache_versions"] != candidate[0]["cache_versions"]:
        print("cache versions CHANGED: ratify the predecessors before pushing, or the service purges every bundle")
    base_env, cand_env = base[0].get("env"), candidate[0].get("env")
    if base_env and cand_env:
        for key in ("platform", "machine", "ti_advanced_optimization"):
            if base_env.get(key) != cand_env.get(key):
                print(f"WARNING: environment mismatch on {key}: {base_env.get(key)!r} vs {cand_env.get(key)!r}")
    a, b = _medians(base), _medians(candidate)
    _print_costs(a, b)
    print(f"peak MB {statistics.median(r['peak_mb'] for r in base):,.0f} -> {statistics.median(r['peak_mb'] for r in candidate):,.0f}")
    cpu_before, cpu_after = (sum(costs.get(stage, [0.0, 0.0, 0.0])[1] for stage in _SOLVE_STAGES) for costs in (a, b))
    if cpu_before > 0.0:
        cpu_pct = (cpu_after / cpu_before - 1) * 100
        print(f"solve stages CPU: {cpu_before:.2f} -> {cpu_after:.2f} s ({cpu_pct:+.2f}%)")
        if cpu_after > cpu_before * (1 + max_cpu_regression):
            print(f"SLOWER CPU than the base (exceeded +{max_cpu_regression * 100:.1f}% threshold)")
            failed = True
    before, after = (sum(costs.get(stage, [0.0, 0.0, 0.0])[2] for stage in _SOLVE_STAGES) for costs in (a, b))
    if before:
        print(f"solve stages: {before / 1e9:.2f} -> {after / 1e9:.2f} G instructions ({(after / before - 1) * 100:+.2f}%)")
        if after > before * (1 + _INSTRUCTION_NOISE):
            print("SLOWER than the base")
            failed = True
    return 1 if failed else 0


def _clear_ab_runs(root: Path, prefixes: tuple[str, ...]) -> None:
    runs_dir = root / "runs"
    if not runs_dir.exists():
        return
    for prefix in prefixes:
        for path in runs_dir.glob(f"{prefix}-[0-9]*"):
            shutil.rmtree(path, ignore_errors=True)


def ab(base_tree: Path, rounds: int, root: Path, *, max_cpu_regression: float = _CPU_NOISE) -> int:
    """Records in balanced ABBA order between `base_tree` and this tree, clearing stale AB runs first."""
    _clear_ab_runs(root, ("ab-base", "ab-candidate"))
    for round_ in range(1, rounds + 1):
        order = ("base", "candidate") if round_ % 2 == 1 else ("candidate", "base")
        for side in order:
            if side == "base":
                subprocess.run(
                    [sys.executable, str(base_tree / "tools/verify/gate.py"), "record", f"ab-base-{round_}",
                     "--root", str(root)],
                    check=True,
                )
            else:
                record(f"ab-candidate-{round_}", root)
    return compare("ab-base", "ab-candidate", root, max_cpu_regression=max_cpu_regression)


def record_worker_bench(label: str, root: Path, passes: int = 4, *, target_tree: Path | None = None) -> dict[str, Any]:
    tree = (target_tree or TREE).resolve()
    inputs = _frozen_inputs(root)
    run = root / "runs" / label
    shutil.rmtree(run, ignore_errors=True)
    run.mkdir(parents=True)
    env = _environment(inputs, run) | {"PYTHONPATH": str(tree), "GATE_TARGET_TREE": str(tree)}
    _execute(run, "versions", [sys.executable, __file__, "versions", str(run)], env, cwd=tree)
    cache_versions = json.loads((run / "versions.json").read_text())
    frontiers = root / "frontiers" / "--".join(cache_versions)
    env |= {"TIMELINE_FRONTIER_CACHE_DIR": str(frontiers / "timeline"), "FG_RESPONSE_FRONTIER_CACHE_DIR": str(frontiers / "fg")}
    _execute(run, "worker_bench", [sys.executable, __file__, "worker_bench", str(run), "--passes", str(passes)], env, cwd=tree)
    data = json.loads((run / "worker_bench.json").read_text())
    med_t = statistics.median(data["thread_ms"])
    med_p = statistics.median(data["process_ms"])
    print(f"{label}: {data['row_count']:,} rows, median thread CPU {med_t:.2f} ms, proc CPU {med_p:.2f} ms, gc {sum(data['gc_ms']):.1f} ms", flush=True)
    return data


def bench(base_tree: Path, rounds: int, passes: int, root: Path) -> int:
    """Balanced ABBA steady-state worker CPU benchmark comparing `base_tree` against this tree."""
    _clear_ab_runs(root, ("bench-base", "bench-candidate"))
    base_runs: list[dict[str, Any]] = []
    cand_runs: list[dict[str, Any]] = []
    for round_ in range(1, rounds + 1):
        order = ("base", "candidate") if round_ % 2 == 1 else ("candidate", "base")
        for side in order:
            if side == "base":
                base_runs.append(record_worker_bench(f"bench-base-{round_}", root, passes, target_tree=base_tree))
            else:
                cand_runs.append(record_worker_bench(f"bench-candidate-{round_}", root, passes))
    base_digests = {r["rows_digest"] for r in base_runs}
    cand_digests = {r["rows_digest"] for r in cand_runs}
    if len(base_digests) != 1 or base_digests != cand_digests:
        print("bench outputs DIFFER across rounds or revisions")
        return 1
    b_t = [v for r in base_runs for v in r["thread_ms"]]
    c_t = [v for r in cand_runs for v in r["thread_ms"]]
    b_p = [v for r in base_runs for v in r["process_ms"]]
    c_p = [v for r in cand_runs for v in r["process_ms"]]
    print(
        f"steady worker thread CPU ({len(b_t)} passes): median {statistics.median(b_t):.2f} -> {statistics.median(c_t):.2f} ms "
        f"({(statistics.median(c_t) / statistics.median(b_t) - 1) * 100:+.2f}%), "
        f"mean {statistics.mean(b_t):.2f} -> {statistics.mean(c_t):.2f} ms "
        f"({(statistics.mean(c_t) / statistics.mean(b_t) - 1) * 100:+.2f}%)"
    )
    print(
        f"steady worker process CPU ({len(b_p)} passes): median {statistics.median(b_p):.2f} -> {statistics.median(c_p):.2f} ms "
        f"({(statistics.median(c_p) / statistics.median(b_p) - 1) * 100:+.2f}%)"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, arguments in (
        ("record", ("label",)),
        ("compare", ("base", "label")),
        ("ab", ("base_tree",)),
        ("bench-worker", ("label",)),
        ("bench", ("base_tree",)),
    ):
        command = commands.add_parser(name)
        for argument in arguments:
            command.add_argument(argument)
        command.add_argument("--root", type=Path, default=Path.home() / "engine-gate")
        if name == "record":
            command.add_argument("--check-workers", type=int, help="also verify a parallel solve against the single-worker run")
        if name in ("compare", "ab"):
            command.add_argument(
                "--max-cpu-regression",
                type=float,
                default=_CPU_NOISE,
                help="fail if median solve-stage CPU time increases above this fraction (default 0.05)",
            )
        if name == "ab":
            command.add_argument("--rounds", type=int, default=4)
        if name in ("bench-worker", "bench"):
            command.add_argument("--passes", type=int, default=4)
        if name == "bench":
            command.add_argument("--rounds", type=int, default=4)
    steps = {step.__name__: step for step in (versions, profile, surfaces, service)}
    for name in steps:  # the processes of a record
        commands.add_parser(name).add_argument("run", type=Path)
    wb_step = commands.add_parser("worker_bench")
    wb_step.add_argument("run", type=Path)
    wb_step.add_argument("--passes", type=int, default=4)
    args = parser.parse_args()
    if args.command == "worker_bench":
        worker_bench(args.run, args.passes)
        return 0
    if args.command in steps:
        steps[args.command](args.run)
        return 0
    if args.command == "record":
        record(args.label, args.root, args.check_workers)
        return 0
    if args.command == "compare":
        return compare(args.base, args.label, args.root, max_cpu_regression=args.max_cpu_regression)
    if args.command == "bench-worker":
        record_worker_bench(args.label, args.root, args.passes)
        return 0
    if args.command == "bench":
        return bench(Path(args.base_tree).resolve(), args.rounds, args.passes, args.root)
    return ab(Path(args.base_tree).resolve(), args.rounds, args.root, max_cpu_regression=args.max_cpu_regression)


if __name__ == "__main__":
    raise SystemExit(main())
