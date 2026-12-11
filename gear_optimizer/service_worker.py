"""The :8765 service's solve process: one JSON request per stdin line, one JSON answer per stdout line. The GPU executor
keeps Taichi and the kernels warm between requests, responses bypass scratch SQLite and zlib round-trips, uploaded charts
keep throwaway frontiers purely in memory, and catalog promotions drain on a background FIFO thread with optional commit acknowledgment."""

from __future__ import annotations

from contextvars import ContextVar
from concurrent.futures import Future
import contextlib
import json
import logging
import os
import queue
import sqlite3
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


_PROMOTE_QUEUE_MAXSIZE = 64
_PROMOTE_RETRY_DELAYS_S = (0.05, 0.15, 0.35)


def _is_transient_sqlite_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class _BackgroundPromoter:
    """Bounded FIFO background writer for best-effort evolution.db catalog promotion.

    Replies are already flushed and per-job leaderboards persist independently; catalog promotion
    runs off the reply critical path, retries transient SQLite lock errors with short backoff,
    tracks succeeded/failed counts, and drains pending work on exit.
    """

    def __init__(
        self,
        *,
        maxsize: int = _PROMOTE_QUEUE_MAXSIZE,
        retry_delays: tuple[float, ...] = _PROMOTE_RETRY_DELAYS_S,
    ) -> None:
        self._queue: queue.Queue[tuple[tuple, Future] | None] = queue.Queue(maxsize=maxsize)
        self._retry_delays = retry_delays
        self._lock = threading.Lock()
        self._succeeded = 0
        self._failed = 0
        self._thread = threading.Thread(target=self._run, name="service-worker-promoter", daemon=False)
        self._thread.start()

    def enqueue(
        self, merged: list[boards.Row], decoded_traces: dict[str, Traces], target: str, mode: str, song: str, tier: str
    ) -> Future:
        """Hand a promotion to the writer without blocking the solve loop; the future completes after its commit."""
        future: Future = Future()
        try:
            self._queue.put_nowait(((merged, decoded_traces, target, mode, song, tier), future))
        except queue.Full:
            future.set_exception(RuntimeError(f"catalog promotion queue is full for {song} ({mode})"))
            with self._lock:
                self._failed += 1
        return future

    def _promote_with_retry(self, item: tuple) -> bool:
        merged, decoded_traces, target, mode, song, tier = item
        try:
            encoded = encode_rows_traces(merged, decoded_traces)
        except Exception:
            logger.exception("background promotion trace encoding failed for %s (%s)", song, mode)
            return False
        attempts = len(self._retry_delays) + 1
        for attempt in range(attempts):
            try:
                db.promote_rows(encoded, target, mode, song, tier)
                return True
            except sqlite3.OperationalError as exc:
                if not _is_transient_sqlite_error(exc) or attempt + 1 >= attempts:
                    logger.error(
                        "background promotion failed for %s (%s) after %d attempt(s): %s",
                        song, mode, attempt + 1, exc,
                    )
                    return False
                delay = self._retry_delays[attempt]
                logger.warning(
                    "background promotion locked for %s (%s) (attempt %d/%d, retrying in %.2fs): %s",
                    song, mode, attempt + 1, attempts, delay, exc,
                )
                time.sleep(delay)
            except Exception:
                logger.exception("background promotion failed for %s (%s)", song, mode)
                return False
        return False

    def _run(self) -> None:
        while True:
            queued = self._queue.get()
            if queued is None:
                return
            item, future = queued
            ok = self._promote_with_retry(item)
            if ok:
                future.set_result(None)
            else:
                _merged, _decoded_traces, _target, mode, song, _tier = item
                future.set_exception(RuntimeError(f"catalog promotion failed for {song} ({mode})"))
            with self._lock:
                if ok:
                    self._succeeded += 1
                else:
                    self._failed += 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "pending": self._queue.qsize(),
                "succeeded": self._succeeded,
                "failed": self._failed,
            }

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
    """One chart's T5 leaderboard, solved completely in memory. Direct callers promote synchronously; `main()` hands
    encoding and SQLite promotion to its background writer, and reports the commit separately for catalog maintenance."""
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
    answer_lock = threading.Lock()

    def send(answer: dict[str, Any]) -> None:
        with answer_lock:
            answers.write(json.dumps(answer, separators=(",", ":")) + "\n")
            answers.flush()

    def acknowledge(promotion_id: int, future: Future) -> None:
        error = future.exception()
        send({"promotionId": promotion_id, "error": str(error) if error is not None else None})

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
                acknowledgment = None
                try:
                    request = json.loads(line)
                    if executor is None:
                        executor = start_gpu_executor()
                        reassert_process_background_only()
                    loadouts = solve(request, executor)
                    if "promotionId" in request:
                        (job,) = deferred
                        acknowledgment = request["promotionId"], promoter.enqueue(*job)
                    else:
                        for job in deferred:
                            promoter.enqueue(*job)
                    answer = {"ok": True, "loadouts": loadouts}
                except Exception as exc:
                    # A failed request leaves nothing behind; the worker keeps serving unless its GPU is gone.
                    answer = {
                        "ok": False, "error": f"{type(exc).__name__}: {exc}",
                        "restart": is_fatal_gpu_error(exc, recognize_driver_messages=False),
                    }
                except BaseException as exc:
                    answer = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "restart": True}
                finally:
                    _deferred_promotions.reset(token)
                send(answer)
                if acknowledgment is not None:
                    promotion_id, future = acknowledgment
                    future.add_done_callback(lambda done, pid=promotion_id: acknowledge(pid, done))
                # Past the memory guard's limit the worker exits after answering; the service starts a fresh one.
                if answer.get("restart") or memory_release_requested():
                    break
        finally:
            promoter.drain()
            stats = promoter.stats()
            if stats["failed"]:
                logger.warning(
                    "service worker exiting with %d failed background promotion(s) (%d succeeded)",
                    stats["failed"], stats["succeeded"],
                )
            stop = getattr(executor, "stop", None)
            if stop is not None:
                stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
