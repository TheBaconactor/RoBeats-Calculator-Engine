import contextvars
import gc
import queue
import threading
import types
import weakref

import pytest

from gear_optimizer.gpu import executor as gpu_executor
from gear_optimizer.gpu.executor import GpuExecutor, GpuFatalError, GpuServiceTimeoutError, is_fatal_gpu_error


@pytest.fixture
def gpu(monkeypatch):
    """The executor's GPU init and finalize stubbed: records which thread ran them."""
    seen: dict = {"finalized_on": []}
    monkeypatch.setattr(gpu_executor, "_init_gpu", lambda: seen.setdefault("init_on", threading.current_thread().name))
    monkeypatch.setattr(gpu_executor, "_finalize_gpu", lambda: seen["finalized_on"].append(threading.current_thread().name))
    monkeypatch.delenv("ROBEATSMETA_OPTIMIZER_SERVICE_MODE", raising=False)
    return seen


def test_calls_run_in_order_on_the_owner_thread_which_finalizes_the_gpu_on_stop(gpu):
    executor = GpuExecutor()
    executor.start()
    try:
        assert [executor.call(lambda i: (i, threading.current_thread().name), i) for i in range(3)] == [
            (i, "GpuExecutorThread") for i in range(3)]
        with pytest.raises(ValueError, match="bad input"):  # the call's own exception
            executor.call(lambda: (_ for _ in ()).throw(ValueError("bad input")))
        assert executor.call(lambda: "next") == "next"
    finally:
        executor.stop()
    assert gpu["init_on"] == "GpuExecutorThread" and gpu["finalized_on"] == ["GpuExecutorThread"]
    assert not executor.is_running


def test_reverse_lookup_rejects_a_second_gpu_owner(gpu, monkeypatch):
    executor = GpuExecutor()
    monkeypatch.setattr(gpu_executor, "_executor", executor)
    executor.start()
    try:
        with pytest.raises(RuntimeError, match="GPU owner thread"):
            gpu_executor.assert_lookup_owner()
        executor.call(gpu_executor.assert_lookup_owner)
    finally:
        executor.stop()
    gpu_executor.assert_lookup_owner()


def test_on_submitted_runs_on_owner_thread_with_caller_contextvars(gpu, tmp_path):
    from gear_optimizer.frontier.cache_scope import frontier_cache_is_ephemeral, temporary_frontier_cache_scope

    observed = {}

    def fn(value, *, on_submitted=None):
        assert on_submitted is not None
        on_submitted()
        return value * 2

    executor = GpuExecutor()
    executor.start()
    try:
        with temporary_frontier_cache_scope(tmp_path):
            result = executor.call(
                fn,
                21,
                on_submitted=lambda: observed.update(
                    ephemeral=frontier_cache_is_ephemeral(),
                    thread=threading.current_thread().name,
                ),
            )
    finally:
        executor.stop()
    assert result == 42
    assert observed == {"ephemeral": True, "thread": "GpuExecutorThread"}


@pytest.mark.parametrize("fail", [False, True])
def test_idle_executor_releases_the_completed_request_context(gpu, monkeypatch, fail):
    request_context = contextvars.ContextVar("request_context")
    idle = threading.Event()

    class Request:
        pass

    class CallQueue(queue.SimpleQueue):
        def get(self):
            if self.empty():
                idle.set()
            return super().get()

    def run():
        assert request_context.get() is not None
        if fail:
            raise ValueError("ordinary call error")

    def submit():
        request = Request()
        token = request_context.set(request)
        ref = weakref.ref(request)
        try:
            if fail:
                with pytest.raises(ValueError, match="ordinary call error"):
                    executor.call(run)
            else:
                executor.call(run)
        finally:
            request_context.reset(token)
        return ref

    monkeypatch.setattr(gpu_executor, "queue", types.SimpleNamespace(SimpleQueue=CallQueue))
    executor = GpuExecutor()
    executor.start()
    try:
        assert idle.wait(timeout=2)
        idle.clear()
        ref = submit()
        assert idle.wait(timeout=2)
        gc.collect()
        assert ref() is None
    finally:
        executor.stop()


def test_gpu_owner_translates_driver_failure_before_returning_it(gpu):
    def driver_call():
        raise RuntimeError("[Vulkan] device lost")

    executor = GpuExecutor()
    executor.start()
    try:
        with pytest.raises(GpuFatalError, match="device lost") as error:
            executor.call(driver_call)
        assert isinstance(error.value.__cause__, RuntimeError)
    finally:
        executor.stop()


def test_a_failed_gpu_init_is_fatal_and_stops_the_executor(gpu, monkeypatch):
    def init():
        raise RuntimeError("no Vulkan device")

    monkeypatch.setattr(gpu_executor, "_init_gpu", init)
    executor = GpuExecutor()
    executor.start()
    with pytest.raises(GpuFatalError, match="no Vulkan device"):
        executor.call(lambda: "never runs")
    assert not executor.is_running and gpu["finalized_on"] == []


