"""Benchmark one exact solve per song title in a temporary database.

Run with python -m tools.verify.distinct --workers 16 --leases 3
Frontier construction is separate from queue timing. Compare both the input and
row digests when evaluating different checkouts on the same local catalog.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import random
import re
import tempfile
import time

from tools.verify.gate import TREE, _CONFIG, _environment, _rows, digest


def distinct_tasks(tasks, count):
    """Sample without replacement across difficulties and timing modes."""
    candidates = list(tasks)
    if any(task.repeat_total != 1 for task in candidates):
        raise ValueError("distinct benchmark requires SongRepeats = 1")
    random.Random(893).shuffle(candidates)
    selected = {}
    for task in candidates:
        title = re.split(r" by | \((?:Hard|Easy|Normal)\)", task.song_name, flags=re.I)[0].casefold().strip()
        selected.setdefault(title, task)
        if len(selected) == count:
            break
    if len(selected) != count or len({t.file_path for t in selected.values()}) != count:
        raise ValueError(f"need {count} distinct titles and charts")
    return list(selected.values())


def benchmark(run, workers, leases, count):
    config = run / "benchmark.ini"
    config.write_text(_CONFIG.replace("Workers = 1", f"Workers = {workers}"), encoding="utf-8")
    cache = Path.home() / "engine-gate" / "distinct-v1"
    # Use the same environment isolation as the gate's subprocesses.
    env = _environment(TREE, run)
    for key in os.environ.keys() - env.keys():
        del os.environ[key]
    os.environ.update(env)
    os.environ.update(
        METAFINDER_CONFIG_PATH=str(config), ROBEATSMETA_OPTIMIZER_SERVICE_MODE="0",
        TIMELINE_FRONTIER_CACHE_DIR=str(cache / "timeline"), FG_RESPONSE_FRONTIER_CACHE_DIR=str(cache / "fg"),
        METAFINDER_OUTPUT="0",
    )
    from gear_optimizer import settings
    from gear_optimizer.data.game_export import load_catalog
    from gear_optimizer.domain.jobs import SharedRunContext
    from gear_optimizer.frontier.startup_prebuild import run_startup_cpu_work
    from gear_optimizer.gamedata import stat_curves
    from gear_optimizer.pipeline.queue import build_queue
    from gear_optimizer.pipeline.workers import solve_queue
    from gear_optimizer.store import schema

    settings.configure_worker_blas()
    paths = settings.paths()
    schema.ensure(paths.database)
    catalog = load_catalog(paths.game_export)
    ctx = SharedRunContext(curves=stat_curves(), gears=catalog.gears, minis=catalog.minis)
    tasks = distinct_tasks(build_queue(settings.read_run_settings(), ctx), count)
    manifest = [(t.song_name, t.mode, digest(Path(t.file_path).read_bytes())) for t in tasks]
    print("inputs", digest((digest(paths.game_export.read_bytes()), manifest)))
    charts = {}
    for task in tasks:
        charts.setdefault(task.mode, []).append(task.file_path)
    run_startup_cpu_work(charts_by_mode=charts, curves=ctx.curves)
    done, failed = [], []
    start = time.perf_counter()
    stored = solve_queue(
        tasks, workers=workers, gpu_leases=leases, memory_limit_bytes=0, stop_requested=lambda: False,
        on_done=lambda *_: done.append(time.perf_counter()), on_failed=failed.append,
    )
    elapsed = time.perf_counter() - start
    if failed or stored != count or len(done) != count:
        raise RuntimeError(f"{stored}/{count} stored, failures {failed}")
    # Drop startup and drain, counting intervals between completion timestamps.
    lo, hi = count // 8, count - count // 16 - 1
    rate = (hi - lo) / (done[hi] - done[lo])
    rows = _rows(paths.database, "rows", local_order=True)
    print(f"{stored} songs in {elapsed:.2f}s, sustained {rate:.2f}/s over {hi - lo} intervals")
    print(f"{len(rows)} rows", digest(rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--leases", type=int, default=0)
    parser.add_argument("--count", type=int, default=256)
    args = parser.parse_args()
    if args.count < 16 or args.workers < 1 or args.leases < 0:
        parser.error("need at least 16 songs, positive workers and nonnegative leases")
    with tempfile.TemporaryDirectory(prefix="distinct-") as directory:
        benchmark(Path(directory), args.workers, args.leases, args.count)
