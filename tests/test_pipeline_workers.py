"""The run's worker pool (pipeline.workers.solve_queue) with stand-in workers and host-side GPU IPC tests:
a task's song name scripts what its worker does ("ok:<best after>", "gpu:<best after>", "fail", "crash",
"crash_in_slot", "memory:<best after>", "fatal", "wait"); plus the shared-memory GPU server loop (`serve_gpu_loop`,
`GpuPoolClient`, orphan-slot recovery, overflow shared memory, slot-affinity scheduling, and epoch rehydration)."""

from __future__ import annotations

import multiprocessing
from multiprocessing.connection import Listener
import os
import threading
import traceback

import numpy as np
import pytest

from gear_optimizer.core.timing_modes import NON_PRECISE, PRECISE
from gear_optimizer.domain.jobs import SharedRunContext, SongTask
from gear_optimizer.gpu.executor import GpuFatalError, is_fatal_gpu_error, is_stop_abort_exception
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
                    meta, out = proxy._call_op("square", int(value), (np.array([int(value)], dtype=np.int32),))
                    events.send(("done", 0, int(out[0][0])))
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


def _host_dispatch(conn, req, shm, slot_owner, reply_overflows):
    op, slot = req[0], req[1]
    if op == "acquire":
        slot_owner[slot] = conn
        return ("ok", (0, None, None, None, None), [], None)
    if op == "release":
        if slot_owner[slot] is conn:
            slot_owner[slot] = None
        return ("ok", None, [], None)
    _epoch, meta, in_specs, in_ov_name = req[2], req[3], req[4], req[5]
    in_arrs, in_ov = gpu_ipc._view_arrays(shm, in_specs, in_ov_name, copy=False) if in_specs else ([], None)
    try:
        if op == "square":
            out = (in_arrs[0] * in_arrs[0]).astype(np.int32)
            out_specs, out_ov = gpu_ipc._pack_arrays(shm, (out,))
            if out_ov is not None:
                reply_overflows[conn] = out_ov
            return ("ok", None, out_specs, out_ov.name if out_ov is not None else None)
        if op == "echo":
            out_specs, out_ov = gpu_ipc._pack_arrays(shm, (in_arrs[0].copy(),))
            if out_ov is not None:
                reply_overflows[conn] = out_ov
            return ("ok", meta, out_specs, out_ov.name if out_ov is not None else None)
        if op == "fail":
            raise ValueError(meta)
        if op == "lost":
            raise RuntimeError("Vulkan device lost")
        if op == "rehydrate":
            return ("rehydrate", int(meta))
        raise ValueError(f"unknown op {op}")
    except Exception as exc:
        return ("err", (is_fatal_gpu_error(exc), str(exc), traceback.format_exc()))
    finally:
        gpu_ipc._safe_close_shm(in_ov, unlink=False)


def _host_gpu(server_idx, ready_conn, slot_pool, stop, authkey):
    """A GPU server main without Taichi."""
    listener = Listener(authkey=authkey)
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


def test_write_grant_survives_worker_death(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["crash_writing", "write:2", "write:3"], workers_count=3)
    assert failed == [f"crash_writing ({PRECISE})"]
    assert stored == 2 and [after for _, _, after in done] == [2, 3]


def test_repeat_pool_preserves_memory_cap_and_explicit_lease_count():
    assert workers._pool_sizes(16, repeat_heavy=True) == (14, 2)
    assert workers._pool_sizes(16, memory_limit_bytes=1, repeat_heavy=True) == (15, 1)
    assert workers._pool_sizes(16, gpu_leases=4, repeat_heavy=True) == (12, 4)


