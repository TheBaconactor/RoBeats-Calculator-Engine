"""The :8765 service's solve process: one JSON request per stdin line, one JSON answer per stdout line. The GPU executor
keeps Taichi and the kernels warm between requests, responses bypass scratch SQLite and zlib round-trips, uploaded charts
keep throwaway frontiers purely in memory, and catalog promotions drain on a background FIFO thread with optional commit acknowledgment."""

from __future__ import annotations

import contextlib
import gc
import logging
import os
import queue
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import msgspec

from gear_optimizer.core.macos_background import make_process_background_only, reassert_process_background_only

if __name__ == "__main__":
    make_process_background_only()

from gear_optimizer.core.memory import compute_memory_guard_limit, memory_release_requested, set_memory_watchdog_limit
from gear_optimizer.data.game_export import custom_catalog, load_catalog
from gear_optimizer.domain.jobs import SharedRunContext
from gear_optimizer.frontier.cache_scope import ephemeral_memory_frontier_scope
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.pipeline.canonical import canonical_rows
from gear_optimizer.pipeline.queue import chart_tasks_from_text
from gear_optimizer.settings import RunSettings, paths
from gear_optimizer.store import boards, db
from gear_optimizer.store.records import leaderboard_payload

logger = logging.getLogger(__name__)
_PROMOTE_QUEUE_MAXSIZE = 64
_PROMOTE_RETRY_DELAYS_S = (0.05, 0.15, 0.35)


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
        self, merged: list[boards.Row], target: str, mode: str, song: str, tier: str
    ) -> Future:
        """Hand a promotion to the writer without blocking the solve loop; the future completes after its commit."""
        future: Future = Future()
        try:
            self._queue.put_nowait(((merged, target, mode, song, tier), future))
        except queue.Full:
            future.set_exception(RuntimeError(f"catalog promotion queue is full for {song} ({mode})"))
            with self._lock:
                self._failed += 1
        return future

    def _promote_with_retry(self, item: tuple) -> bool:
        merged, target, mode, song, tier = item
        try:
            db.promote_with_retry(merged, target, mode, song, tier, self._retry_delays)
            return True
        except Exception:
            logger.exception("background promotion failed for %s (%s)", song, mode)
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
                _merged, _target, mode, song, _tier = item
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


def solve(request: dict[str, Any], executor: Any, *, search_lock) -> tuple[dict[str, Any], tuple | None]:
    """One in-memory T5 leaderboard and its optional catalog promotion."""
    from gear_optimizer.pipeline.solve import solve_song

    engine_paths = paths()
    run = RunSettings()
    catalog = custom_catalog(load_catalog(engine_paths.game_export), request["customPool"])
    context = SharedRunContext(curves=stat_curves(), gears=catalog.gears, minis=catalog.minis)
    tasks = chart_tasks_from_text(request["chartText"], run, context, source=str(request["songName"]))
    mode = tasks[0].mode  # a request solves the one mode of its Timing Mode header

    scope = ephemeral_memory_frontier_scope() if request["uploaded"] else contextlib.nullcontext()
    merged: list[boards.Row] = []
    witnesses: dict[bytes, dict[str, Any]] = {}
    seq_meta = seq_fg = 1
    now = 0  # Unpersisted results have no write timestamp. Promotion stamps the commit.
    with scope:
        for task in tasks:
            solved = solve_song(task, executor, search_lock=search_lock)
            rows = canonical_rows(solved, catalog.gears, catalog.minis, witnesses=witnesses)
            merged = boards.merge(merged, rows, now=now, next_seq=(seq_meta, seq_fg))
            seq_meta = max((r.loadout.meta.seq for r in merged if r.loadout.meta is not None), default=0) + 1
            seq_fg = max((r.loadout.fg.seq for r in merged if r.loadout.fg is not None), default=0) + 1

    if not merged:
        raise RuntimeError("optimizer produced no T5 loadout")
    target = request["promoteTo"]
    promotion = (merged, target, mode, request["songName"], "T5") if target else None
    payload = leaderboard_payload(boards.ranked_rows(merged), witnesses)
    return {"jobId": request["jobId"], **payload}, promotion


def main() -> int:
    make_process_background_only()
    from gear_optimizer.cli import apply_service_frontier_threads
    from gear_optimizer.core.logging_config import configure_default_logging

    answers = sys.stdout.buffer
    answer_lock = threading.Lock()

    def send(answer: dict[str, Any], data: bytes = b"") -> None:
        with answer_lock:
            answers.write(msgspec.json.encode(answer) + b"\t" + data + b"\n")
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
        search_lock = threading.Lock()
        stopping = threading.Event()

        def handle(request: dict[str, Any]) -> None:
            if stopping.is_set():
                return
            acknowledgment = None
            data = b""
            try:
                result, job = solve(request, executor, search_lock=search_lock)
                if "promotionId" in request and job is None:
                    raise ValueError("promotion acknowledgment requested without a catalog target")
                data = msgspec.json.encode(result)
                if job is not None:
                    future = promoter.enqueue(*job)
                    if "promotionId" in request:
                        acknowledgment = request["promotionId"], future
                answer = {"ok": True}
            except BaseException as exc:
                answer = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                          "restart": not isinstance(exc, Exception) or is_fatal_gpu_error(
                              exc, recognize_driver_messages=False)}
            if answer.get("restart") or memory_release_requested():
                stopping.set()
                answer["restart"] = True
            send({"id": request["id"], **answer}, data)
            if acknowledgment is not None:
                promotion_id, future = acknowledgment
                future.add_done_callback(lambda done: acknowledge(promotion_id, done))

        try:
            with ThreadPoolExecutor(2, thread_name_prefix="official") as official, ThreadPoolExecutor(
                1, thread_name_prefix="upload"
            ) as uploads:
                for line in sys.stdin.buffer:
                    if stopping.is_set():
                        break
                    request = msgspec.json.decode(line)
                    if executor is None:
                        # The Windows loader can deadlock when Vulkan and SciPy load
                        # from different threads. Finish native startup before CPU prep.
                        try:
                            set_memory_watchdog_limit(compute_memory_guard_limit(RunSettings()))
                            executor = start_gpu_executor()
                            executor.wait_ready()
                        except Exception as exc:
                            send({"id": request["id"], "ok": False, "error": str(exc), "restart": True})
                            break
                        reassert_process_background_only()
                        gc.collect()
                        gc.freeze()
                    (uploads if request["uploaded"] else official).submit(handle, request)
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