def test_an_abort_stops_the_call_in_progress_and_refuses_queued_calls_until_the_next_start(gpu):
    executor = GpuExecutor()
    executor.start()
    try:
        def ga(abort_requested):
            executor.request_abort("stop requested")
            if abort_requested():
                raise RuntimeError("GpuExecutor aborted: before GPU-native GA generation 3")

        with pytest.raises(RuntimeError, match="GpuExecutor aborted: before GPU-native GA generation 3"):
            executor.call(ga, executor.abort_requested)
        with pytest.raises(RuntimeError, match="GpuExecutor aborted: stop requested"):
            executor.call(lambda: pytest.fail("an aborted executor ran a call"))
    finally:
        executor.stop()
    executor.start()
    try:
        assert executor.call(lambda: "runs again") == "runs again"
    finally:
        executor.stop()


def test_under_the_service_a_stuck_call_is_fatal_and_stops_the_process(gpu, monkeypatch):
    stopped, release = [], threading.Event()
    monkeypatch.setenv("ROBEATSMETA_OPTIMIZER_SERVICE_MODE", "1")
    monkeypatch.setattr(gpu_executor, "_CALL_TIMEOUT_S", 0.2)
    monkeypatch.setattr(gpu_executor, "_stop_this_process", stopped.append)

    def stuck():
        release.wait(5)

    executor = GpuExecutor()
    executor.start()
    try:
        with pytest.raises(GpuServiceTimeoutError, match="GPU call stuck timed out after 0.2s"):
            executor.call(stuck)
        assert stopped == ["GPU call stuck timed out after 0.2s"]
    finally:
        release.set()
        executor.stop()


def test_callback_timeout_does_not_trigger_the_service_watchdog(gpu, monkeypatch):
    monkeypatch.setenv("ROBEATSMETA_OPTIMIZER_SERVICE_MODE", "1")
    monkeypatch.setattr(gpu_executor, "_stop_this_process", lambda message: pytest.fail(message))

    def fail(*, message):
        raise TimeoutError(message)

    executor = GpuExecutor()
    executor.start()
    try:
        with pytest.raises(TimeoutError, match="upstream timeout"):
            executor.call(fail, message="upstream timeout")
        assert executor.call(lambda: 42) == 42
    finally:
        executor.stop()


def test_standalone_runs_wait_for_a_slow_call(gpu, monkeypatch):
    monkeypatch.setattr(gpu_executor, "_CALL_TIMEOUT_S", 0.05)
    monkeypatch.setattr(gpu_executor, "_stop_this_process", lambda message: pytest.fail(message))
    executor = GpuExecutor()
    executor.start()
    try:
        assert executor.call(lambda: threading.Event().wait(0.3) or "done") == "done"
    finally:
        executor.stop()


def test_fatal_gpu_errors_are_the_engines_own_or_a_lost_device_anywhere_in_the_chain():
    try:
        try:
            raise RuntimeError("[Vulkan] VK_ERROR_DEVICE_LOST: device lost")
        except RuntimeError as driver_error:
            raise ValueError("GA batch failed") from driver_error
    except ValueError as exc:
        chained = exc
    assert is_fatal_gpu_error(GpuServiceTimeoutError("GPU call _ga_turn timed out after 240.0s"))
    assert is_fatal_gpu_error(chained)
    assert not is_fatal_gpu_error(RuntimeError("GpuExecutor aborted: stop requested"))


def test_starting_the_gpu_starts_the_executor(monkeypatch):
    import sys

    started = []
    # No real GPU: a started executor would keep initializing Taichi after the test, racing later tests' resets.
    monkeypatch.setattr(gpu_executor, "get_gpu_executor", lambda: types.SimpleNamespace(start=lambda: started.append(1)))
    monkeypatch.setattr(sys, "platform", "linux")  # macOS would materialize Taichi here first
    gpu_executor.start_gpu_executor()
    assert started == [1]


def _inputs():
    return types.SimpleNamespace(timed_song=types.SimpleNamespace(timeline_key=("test",)), curves=None, color_flags={})


@pytest.fixture
def eval_calls(monkeypatch):
    """gpu.exact_search.eval_genomes around a stubbed evaluator: its outcomes in order, and the resets between them."""
    from gear_optimizer.gpu import device, exact_search

    calls = types.SimpleNamespace(outcomes=[], runs=0, resets=[])

    def run(_slot, _flags, _genomes, _min_floor, abort_requested, _on_submitted):
        calls.runs += 1
        outcome = calls.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(exact_search, "_prepare_eval_device", lambda *_: None)
    monkeypatch.setattr(exact_search, "eval_genomes_resident", run)
    monkeypatch.setattr(device, "hard_reset", calls.resets.append)
    monkeypatch.setattr(exact_search, "build_or_load_timeline_frontier_payload", lambda _song, _curves: types.SimpleNamespace(payload=None))
    return calls


