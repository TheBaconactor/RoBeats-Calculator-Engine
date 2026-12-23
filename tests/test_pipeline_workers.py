"""The run's worker pool (pipeline.workers.solve_queue) with stand-in workers and host-side GPU IPC tests:
a task's song name scripts what its worker does ("ok:<best after>", "gpu:<best after>", "fail", "crash",
"crash_in_slot", "memory:<best after>", "fatal", "wait"); plus the shared-memory GPU server loop (`serve_gpu_loop`,
`GpuPoolClient`, orphan-slot recovery, inline overflow, slot-affinity scheduling, and epoch rehydration)."""

from __future__ import annotations

from contextlib import ExitStack
import multiprocessing
import os
import socket
import threading

import numpy as np
import pytest

from gear_optimizer.core.timing_modes import NON_PRECISE, PRECISE
from gear_optimizer.domain.jobs import SharedRunContext, SongTask
from gear_optimizer.gpu.executor import GpuFatalError, is_stop_abort_exception
from gear_optimizer.pipeline import gpu_ipc, workers


def _scripted_worker(worker, workers_total, events, stop, memory_limit_bytes, server_addrs, slot_pool, authkey):
    """A worker main that plays each task's script instead of solving it."""
    if stop.is_set():
        return
    try:
        client = gpu_ipc.GpuPoolClient(worker, server_addrs, slot_pool, stop, authkey)
    except Exception as exc:
        if stop.is_set() and is_stop_abort_exception(exc):
            return
        raise
    try:
        while not stop.is_set():
            events.send(("ready",))
            item = events.recv()
            if item is None:
                return
            _file_path, script, *_rest = item
            kind, _, value = script.partition(":")
            if kind in ("write", "crash_writing"):
                events.send(("write",))
                assert events.recv() == "write"
                if kind == "crash_writing":
                    os._exit(1)
                kind = "ok"
            if kind == "ok":
                events.send(("done", 0, int(value)))
            elif kind == "gpu":  # the best after, squared on the GPU server via SharedMemory
                with client.lease_slot() as proxy:
                    out = proxy._call_op("square", np.array([int(value)], dtype=np.int32))
                    events.send(("done", 0, int(out[0])))
            elif kind == "fail":
                events.send(("failed", "ValueError: bad chart", "Traceback"))
            elif kind == "crash":
                os._exit(1)
            elif kind == "crash_in_slot":
                with client.lease_slot():
                    os._exit(1)
            elif kind == "memory":
                events.send(("done", 0, int(value)))
                raise SystemExit(workers._EXIT_FOR_MEMORY)
            elif kind == "fatal":
                events.send(("fatal", "GpuFatalError: device lost"))
                return
            else:  # "wait": until the run is stopped
                stop.wait(30)
                return
    finally:
        client.close()


def _broken_worker(worker, workers_total, events, stop, memory_limit_bytes, server_addrs, slot_pool, authkey):
    raise RuntimeError("cannot start")


def _host_dispatch(conn, req, shm, slot_owner):
    op, slot = req[:2]
    if op == "acquire":
        slot_owner[slot] = conn
        return ("ok", (0, None, None, None, None))
    if op == "release":
        slot_owner[slot] = None
        return ("ok", None)
    _, args = gpu_ipc._decode(req[3], shm, copy=False)
    if op == "square":
        return ("ok", gpu_ipc._encode(args * args, shm))
    if op == "echo":
        return ("ok", gpu_ipc._encode(args, shm))
    if op == "fail":
        raise ValueError(args)
    if op == "lost":
        raise RuntimeError("Vulkan device lost")
    if op == "rehydrate":
        return ("rehydrate", int(args))
    raise ValueError(f"unknown op {op}")


def _host_gpu(server_idx, ready_conn, slot_pool, stop, authkey):
    """A GPU server main without Taichi."""
    listener = gpu_ipc.gpu_listener(authkey)
    ready_conn.send(("ready", listener.address, 2))
    ready_conn.close()
    gpu_ipc.serve_gpu_loop(server_idx, 2, listener, slot_pool, stop, _host_dispatch)


def _dead_gpu(server_idx, ready_conn, slot_pool, stop, authkey):
    ready_conn.close()
    os._exit(1)


def _run(monkeypatch, scripts, *, workers_count=2, stop_after=None, main=_scripted_worker, gpu=_host_gpu):
    monkeypatch.setattr(workers, "_worker_main", main)
    monkeypatch.setattr(workers, "_gpu_main", gpu)
    context = SharedRunContext(curves={}, gears={}, minis={})
    tasks = [SongTask(f"{i}.txt", script, PRECISE, context) for i, script in enumerate(scripts)]
    done, failed = [], []

    def on_done(label, before, after):
        done.append((label, before, after))

    stored = workers.solve_queue(
        tasks, workers=workers_count, memory_limit_bytes=0,
        stop_requested=lambda: stop_after is not None and len(done) >= stop_after,
        on_done=on_done, on_failed=failed.append,
    )
    return stored, sorted(done), sorted(failed)


