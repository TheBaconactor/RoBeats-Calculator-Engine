"""A run's queue solved by worker processes around a few GPU processes.

Each worker owns a database connection and takes one task at a time: it solves the song and stores it
(pipeline.solve.solve_song, pipeline.storing.store_solve: the service worker's path), its entire Base and FG search leased to one of the run's GPU processes. Each GPU process owns a Taichi runtime and runs one search at a time: a runtime commits
~1.3 GiB up front on Windows, too much to hold one per worker. The parent hands out the tasks, counts progress from the
workers' events, replaces a worker that left to release memory or died in a task, and stops them all on a stop request
or a lost GPU. A task travels without its run context: each worker loads the run's catalog. Each worker reports on a
pipe of its own: a sent event is in the pipe even if the worker dies next.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import queue
import signal
import sys
import threading
import traceback
from collections.abc import Callable
from multiprocessing.connection import wait
if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as WorkerConnection
else:
    from multiprocessing.connection import Connection as WorkerConnection
from multiprocessing.process import BaseProcess
from typing import Any

from gear_optimizer.domain.jobs import SongTask
from gear_optimizer.gpu.executor import GpuFatalError, is_fatal_gpu_error

logger = logging.getLogger(__name__)

# How long the parent waits for an event or an exit before it looks at the stop request again.
_POLL_S = 0.2
# A worker's exit code when it left to release memory (0: the queue ended, a stop request or a lost GPU).
_EXIT_FOR_MEMORY = 3
# Six runtimes with ten clients peaked near 13.5 GiB of private commit on Windows.
_AUTO_LEASES = 6
_BYTES_PER_LEASE = 5 * 1024**3 // 2  # 2.5 GiB including the corresponding CPU clients
# How long a GPU process may take to finalize Taichi (persisting the offline kernel cache) once the run ends.
_GPU_EXIT_S = 60.0


def _pool_sizes(workers: int, gpu_leases: int = 0, memory_limit_bytes: int = 0) -> tuple[int, int]:
    """Keep one client per lease, with extra clients for replay and SQLite on larger pools."""
    if gpu_leases < 0:
        raise ValueError("gpu_leases must be nonnegative")
    if not gpu_leases:
        gpu_leases = min(_AUTO_LEASES, max(3, (workers + 2) // 3))
        if memory_limit_bytes:
            gpu_leases = min(gpu_leases, max(1, memory_limit_bytes // _BYTES_PER_LEASE))
    leases = min(gpu_leases, max(1, workers // 2))
    return max(1, workers - leases), leases


def solve_queue(
    tasks: list[SongTask],
    *,
    workers: int,
    gpu_leases: int = 0,
    memory_limit_bytes: int,
    stop_requested: Callable[[], bool],
    on_done: Callable[[str, int, int], None],
    on_failed: Callable[[str], None],
) -> int:
    """Divide the worker budget between CPU clients and GPU leases and return the number of tasks stored.

    Each CPU worker gets a share of memory_limit_bytes (0: no limit): past it the worker leaves after its task and
    a new one takes its place. on_done(label, the board's best before, after) and on_failed(label) report each task; a
    task whose worker died fails. A stop request takes no further task and aborts searches in progress. Raises
    GpuFatalError when the GPU is lost and RuntimeError when a worker died outside a task, after stopping the
    others."""
    workers, leases = _pool_sizes(workers, gpu_leases, memory_limit_bytes)
    ctx = multiprocessing.get_context("spawn")
    pending, stop = ctx.Queue(), ctx.Event()
    pending.cancel_join_thread()  # a stopped run leaves tasks unread; exiting must not wait for them
    for index, task in enumerate(tasks):
        pending.put((index, (task.file_path, task.song_name, task.mode, task.repeat_index,
                             task.repeat_total)))
    for _ in range(workers):
        pending.put(None)
    # The run's processes call no BLAS: one OpenBLAS thread, where one per core commits ~0.7 GiB per process on import.
    from gear_optimizer import settings
    settings.configure_worker_blas()
    gpu_calls, gpu_replies = ctx.Queue(), [ctx.Queue() for _ in range(workers)]
    gpus = [ctx.Process(target=_gpu_main, args=(gpu_calls, gpu_replies, stop, leases), name=f"SolveGpu-{index}", daemon=True)
            for index in range(leases)]
    for gpu in gpus:
        gpu.start()
    running: dict[int, tuple[BaseProcess, WorkerConnection]] = {}  # worker -> (process, its pipe)
    working: dict[int, int] = {}  # worker -> the task it is solving
    finished = stored = 0
    error: Exception | None = None

    def spawn(worker: int) -> None:
        reader, writer = ctx.Pipe(duplex=False)
        executor = _GpuClient(worker, gpu_calls, gpu_replies[worker], stop)
        process = ctx.Process(target=_worker_main, args=(worker, workers, pending, writer, stop,
                                                         memory_limit_bytes // workers, executor),
                              name=f"SolveWorker-{worker}", daemon=True)
        process.start()
        writer.close()  # the worker holds the only writer: its exit ends the pipe
        running[worker] = (process, reader)

    def receive(worker: int, event: tuple) -> None:
        nonlocal finished, stored, error
        kind = event[0]
        if kind == "start":
            working[worker] = event[1]
        elif kind == "done":
            on_done(tasks[working.pop(worker)].label, event[1], event[2])
            finished += 1
            stored += 1
        elif kind == "failed":
            label = tasks[working.pop(worker)].label
            logger.error("[Workers] %s failed: %s\n%s", label, event[1], event[2])
            on_failed(label)
            finished += 1
        else:  # "fatal": this worker's GPU is gone
            working.pop(worker, None)
            error = error or GpuFatalError(event[1])
            stop.set()

    def drain(worker: int, reader) -> None:
        try:
            while reader.poll():
                receive(worker, reader.recv())
        except (EOFError, BrokenPipeError):
            pass  # the worker exited (POSIX: EOF, Windows: a broken pipe) and its events are all read

    def exited(worker: int) -> None:
        nonlocal finished, error
        process, reader = running.pop(worker)
        drain(worker, reader)
        reader.close()
        process.join()
        if process.exitcode not in (0, _EXIT_FOR_MEMORY):
            if worker not in working:
                error = error or RuntimeError(f"solve worker {worker} died outside a task (exit code "
                                              f"{process.exitcode})")
                stop.set()
                return
            label = tasks[working.pop(worker)].label
            logger.error("[Workers] worker %d died solving %s (exit code %s)", worker, label, process.exitcode)
            on_failed(label)
            finished += 1
        elif process.exitcode == 0:
            return
        if not stop.is_set() and finished < len(tasks):
            spawn(worker)

    try:
        for worker in range(workers):
            spawn(worker)
        while running:
            if not stop.is_set() and stop_requested():
                stop.set()
            for index, gpu in enumerate(gpus):
                if gpu.exitcode is not None and not stop.is_set():
                    error = GpuFatalError(f"GPU process {index} exited (exit code {gpu.exitcode})")
                    stop.set()
            by_handle: dict[Any, tuple[int, str]] = {gpu.sentinel: (index, "gpu") for index, gpu in enumerate(gpus) if gpu.exitcode is None}
            for worker, (process, reader) in running.items():
                by_handle[reader] = (worker, "pipe")
                by_handle[process.sentinel] = (worker, "exit")
            ready = wait(list(by_handle), timeout=_POLL_S)
            for handle in ready:
                worker, kind = by_handle[handle]
                if kind == "pipe" and worker in running:
                    drain(worker, handle)
                elif kind == "gpu" and not stop.is_set():
                    error = error or GpuFatalError(f"GPU process {worker} exited (exit code {gpus[worker].exitcode})")
                    stop.set()
            for handle in ready:
                worker, kind = by_handle[handle]
                if kind == "exit" and worker in running:
                    exited(worker)
    finally:
        stop.set()  # the GPU processes end with the workers
        for _worker, (process, reader) in list(running.items()):
            reader.close()
            if process.exitcode is None:
                process.terminate()
            process.join(5.0)
        running.clear()
        for index, gpu in enumerate(gpus):
            gpu.join(_GPU_EXIT_S)
            if gpu.exitcode is None:
                logger.warning("[Workers] GPU process %d did not exit in %.0f s; terminating it", index, _GPU_EXIT_S)
                gpu.terminate()
                gpu.join(5.0)
    if error is not None:
        raise error
    return stored


def _worker_main(worker: int, workers: int, pending, events, stop, memory_limit_bytes: int,
                 executor: _GpuClient) -> None:
    """One worker: solve and store tasks until the queue ends, a stop request or a lost GPU (exit code 0), or until its
    memory limit (exit code _EXIT_FOR_MEMORY). `events` is the write end of its pipe to the parent; `executor` leases one GPU process for each search."""
    from gear_optimizer import settings
    from gear_optimizer.core.cpu_affinity import pin_solve_worker
    from gear_optimizer.core.logging_config import configure_default_logging
    from gear_optimizer.core.memory import memory_release_requested, set_memory_watchdog_limit
    from gear_optimizer.core.output import suppress_stderr, suppress_stdout
    from gear_optimizer.domain.jobs import SharedRunContext
    from gear_optimizer.data.game_export import load_catalog
    from gear_optimizer.gamedata import stat_curves
    from gear_optimizer.pipeline.prepare import prepare_native_song
    from gear_optimizer.pipeline.solve import finish_song
    from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
    from gear_optimizer.pipeline.storing import store_solve
    from gear_optimizer.gpu.executor import is_stop_abort_exception
    from gear_optimizer.store import schema, tables

    # Ctrl+C reaches every process of the console: the parent turns it into the stop event the worker watches.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if not settings.output_enabled():
        suppress_stdout(True)
        suppress_stderr(True)
    configure_default_logging()
    pin_solve_worker(worker, workers)
    paths = settings.paths()
    catalog = load_catalog(paths.game_export)
    gears, minis = catalog.gears, catalog.minis
    context = SharedRunContext(curves=stat_curves(), gears=gears, minis=minis)
    set_memory_watchdog_limit(memory_limit_bytes)
    conn = schema.connect(paths.database, write=True)
    try:
        while not stop.is_set():
            item = pending.get()
            if item is None:
                return
            index, (file_path, song_name, mode, repeat_index, repeat_total) = item
            events.send(("start", index))
            try:
                task = SongTask(file_path, song_name, mode, context, repeat_index, repeat_total)
                song = prepare_native_song(task, prefetch_fg=False)
                inputs = song.gpu_inputs.as_search_inputs()

                def search(limit):
                    return executor.search(inputs, song.runtime.fg.fg_bundle_key, limit)

                first = search(LOADOUTS_PER_SONG_LIMIT)
                solved = finish_song(song, (first, search))
                events.send(("done", *store_solve(conn, solved, gears, minis, checkpoint=False)))
            except GpuFatalError as exc:
                events.send(("fatal", f"{type(exc).__name__}: {exc}"))
                return
            except Exception as exc:
                if stop.is_set() and is_stop_abort_exception(exc):
                    return
                events.send(("failed", f"{type(exc).__name__}: {exc}", traceback.format_exc()))
            if memory_release_requested():
                raise SystemExit(_EXIT_FOR_MEMORY)
    finally:
        tables.truncate_wal(conn)
        conn.close()
        executor.stop()


class _GpuClient:
    """One prepared song per message. A lease ends before physical replay or SQLite work."""

    def __init__(self, worker: int, calls, replies, stop) -> None:
        self._worker, self._calls, self._replies, self._stop = worker, calls, replies, stop
        self._sent = 0

    def search(self, inputs, bundle_key, limit):
        if self._stop.is_set():
            raise RuntimeError("GpuExecutor aborted: stop requested")
        self._sent += 1
        tag = (os.getpid(), self._sent)
        self._calls.put((self._worker, tag, inputs, bundle_key, limit))
        while True:
            try:
                reply_tag, result, error = self._replies.get(timeout=_POLL_S)
            except queue.Empty:
                if self._stop.is_set():
                    raise RuntimeError("GpuExecutor aborted: stop requested") from None
                continue
            if reply_tag != tag:
                continue  # the answer to a call of the worker this one replaced
            if error is None:
                return result
            fatal, message, remote_traceback = error
            raise (GpuFatalError if fatal else RuntimeError)(f"{message}\nGPU process {remote_traceback}")

    def stop(self) -> None:
        """Exit without waiting to send a call no GPU process will read (they left with the run's stop)."""
        self._calls.cancel_join_thread()


def _gpu_main(calls, replies, stop, leases: int) -> None:
    """One of the run's GPU processes: a GPU executor (its Taichi runtime) running the workers' calls it takes, one at a
    time, until the run stops. A call answers on its worker's reply queue: (tag, result, None) or (tag, None, (fatal,
    str(error), traceback))."""
    from gear_optimizer import settings
    from gear_optimizer.core.logging_config import configure_default_logging
    from gear_optimizer.core.output import suppress_stderr, suppress_stdout
    from gear_optimizer.gpu.executor import start_gpu_executor

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if not settings.output_enabled():
        suppress_stdout(True)
        suppress_stderr(True)
    configure_default_logging()
    executor = start_gpu_executor()
    executor.wait_ready()
    if leases > 1:
        # Parallelize across songs. A separate OpenMP team per lease competes with kernel submission.
        import numba

        numba.set_num_threads(1)

    def abort_on_stop() -> None:
        stop.wait()
        executor.request_abort("stop requested")

    threading.Thread(target=abort_on_stop, name="StopWatch", daemon=True).start()
    try:
        _serve(calls, replies, stop, lambda *job: _search_lease(executor, *job))
    finally:
        executor.stop()


def _search_lease(executor, inputs, bundle_key, limit):
    """Execute the full proof locally. Only the ranked page crosses back to the CPU worker."""
    from gear_optimizer.frontier.fg_cache import release_fg_response_song_memory
    from gear_optimizer.pipeline.song import SearchSong
    from gear_optimizer.pipeline.solve import run_exact_search

    song = SearchSong(inputs)
    song.runtime.fg.fg_bundle_key = bundle_key
    try:
        page, _ = run_exact_search(song, executor, limit)
        # A replay refill requests a larger exact page in a new lease. Never pickle a local closure.
        return page._replace(refill=None)
    finally:
        if song.runtime.fg.fg_response_scoring_bundle is not None:
            release_fg_response_song_memory(song.runtime.fg.fg_response_scoring_bundle.cache_key)


def _serve(calls, replies, stop, search) -> None:
    """Unpickle at most one next song while the current lease runs. Only this thread enters search."""
    for reply in replies:
        reply.cancel_join_thread()
    ready = queue.Queue(maxsize=1)
    consumed = threading.Event()
    consumed.set()

    def prefetch():
        while not stop.is_set():
            if not consumed.wait(_POLL_S):
                continue
            try:
                item = calls.get(timeout=_POLL_S)
            except queue.Empty:
                continue
            except Exception as exc:
                ready.put(exc)
                return
            consumed.clear()
            ready.put(item)

    threading.Thread(target=prefetch, name="SearchPrefetch", daemon=True).start()
    while not stop.is_set():
        try:
            item = ready.get(timeout=_POLL_S)
        except queue.Empty:
            continue
        if stop.is_set():
            return
        if isinstance(item, Exception):
            raise item
        consumed.set()
        worker, tag, inputs, bundle_key, limit = item
        try:
            answer = (tag, search(inputs, bundle_key, limit), None)
        except Exception as exc:
            answer = (tag, None, (is_fatal_gpu_error(exc), str(exc), traceback.format_exc()))
        replies[worker].put(answer)
