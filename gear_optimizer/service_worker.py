"""The :8765 service's solve process: one JSON request per stdin line, one JSON answer per stdout line. The GPU executor
keeps Taichi and the kernels warm between requests, responses bypass scratch SQLite and zlib round-trips, uploaded charts
keep throwaway frontiers purely in memory, and catalog promotions drain on a background FIFO thread."""

from __future__ import annotations

from contextvars import ContextVar
import contextlib
import json
import logging
import os
import queue
import sys
import threading
import time
from typing import Any

from gear_optimizer.core.macos_background import make_process_background_only, reassert_process_background_only

if __name__ == "__main__":
    make_process_background_only()

from gear_optimizer.core.memory import compute_memory_guard_limit, memory_release_requested, set_memory_watchdog_limit
from gear_optimizer.data.game_export import custom_catalog, load_catalog
from gear_optimizer.domain.jobs import SharedRunContext
from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
from gear_optimizer.frontier.cache_scope import ephemeral_memory_frontier_scope
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.pipeline.canonical import canonical_rows_and_traces, encode_rows_traces
from gear_optimizer.pipeline.queue import chart_tasks_from_text
from gear_optimizer.settings import RunSettings, paths, reasoning_search
from gear_optimizer.store import boards, db, legacy
from gear_optimizer.store.records import Traces

logger = logging.getLogger(__name__)
_deferred_promotions: ContextVar[list[tuple] | None] = ContextVar("service_worker_deferred_promotions", default=None)


class _BackgroundPromoter:
    """FIFO background writer for evolution.db promotions: keeps the reply critical path off SQLite WAL checkpoints and
    drains cleanly when the worker exits."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="service-worker-promoter", daemon=False)
        self._thread.start()

    def enqueue(self, merged: list[boards.Row], decoded_traces: dict[str, Traces], target: str, mode: str, song: str, tier: str) -> None:
        self._queue.put((merged, decoded_traces, target, mode, song, tier))

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            merged, decoded_traces, target, mode, song, tier = item
            try:
                encoded = encode_rows_traces(merged, decoded_traces)
                db.promote_rows(encoded, target, mode, song, tier)
            except Exception:
                logger.exception("background promotion failed for %s (%s)", song, mode)

    def drain(self) -> None:
        self._queue.put(None)
        self._thread.join()


def _merge_traces(
    previous: dict[str, boards.Row],
    merged: list[boards.Row],
    all_traces: dict[str, Traces],
    incoming: dict[str, Traces],
) -> None:
    """Keep each merged row's winning meta and FG decoded trace across multi-task merges."""
    for row in merged:
        h = row.loadout.loadout_hash
        new_tr = incoming.get(h)
        if new_tr is None:
            continue
        old_row = previous.get(h)
        old_tr = all_traces.get(h)
        if old_row is None or old_tr is None:
            all_traces[h] = new_tr
            continue
        meta_tr = old_tr.meta if (row.loadout.meta == old_row.loadout.meta) else new_tr.meta
        fg_tr = old_tr.fg if (row.loadout.fg == old_row.loadout.fg) else new_tr.fg
        all_traces[h] = Traces(meta_tr, fg_tr)


def solve(request: dict[str, Any], executor: Any) -> list[dict[str, Any]]:
    """One chart's T5 leaderboard, solved completely in memory. Direct callers promote synchronously; `main()` defers
    encoding and SQLite promotion until after the JSON reply is flushed."""
    from gear_optimizer.pipeline.solve import solve_song

    engine_paths = paths()
    depth, multi_start = reasoning_search(request["reasoning"])
    run = RunSettings(search_depth=depth, multi_start=multi_start)
    catalog = custom_catalog(load_catalog(engine_paths.game_export), request["customPool"])
    context = SharedRunContext(
        multi_start=multi_start, curves=stat_curves(), gears=catalog.gears, minis=catalog.minis, ga_depth=depth
    )
    tasks = chart_tasks_from_text(request["chartText"], run, context, source=str(request["songName"]))
    mode = tasks[0].mode  # a request solves the one mode of its Timing Mode header
    set_memory_watchdog_limit(compute_memory_guard_limit(run))

    scope = ephemeral_memory_frontier_scope() if request["uploaded"] else contextlib.nullcontext()
    merged: list[boards.Row] = []
    all_traces: dict[str, Traces] = {}
    seq_meta = seq_fg = 1
    now = int(time.time())
    with scope:
        for task in tasks:
            solved = solve_song(task, executor)
            rows, decoded_traces = canonical_rows_and_traces(
                solved, dict(catalog.gears), dict(catalog.minis), encode_traces=False
            )
            previous = {r.loadout.loadout_hash: r for r in merged}
            merged = boards.merge(merged, rows, now=now, next_seq=(seq_meta, seq_fg))
            _merge_traces(previous, merged, all_traces, decoded_traces)
            seq_meta = max((r.loadout.meta.seq for r in merged if r.loadout.meta is not None), default=0) + 1
            seq_fg = max((r.loadout.fg.seq for r in merged if r.loadout.fg is not None), default=0) + 1

    entries = legacy.best_loadouts_from_rows(merged, all_traces, limit=LOADOUTS_PER_SONG_LIMIT)
    if not entries:
        raise RuntimeError("optimizer produced no T5 loadout")
    if request["promoteTo"]:
        job = (merged, all_traces, request["promoteTo"], mode, request["songName"], "T5")
        deferred = _deferred_promotions.get()
        if deferred is not None:
            deferred.append(job)
        else:
            db.promote_rows(encode_rows_traces(merged, all_traces), request["promoteTo"], mode, request["songName"], "T5")
    return entries


def main() -> int:
    make_process_background_only()
    from gear_optimizer.cli import apply_service_frontier_threads
    from gear_optimizer.core.logging_config import configure_default_logging

    answers = sys.stdout
    with open(os.devnull, "w", encoding="utf-8") as devnull, contextlib.redirect_stdout(devnull):
        sys.__stdout__ = devnull
        configure_default_logging()
        apply_service_frontier_threads()
        reassert_process_background_only()
        from gear_optimizer.gpu.executor import is_fatal_gpu_error, start_gpu_executor

        executor = None
        promoter = _BackgroundPromoter()
        try:
            for line in sys.stdin:
                deferred: list[tuple] = []
                token = _deferred_promotions.set(deferred)
                try:
                    request = json.loads(line)
                    if executor is None:
                        executor = start_gpu_executor()
                        reassert_process_background_only()
                    answer = {"ok": True, "loadouts": solve(request, executor)}
                except Exception as exc:
                    # A failed request leaves nothing behind; the worker keeps serving unless its GPU is gone.
                    answer = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "restart": is_fatal_gpu_error(exc)}
                except BaseException as exc:
                    answer = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "restart": True}
                finally:
                    _deferred_promotions.reset(token)
                answers.write(json.dumps(answer, separators=(",", ":")) + "\n")
                answers.flush()
                for job in deferred:
                    promoter.enqueue(*job)
                # Past the memory guard's limit the worker exits after answering; the service starts a fresh one.
                if answer.get("restart") or memory_release_requested():
                    break
        finally:
            promoter.drain()
            stop = getattr(executor, "stop", None)
            if stop is not None:
                stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