@pytest.mark.skipif(os.name != "posix", reason="Only Unix sockets queue connects before accept")
def test_gpu_listener_queues_worker_startup_burst():
    # Connect before the server accepts the first worker. Authentication happens at accept.
    with gpu_ipc.gpu_listener(os.urandom(16)) as listener, ExitStack() as connections:
        for _ in range(4):
            client = connections.enter_context(socket.socket(socket.AF_UNIX))
            client.setblocking(False)
            client.connect(listener.address)


def test_write_grant_survives_worker_death(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["crash_writing", "write:2", "write:3"], workers_count=3)
    assert failed == [f"crash_writing ({PRECISE})"]
    assert stored == 2 and [after for _, _, after in done] == [2, 3]


def test_every_task_is_solved_and_reported_with_its_boards_best(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["ok:1", "ok:2", "ok:3", "ok:4", "ok:5"])
    assert stored == 5 and failed == []
    assert done == [(f"ok:{n} ({PRECISE})", 0, n) for n in range(1, 6)]


def test_identical_tasks_each_execute_on_the_gpu_server(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["gpu:7"] * 3)
    assert stored == 3 and not failed
    assert done == [(f"gpu:7 ({PRECISE})", 0, 49)] * 3


def test_a_failed_task_is_reported_and_the_queue_goes_on(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["ok:1", "fail", "ok:2"])
    assert stored == 2 and failed == [f"fail ({PRECISE})"]


def test_a_worker_that_left_for_memory_is_replaced(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["memory:1", "memory:2", "ok:3", "ok:4"], workers_count=1)
    assert stored == 4 and failed == []


def test_a_task_whose_worker_died_fails_and_a_new_worker_goes_on(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["crash", "ok:1", "ok:2"], workers_count=1)
    assert stored == 2 and failed == [f"crash ({PRECISE})"]


def test_a_worker_crashing_inside_a_gpu_slot_returns_the_slot_to_the_pool(monkeypatch):
    stored, done, failed = _run(
        monkeypatch, ["crash_in_slot", "crash_in_slot", "gpu:3", "gpu:4", "gpu:5"], workers_count=2,
    )
    assert stored == 3 and failed == [f"crash_in_slot ({PRECISE})", f"crash_in_slot ({PRECISE})"]
    assert sorted(after for _label, _before, after in done) == [9, 16, 25]


def test_a_stop_request_takes_no_further_task(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["ok:1", "wait", "ok:2", "ok:3"], workers_count=3, stop_after=1)
    assert stored < 4 and failed == []


def test_a_lost_gpu_stops_the_run(monkeypatch):
    with pytest.raises(GpuFatalError, match="device lost"):
        _run(monkeypatch, ["fatal", "wait", "ok:1"], workers_count=3)


def test_a_worker_that_cannot_start_ends_the_run(monkeypatch):
    with pytest.raises(RuntimeError, match="died outside a task"):
        _run(monkeypatch, ["ok:1"], workers_count=1, main=_broken_worker)


def test_every_worker_reaches_the_gpu_processes(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["gpu:1", "gpu:2", "gpu:3", "memory:4", "gpu:5"], workers_count=3)
    assert stored == 5 and failed == []
    assert sorted(after for _label, _before, after in done) == [1, 4, 4, 9, 25]


def test_a_gpu_process_that_exits_stops_the_run(monkeypatch):
    with pytest.raises(GpuFatalError, match=r"GPU process \d"):
        _run(monkeypatch, ["wait", "wait"], workers_count=2, gpu=_dead_gpu)


@pytest.fixture
def ipc_server():
    """A host-side GPU IPC server loop serving two clients over named pipes + SharedMemory."""
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    slot_pool = ctx.Queue()
    for s in range(2):
        slot_pool.put((0, s))
    authkey = os.urandom(16)
    listener = gpu_ipc.gpu_listener(authkey)
    server = threading.Thread(
        target=gpu_ipc.serve_gpu_loop,
        args=(0, 2, listener, slot_pool, stop, _host_dispatch),
        daemon=True,
    )
    server.start()
    c0 = gpu_ipc.GpuPoolClient(0, (listener.address,), slot_pool, stop, authkey)
    c1 = gpu_ipc.GpuPoolClient(1, (listener.address,), slot_pool, stop, authkey)
    yield c0, c1, stop
    stop.set()
    c0.close()
    c1.close()
    server.join(5)