def test_repeats_prefer_the_warm_worker_but_remain_available_after_a_crash():
    context = SharedRunContext(curves={}, gears={}, minis={})
    tasks = [SongTask("a.txt", "A", mode, context, repeat, 3)
             for mode in (PRECISE, NON_PRECISE) for repeat in range(1, 4)]
    pending = workers._PendingTasks(tasks, 2)
    assert pending.take(None) == 0
    assert pending.take(None) == 3
    assert pending.take(3) == 4
    assert pending.take(None) == 1  # replacement for worker zero
    assert pending.take(4) == 5
    assert pending.take(5) == 2  # idle worker takes the last repeat
    assert pending.take(1) is None

    single = workers._PendingTasks(tasks[::2] + tasks[1::2], 1)
    assert [single.take(i - 1) for i in range(6)] == list(range(6))


def test_every_task_is_solved_and_reported_with_its_boards_best(monkeypatch):
    stored, done, failed = _run(monkeypatch, ["ok:1", "ok:2", "ok:3", "ok:4", "ok:5"])
    assert stored == 5 and failed == []
    assert done == [(f"ok:{n} ({PRECISE})", 0, n) for n in range(1, 6)]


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
    listener = Listener(authkey=authkey)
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


def test_gpu_ipc_routes_results_errors_and_overflow_shared_memory(ipc_server, monkeypatch):
    first, second, _stop = ipc_server
    with first.lease_slot() as p0, second.lease_slot() as p1:
        _, out0 = p0._call_op("square", None, (np.array([3, 7], dtype=np.int32),))
        _, out1 = p1._call_op("square", None, (np.array([5], dtype=np.int32),))
        np.testing.assert_array_equal(out0[0], [9, 49])
        np.testing.assert_array_equal(out1[0], [25])

        # Exercise one-shot overflow SharedMemory in both request and reply directions (> _ARENA_BYTES).
        big = np.arange(gpu_ipc._ARENA_BYTES // 4 + 256, dtype=np.int32)
        meta, echoed = p0._call_op("echo", "overflow-ok", (big,))
        assert meta == "overflow-ok"
        np.testing.assert_array_equal(echoed[0], big)
        # Subsequent normal call must release the server's reply overflow cleanly and succeed.
        _, out2 = p0._call_op("square", None, (np.array([6], dtype=np.int32),))
        np.testing.assert_array_equal(out2[0], [36])

        with pytest.raises(RuntimeError, match=r"bad chart\nGPU process Traceback[\s\S]*ValueError: bad chart"):
            p0._call_op("fail", "bad chart")
        with pytest.raises(GpuFatalError, match="Vulkan device lost"):
            p0._call_op("lost", None)
        with pytest.raises(gpu_ipc._RehydrateNeeded) as reh:
            p0._call_op("rehydrate", 9)
        assert reh.value.new_epoch == 9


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

    monkeypatch.setattr(device, "_timeline_key", ("other",))
    monkeypatch.setattr(device, "_pincer_dp_key", ("requested",))
    with pytest.raises(RuntimeError, match="resident"):
        device.ensure_pincer_base_dp(("requested",), None)
    monkeypatch.setattr(device, "_timeline_key", None)
    with pytest.raises(RuntimeError, match="resident"):
        device.ensure_pincer_base_dp(("requested",), None)
    with pytest.raises(RuntimeError, match="key"):
        device.ensure_pincer_base_dp(None, None)


@pytest.mark.parametrize("count,sizes", [(1, (1, 1)), (2, (1, 1)), (4, (3, 1)), (6, (4, 2)), (12, (9, 3)), (16, (12, 4))])
def test_worker_budget_reserves_one_client_per_gpu_lease(count, sizes):
    assert workers._pool_sizes(count) == sizes


def test_auto_leases_consider_memory_and_explicit_leases_preserve_client_capacity():
    assert workers._pool_sizes(16, memory_limit_bytes=8 * 1024**3) == (13, 3)
    assert workers._pool_sizes(16, memory_limit_bytes=1) == (15, 1)
    assert workers._pool_sizes(16, gpu_leases=5) == (11, 5)
    assert workers._pool_sizes(16, gpu_leases=12) == (8, 8)
    with pytest.raises(ValueError, match="gpu_leases"):
        workers._pool_sizes(16, gpu_leases=-1)