def test_a_vulkan_semaphore_failure_restarts_eval_on_a_fresh_runtime(eval_calls):
    from gear_optimizer.gpu.exact_search import eval_genomes

    import numpy as np

    packed = np.arange(14, dtype=np.int32).reshape(1, 14)
    eval_calls.outcomes = [RuntimeError("RHI Error: failed to create semaphore"), packed]
    result, stats = eval_genomes(_inputs(), None, lambda: False)
    np.testing.assert_array_equal(result, packed[:, :7])
    np.testing.assert_array_equal(stats, packed[:, 7:])
    assert eval_calls.runs == 2 and len(eval_calls.resets) == 1


def test_a_second_vulkan_failure_and_any_other_failure_reach_the_caller(eval_calls):
    from gear_optimizer.gpu.exact_search import eval_genomes

    failure = RuntimeError("failed to create semaphore")
    eval_calls.outcomes = [failure, failure]
    with pytest.raises(RuntimeError, match="semaphore"):
        eval_genomes(_inputs(), None, lambda: False)
    eval_calls.outcomes = [ValueError("no")]
    with pytest.raises(ValueError, match="no"):
        eval_genomes(_inputs(), None, lambda: False)
    assert len(eval_calls.resets) == 1


def test_an_abort_stops_eval_and_voronoi_scan(monkeypatch):
    from gear_optimizer.gpu import exact_search
    monkeypatch.setattr(exact_search, "_prepare_eval_device", lambda *_: None)
    import numpy as np

    from gear_optimizer.gpu.executor import is_stop_abort_exception
    from gear_optimizer.gpu.fields import GEM_BUDGET, VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K
    from gear_optimizer.gpu.exact_search import eval_genomes, voronoi_pincer_scan, voronoi_scan

    with pytest.raises(RuntimeError) as failure:
        eval_genomes(_inputs(), None, lambda: True, payload=object())
    assert is_stop_abort_exception(failure.value)

    dummy = (np.zeros((1, 4), dtype=np.float32), np.zeros((1, 4), dtype=np.int32))
    with pytest.raises(RuntimeError) as v_failure:
        voronoi_scan(dummy, np.zeros((1, 2)), (np.zeros(2), np.zeros((2, 5))), (0, 1, 0, 1), (1.0, False), lambda: True)
    assert is_stop_abort_exception(v_failure.value)

    from gear_optimizer.solver.search_contracts import PincerDual, PincerScanRequest
    p_surf = (np.zeros((1, 4), dtype=np.float32), np.zeros((1, 4), dtype=np.float32), np.zeros((1, 4), dtype=np.int32))
    p_dual = (
        np.zeros((2, 5)), np.zeros((2, 5)), np.zeros((2, GEM_BUDGET + 1)), np.zeros((2, GEM_BUDGET + 1)),
        np.zeros((VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1)), np.zeros((VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1)),
    )
    with pytest.raises(RuntimeError) as p_failure:
        voronoi_pincer_scan(PincerScanRequest(("test",), None, p_surf, PincerDual(*p_dual), (0, 1, 0, 1),
                                               1.0, 0.0, 1.0, 0, 0, 6.0, 6.0, False, False, 1, False), lambda: True)
    assert is_stop_abort_exception(p_failure.value)


def test_voronoi_scan_refuses_vertices_past_capacity():
    import numpy as np

    from gear_optimizer.gpu.fields import GEM_BUDGET, MAX_VORONOI_VERTICES, VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K
    from gear_optimizer.gpu.exact_search import voronoi_pincer_scan, voronoi_scan

    n = MAX_VORONOI_VERTICES + 1
    dummy = (np.zeros((1, 4), dtype=np.float32), np.zeros((1, 4), dtype=np.int32))
    with pytest.raises(ValueError, match="vertices"):
        voronoi_scan(dummy, np.zeros((1, n)), (np.zeros(n), np.zeros((n, 5))), (0, 1, 0, 1), (1.0, False), lambda: False)

    from gear_optimizer.solver.search_contracts import PincerDual, PincerScanRequest
    p_surf = (np.zeros((1, 4), dtype=np.float32), np.zeros((1, 4), dtype=np.float32), np.zeros((1, 4), dtype=np.int32))
    p_dual = (
        np.zeros((n, 5)), np.zeros((n, 5)), np.zeros((n, GEM_BUDGET + 1)), np.zeros((n, GEM_BUDGET + 1)),
        np.zeros((VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1)), np.zeros((VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1)),
    )
    with pytest.raises(ValueError, match="vertices"):
        voronoi_pincer_scan(PincerScanRequest(("test",), None, p_surf, PincerDual(*p_dual), (0, 1, 0, 1),
                                               1.0, 0.0, 1.0, 0, 0, 6.0, 6.0, False, False, 1, False), lambda: False)