def test_gpu_ipc_routes_results_errors_and_mixed_buffers(ipc_server):
    first, second, _stop = ipc_server
    with first.lease_slot() as p0, second.lease_slot() as p1:
        np.testing.assert_array_equal(p0._call_op("square", np.array([3, 7])), [9, 49])
        np.testing.assert_array_equal(p1._call_op("square", np.array([5])), [25])

        # Mix a shared buffer, a strided input, and an oversized inline buffer.
        big = np.arange(gpu_ipc._ARENA_BYTES // 4 + 256, dtype=np.int32)
        data = (big[:4096], big[:20:2], big)
        echoed = p0._call_op("echo", data)
        squared = p0._call_op("square", np.arange(4096, dtype=np.int32))
        np.testing.assert_array_equal(squared, np.arange(4096) ** 2)
        for original, actual in zip(data, echoed, strict=True):
            np.testing.assert_array_equal(actual, original)

        with pytest.raises(RuntimeError, match=r"bad chart\nGPU process Traceback[\s\S]*ValueError: bad chart"):
            p0._call_op("fail", "bad chart")
        with pytest.raises(GpuFatalError, match="Vulkan device lost"):
            p0._call_op("lost", None)
        with pytest.raises(gpu_ipc._RehydrateNeeded) as reh:
            p0._call_op("rehydrate", 9)
        assert reh.value.new_epoch == 9


def test_failed_prefetch_leaves_next_gpu_lease_usable(ipc_server):
    client, _, _ = ipc_server

    def fail_prefetch():
        raise OSError("FG prefetch failed")

    with pytest.raises(OSError, match="FG prefetch failed"):
        with client.lease_slot() as proxy:
            proxy._call_op("echo", "first", on_submitted=fail_prefetch)
    with client.lease_slot() as proxy:
        assert proxy._call_op("echo", "second") == "second"

    # A concurrent device loss must still stop the worker.
    with pytest.raises(GpuFatalError, match="Vulkan device lost") as lost:
        with client.lease_slot() as proxy:
            proxy._call_op("lost", None, on_submitted=fail_prefetch)
    assert isinstance(lost.value.__context__, OSError)


def test_a_stop_ends_gpu_ipc_with_stop_abort(ipc_server):
    first, _second, stop = ipc_server
    stop.set()
    with pytest.raises(RuntimeError) as raised:
        with first.lease_slot():
            pass
    assert is_stop_abort_exception(raised.value)


def test_slot_affinity_picker_prefers_control_then_hot_pincer_slot_with_starvation_bound():
    pick = gpu_ipc._pick_next_request
    # Control op always runs first.
    pending = [(None, ("pincer_scan", 1), 0), (None, ("acquire", 0), 0)]
    assert pick(pending, active_pincer_slot=1) == 1
    # Hot pincer slot preferred over cold slot when oldest is not starving.
    pending = [(None, ("pincer_scan", 0), 1), (None, ("pincer_scan", 1), 0)]
    assert pick(pending, active_pincer_slot=1) == 1
    # Starvation bound forces oldest item once age reaches _MAX_STARVE_AGE.
    pending = [(None, ("pincer_scan", 0), gpu_ipc._MAX_STARVE_AGE), (None, ("pincer_scan", 1), 0)]
    assert pick(pending, active_pincer_slot=1) == 0


def test_pincer_rejects_a_mismatched_or_lost_resident_timeline(monkeypatch):
    from gear_optimizer.gpu import device

    monkeypatch.setattr(device.slot_state(0), "timeline_key", ("other",))
    monkeypatch.setattr(device, "_pincer_dp_key", ("requested",))
    with pytest.raises(RuntimeError, match="resident"):
        device.ensure_pincer_base_dp(("requested",), None)
    monkeypatch.setattr(device.slot_state(0), "timeline_key", None)
    with pytest.raises(RuntimeError, match="resident"):
        device.ensure_pincer_base_dp(("requested",), None)
    with pytest.raises(RuntimeError, match="key"):
        device.ensure_pincer_base_dp(None, None)


@pytest.mark.parametrize("count,sizes", [(1, (1, 1)), (2, (1, 1)), (4, (3, 1)), (6, (4, 2)), (12, (9, 3)), (16, (13, 3))])
def test_worker_budget_reserves_one_client_per_gpu_lease(count, sizes):
    assert workers._pool_sizes(count) == sizes


def test_auto_leases_consider_memory_and_explicit_leases_preserve_client_capacity():
    assert workers._pool_sizes(16, memory_limit_bytes=8 * 1024**3) == (13, 3)
    assert workers._pool_sizes(16, memory_limit_bytes=1) == (15, 1)
    assert workers._pool_sizes(16, gpu_leases=4) == (12, 4)
    assert workers._pool_sizes(16, gpu_leases=5) == (11, 5)
    assert workers._pool_sizes(16, gpu_leases=12) == (8, 8)
    with pytest.raises(ValueError, match="gpu_leases"):
        workers._pool_sizes(16, gpu_leases=-1)
