"""A run's queue solved by decoupled CPU solver workers backed by thin multi-slot GPU servers.

Each CPU worker owns a database connection and runs the full song lifecycle without importing Taichi: preparation
(once per song, with overlapped FG bundle prefetch), Base & FG exact branch-and-cut (dual cuts, DFS, dedup, winner
decoding), physical FG replay/materialization, canonicalization, and SQLite storage. Dedicated thin GPU server
processes own one Taichi/Vulkan runtime each with `GPU_SLOTS` resident song slots and execute only atomic GPU kernels
directly on their main thread, transferring arrays via per-worker `SharedMemory` arenas and named-pipe control RPCs.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import signal
import sys
import traceback
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import ExitStack
from multiprocessing.connection import wait
if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as WorkerConnection
else:
    from multiprocessing.connection import Connection as WorkerConnection
from multiprocessing.process import BaseProcess
from typing import Any

from gear_optimizer.domain.jobs import SongTask
from gear_optimizer.gpu.executor import GpuFatalError

logger = logging.getLogger(__name__)

# How long the parent waits for an event or an exit before it looks at the stop request again.
_POLL_S = 0.2
# A worker's exit code when it left to release memory (0: the queue ended, a stop request or a lost GPU).
_EXIT_FOR_MEMORY = 3
# Each thin multi-slot GPU server holds GPU_SLOTS=3 resident songs; up to 4 servers saturate a single GPU with far
# less RAM (~1.3 GiB host commit per runtime) and VRAM than coarse single-song leases.
_AUTO_LEASES = 4
_BYTES_PER_LEASE = 5 * 1024**3 // 2  # 2.5 GiB including the corresponding CPU solver workers
# How long a GPU process may take to finalize Taichi (persisting the offline kernel cache) once the run ends.
_GPU_EXIT_S = 60.0


def _pool_sizes(workers: int, gpu_leases: int = 0, memory_limit_bytes: int = 0, *, repeat_heavy: bool = False) -> tuple[int, int]:
    """Divide the worker budget between CPU solver workers and thin multi-slot GPU servers."""
    if gpu_leases < 0:
        raise ValueError("gpu_leases must be nonnegative")
    if not gpu_leases:
        gpu_leases = min(_AUTO_LEASES, max(1, (workers + 3) // 4))
        if repeat_heavy:
            gpu_leases = min(2, gpu_leases)
        if memory_limit_bytes:
            gpu_leases = min(gpu_leases, max(1, memory_limit_bytes // _BYTES_PER_LEASE))
    leases = min(gpu_leases, max(1, workers // 2))
    return max(1, workers - leases), leases


def _wait_gpu_servers_ready(
    gpus: list[BaseProcess],
    ready_pipes: list[Any],
    stop: Any,
    stop_requested: Callable[[], bool],
) -> tuple[list[Any], list[int]]:
    """Collect `(listener_address, n_slots)` from every started GPU server or raise `GpuFatalError`."""
    addrs: list[Any] = [None] * len(gpus)
    slots: list[int] = [0] * len(gpus)
    pending_idx = set(range(len(gpus)))
    try:
        while pending_idx:
            if not stop.is_set() and stop_requested():
                stop.set()
                return [], []
            by_handle: dict[Any, tuple[int, str]] = {}
            for idx in list(pending_idx):
                if gpus[idx].exitcode is not None:
                    raise GpuFatalError(f"GPU process {idx} exited during startup (exit code {gpus[idx].exitcode})")
                by_handle[ready_pipes[idx]] = (idx, "pipe")
                by_handle[gpus[idx].sentinel] = (idx, "exit")
            for handle in wait(list(by_handle), timeout=_POLL_S):
                idx, kind = by_handle[handle]
                if idx not in pending_idx:
                    continue
                if kind == "pipe":
                    try:
                        msg = handle.recv()
                    except (EOFError, BrokenPipeError, OSError) as exc:
                        raise GpuFatalError(f"GPU process {idx} closed startup pipe: {exc}") from exc
                    if msg[0] == "ready":
                        addrs[idx] = msg[1]
                        slots[idx] = int(msg[2])
                        pending_idx.remove(idx)
                    else:
                        raise GpuFatalError(f"GPU process {idx} failed startup: {msg[1]}\n{msg[2]}")
                else:
                    raise GpuFatalError(f"GPU process {idx} exited during startup (exit code {gpus[idx].exitcode})")
    finally:
        for pipe in ready_pipes:
            try:
                pipe.close()
            except OSError:
                pass
    return addrs, slots


class _PendingTasks:
    """Keep repeats on a warm worker when possible. Unclaimed tasks stay available to every worker."""

    def __init__(self, tasks: list[SongTask], workers: int):
        self.first: deque[int] = deque()
        self.repeats: OrderedDict[int, None] = OrderedDict()
        self.next_repeat: dict[int, int] = {}
        last = {}
        for i, task in enumerate(tasks):
            key = task.file_path, task.song_name, task.mode
            if workers > 1 and task.repeat_total > 1:
                if key in last:
                    self.next_repeat[last[key]] = i
                    self.repeats[i] = None
                else:
                    self.first.append(i)
                last[key] = i
            else:
                self.first.append(i)

    def take(self, previous: int | None) -> int | None:
        preferred = self.next_repeat.get(previous) if previous is not None else None
        if preferred is not None and preferred in self.repeats:
            del self.repeats[preferred]
            return preferred
        # Start a distinct solve before duplicating another worker's preparation.
        if self.first:
            return self.first.popleft()
        return self.repeats.popitem(last=False)[0] if self.repeats else None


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
    """Divide the worker budget between CPU solver workers and thin multi-slot GPU servers and return stored count.

    Each CPU worker gets a share of memory_limit_bytes (0: no limit): past it the worker leaves after its task and
    a new one takes its place. on_done(label, the board's best before, after) and on_failed(label) report each task; a
    task whose worker died fails. A stop request takes no further task and aborts searches in progress. Raises
    GpuFatalError when a GPU server is lost and RuntimeError when a worker died outside a task, after stopping the
    others."""
    pending = _PendingTasks(tasks, workers)
    # With at least four runs per input on average, most searches reuse GPU calls.
    workers, leases = _pool_sizes(
        workers, gpu_leases, memory_limit_bytes, repeat_heavy=len(pending.repeats) >= 3 * len(pending.first),
    )
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    # The run's processes call no BLAS: one OpenBLAS thread, where one per core commits ~0.7 GiB per process on import.
    from gear_optimizer import settings
    settings.configure_worker_blas()

    authkey = os.urandom(16)
    slot_pool = ctx.Queue()
    slot_pool.cancel_join_thread()
    gpus: list[BaseProcess] = []
    ready_readers: list[Any] = []
    for index in range(leases):
        ready_r, ready_w = ctx.Pipe(duplex=False)
        gpu = ctx.Process(
            target=_gpu_main, args=(index, ready_w, slot_pool, stop, authkey),
            name=f"SolveGpu-{index}", daemon=True,
        )
        gpu.start()
        ready_w.close()
        gpus.append(gpu)
        ready_readers.append(ready_r)

    running: dict[int, tuple[BaseProcess, WorkerConnection]] = {}  # worker -> (process, its pipe)
    working: dict[int, int] = {}  # worker -> the task it is solving
    completed: dict[int, int] = {}
    writers: deque[int] = deque()
    finished = stored = 0
    error: Exception | None = None
    server_addrs: list[Any] = []

    def spawn(worker: int) -> None:
        reader, writer = ctx.Pipe()
        process = ctx.Process(
            target=_worker_main,
            args=(worker, workers, writer, stop, memory_limit_bytes // workers,
                  tuple(server_addrs), slot_pool, authkey),
            name=f"SolveWorker-{worker}",
            daemon=True,
        )
        process.start()
        writer.close()
        running[worker] = (process, reader)

    def grant_write() -> None:
        # SQLite backs off on concurrent BEGIN IMMEDIATE. Hand off directly and
        # let the next writer proceed even if the current worker disconnected.
        while writers:
            try:
                running[writers[0]][1].send("write")
                return
            except (EOFError, BrokenPipeError, OSError):
                writers.popleft()

    def release_write(worker: int) -> None:
        if writers and writers[0] == worker:
            writers.popleft()
            grant_write()
        elif worker in writers:
            writers.remove(worker)

    def receive(worker: int, reader, event: tuple) -> None:
        nonlocal finished, stored, error
        kind = event[0]
        if kind == "write":
            writers.append(worker)
            if len(writers) == 1:
                grant_write()
            return
        release_write(worker)
        if kind == "ready":
            if not stop.is_set() and stop_requested():
                stop.set()
            index = None if stop.is_set() else pending.take(completed.pop(worker, None))
            if index is None:
                reader.send(None)
            else:
                working[worker] = index
                task = tasks[index]
                reader.send((task.file_path, task.song_name, task.mode, task.repeat_index, task.repeat_total))
        elif kind == "done":
            completed[worker] = working.pop(worker)
            on_done(tasks[completed[worker]].label, event[1], event[2])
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
                receive(worker, reader, reader.recv())
        except (EOFError, BrokenPipeError):
            pass  # the worker exited (POSIX: EOF, Windows: a broken pipe) and its events are all read

    def exited(worker: int) -> None:
        nonlocal finished, error
        process, reader = running[worker]
        drain(worker, reader)
        release_write(worker)
        del running[worker]
        completed.pop(worker, None)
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
        server_addrs, server_slots = _wait_gpu_servers_ready(gpus, ready_readers, stop, stop_requested)
        if not stop.is_set():
            max_slots = max(server_slots, default=0)
            # Round-robin across servers so light queues spread evenly across Vulkan queues.
            for slot_idx in range(max_slots):
                for srv_idx, n_slots in enumerate(server_slots):
                    if slot_idx < n_slots:
                        slot_pool.put((srv_idx, slot_idx))
            for worker in range(workers):
                spawn(worker)
        while running:
            if not stop.is_set() and stop_requested():
                stop.set()
            for index, gpu in enumerate(gpus):
                if gpu.exitcode is not None and not stop.is_set():
                    error = GpuFatalError(f"GPU process {index} exited (exit code {gpu.exitcode})")
                    stop.set()
            by_handle: dict[Any, tuple[int, str]] = {
                gpu.sentinel: (index, "gpu") for index, gpu in enumerate(gpus) if gpu.exitcode is None
            }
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


def _worker_main(
    worker: int,
    workers: int,
    events: Any,
    stop: Any,
    memory_limit_bytes: int,
    server_addrs: tuple[Any, ...],
    slot_pool: Any,
    authkey: bytes,
) -> None:
    """One pure-CPU solver worker: prepares songs, runs exact Base+FG BnC against a leased remote GPU slot
    (without importing Taichi), materializes FG traces, and writes canonical rows to SQLite."""
    from gear_optimizer import settings
    from gear_optimizer.core.cpu_affinity import pin_solve_worker
    from gear_optimizer.core.logging_config import configure_default_logging
    from gear_optimizer.core.memory import memory_release_requested, set_memory_watchdog_limit
    from gear_optimizer.core.output import suppress_stderr, suppress_stdout
    from gear_optimizer.data.game_export import load_catalog
    from gear_optimizer.domain.jobs import SharedRunContext
    from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
    from gear_optimizer.gpu.executor import is_stop_abort_exception
    from gear_optimizer.gamedata import stat_curves
    from gear_optimizer.pipeline.gpu_ipc import GpuPoolClient
    from gear_optimizer.frontier.fg_cache import release_fg_response_song_memory
    from gear_optimizer.pipeline.prepare import prepare_native_song
    from gear_optimizer.pipeline.repeat_search import RepeatSearch
    from gear_optimizer.pipeline.solve import finish_song, run_exact_search
    from gear_optimizer.pipeline.storing import store_solve
    from gear_optimizer.store import schema, tables

    # Ctrl+C reaches every process of the console: the parent turns it into the stop event the worker watches.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if not settings.output_enabled():
        suppress_stdout(True)
        suppress_stderr(True)
    configure_default_logging()
    pin_solve_worker(worker, workers)
    if workers > 1:
        # Parallelize across songs across CPU workers so OpenMP teams do not oversubscribe cores.
        from gear_optimizer.core.jit_setup import set_num_threads

        set_num_threads(1)
    paths = settings.paths()
    catalog = load_catalog(paths.game_export)
    gears, minis = catalog.gears, catalog.minis
    context = SharedRunContext(curves=stat_curves(), gears=gears, minis=minis)
    set_memory_watchdog_limit(memory_limit_bytes)
    if stop.is_set():
        return
    try:
        gpu_client = GpuPoolClient(worker, server_addrs, slot_pool, stop, authkey)
    except Exception as exc:
        if stop.is_set() and is_stop_abort_exception(exc):
            return
        raise

    def request_write() -> None:
        events.send(("write",))
        if events.recv() != "write":
            raise RuntimeError("unexpected response to a write request")

    repeats = None
    conn = schema.connect(paths.database, write=True)
    try:
        while not stop.is_set():
            events.send(("ready",))
            item = events.recv()
            if item is None:
                return
            file_path, song_name, mode, repeat_index, repeat_total = item
            try:
                task = SongTask(file_path, song_name, mode, context, repeat_index, repeat_total)
                song = prepare_native_song(task, prefetch_fg=True)

                if repeats is not None and (repeat_total <= 1 or not repeats.matches(song)):
                    release_fg_response_song_memory(repeats.bundle)
                    repeats = None
                if repeats is None and repeat_total > 1:
                    repeats = RepeatSearch(song)

                def run_search(limit: int):
                    with ExitStack() as stack:
                        proxy = (repeats.backend(gpu_client, stack, stop) if repeats is not None
                                 else stack.enter_context(gpu_client.lease_slot()))
                        page, _ = run_exact_search(song, proxy, limit)
                        # A replay refill re-acquires a slot cleanly; never invoke a released slot proxy.
                        return page._replace(refill=None)

                first = run_search(LOADOUTS_PER_SONG_LIMIT)
                solved = finish_song(song, (first, run_search), repeat_cache=repeats)
                scores = store_solve(conn, solved, gears, minis, checkpoint=False, request_write=request_write)
                events.send(("done", *scores))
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
        gpu_client.close()


def _gpu_main(server_idx: int, ready_conn: Any, slot_pool: Any, stop: Any, authkey: bytes) -> None:
    """Dedicated thin GPU server process running atomic Taichi kernels directly on its main thread."""
    from gear_optimizer import settings
    from gear_optimizer.core.logging_config import configure_default_logging
    from gear_optimizer.core.output import suppress_stderr, suppress_stdout
    from gear_optimizer.pipeline.gpu_ipc import serve_gpu_process

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if not settings.output_enabled():
        suppress_stdout(True)
        suppress_stderr(True)
    configure_default_logging()
    serve_gpu_process(server_idx, ready_conn, slot_pool, stop, authkey)
