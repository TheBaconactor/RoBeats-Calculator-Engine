"""The process's GPU owner: one thread initializes Taichi (its Vulkan runtime belongs to that thread), warms the search kernels and
FG kernels, then runs the calls submitted to it, one at a time, in order.

    executor = get_gpu_executor()
    executor.start()                            # returns at once; the owner thread initializes in the background
    result = executor.call(fn, *args)           # fn(*args) on the owner thread, once the init is done
    executor.stop()                             # finalizes Taichi on the owner thread (persists the offline cache)

Under the :8765 service a call still running after _CALL_TIMEOUT_S means a stuck GPU: it raises GpuServiceTimeoutError
and the process stops itself (the service then fails the solve). Standalone runs wait.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import logging
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from gear_optimizer import settings

logger = logging.getLogger(__name__)

# Taichi init + the kernel warmup (cold: compiling every kernel).
_INIT_TIMEOUT_S = 600.0
_CALL_TIMEOUT_S = 240.0
_STOP = None


class GpuFatalError(RuntimeError):
    """The GPU can no longer serve this process (a hung call, a failed Taichi init); a service-mode run stops."""


class GpuServiceTimeoutError(GpuFatalError):
    """A call on the GPU owner thread exceeded the service-mode watchdog."""


# GPU driver errors (raised through Taichi) that mean the device is gone; only their messages say so.
_FATAL_DRIVER_MARKERS = (
    "device lost",
    "device removed",
    "device hung",
    "dxgi_error_device_hung",
    "dxgi_error_device_removed",
    "cudaerrorlaunchtimeout",
    "watchdog timeout",
    "tdr",
    "waituntilcompleted",
    "metaldevice::wait_idle",
)


def is_fatal_gpu_error(exc: BaseException, *, recognize_driver_messages: bool = True) -> bool:
    """Whether `exc`, or an exception it was raised from, means this process can no longer use its GPU: the engine's
    own GpuFatalError or a driver's device loss."""
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, GpuFatalError):
            return True
        if recognize_driver_messages and any(
            marker in f"{type(current).__name__}: {current}".lower() for marker in _FATAL_DRIVER_MARKERS
        ):
            return True
        pending += [current.__cause__, current.__context__]
    return False


def is_stop_abort_exception(exc: BaseException) -> bool:
    """Whether `exc` is a GPU call stopped or refused by request_abort ("GpuExecutor aborted: <reason>")."""
    return "GpuExecutor aborted:" in str(exc)


def _stop_this_process(message: str) -> None:
    """SIGTERM this process shortly, after the caller has raised (a stuck GPU call cannot be interrupted)."""

    def stop() -> None:
        print(f"[GpuService] Fatal request timeout: {message}")
        time.sleep(0.1)
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except OSError:
            os._exit(124)

    threading.Thread(target=stop, name="GpuTimeoutStop", daemon=True).start()


def _init_gpu() -> None:
    """Taichi init + the search kernel warmups, on the owner thread. Processes sharing the offline cache warm up side by
    side: only Taichi's init and the offline cache dump at shutdown hold the cross-process cache lock."""
    from . import exact_search

    exact_search.warmup()


def _finalize_gpu() -> None:
    """Taichi finalized on the owner thread, with the Vulkan runtime fully alive: left to interpreter exit, the offline
    kernel cache dump races daemon-thread teardown and truncates (observed: 1-9 of ~40 kernels persisted per run)."""
    from . import runtime

    runtime.finalize_taichi("executor shutdown (persist offline kernel cache)")


class GpuExecutor:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._calls: queue.SimpleQueue = queue.SimpleQueue()
        self._ready = threading.Event()
        self._init_error: str | None = None
        self._abort = threading.Event()
        self._abort_reason = ""
        self._call_timeout_s: float | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Start the owner thread (it initializes Taichi and warms the kernels); a no-op until stop()."""
        if self._thread is not None:
            return
        self._calls = queue.SimpleQueue()
        self._ready.clear()
        self._init_error = None
        self._abort.clear()
        self._call_timeout_s = _CALL_TIMEOUT_S if settings.service_mode() else None
        if os.name == "nt":
            # A thread waiting for the GIL (prep and finish threads beside the search) waits 5 ms before asking for it, which
            # the default ~15.6 ms timer stretches. The period lasts as long as the process.
            import ctypes

            ctypes.windll.winmm.timeBeginPeriod(1)
        self._thread = threading.Thread(target=self._run, name="GpuExecutorThread", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Abort the call in progress, then finalize Taichi on the owner thread (persists the offline kernel cache)."""
        if self._thread is None:
            return
        self.request_abort("shutdown")
        self._calls.put(_STOP)
        self._thread.join(timeout=10.0)
        if self._thread.is_alive():
            logger.warning("[GpuExecutor] Stop timed out; the owner thread is still alive.")
        self._thread = None

    def wait_ready(self) -> None:
        if not self._ready.wait(_INIT_TIMEOUT_S) or self._init_error is not None:
            error = self._init_error
            self.stop()
            raise GpuFatalError(f"GPU executor Taichi init failed or timed out ({error})")

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run fn on the owner thread in the caller's context, forwarding callbacks and keyword arguments."""
        self.wait_ready()
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._calls.put((future, contextvars.copy_context(), fn, args, kwargs))
        try:
            return future.result(timeout=self._call_timeout_s)
        except concurrent.futures.TimeoutError:
            if future.done():  # The operation itself may have raised TimeoutError.
                return future.result()
            message = f"GPU call {fn.__name__} timed out after {self._call_timeout_s:.1f}s"
            _stop_this_process(message)
            raise GpuServiceTimeoutError(message) from None

    def request_abort(self, reason: str) -> None:
        """Abort the call in progress (the search checks between its steps) and refuse queued calls until start()."""
        self._abort_reason = reason
        self._abort.set()

    def abort_requested(self) -> bool:
        return self._abort.is_set()

    def _run(self) -> None:
        try:
            _init_gpu()
        except Exception as exc:
            self._init_error = f"{type(exc).__name__}: {exc}"
            logger.exception("[GpuExecutor] GPU init failed")
            return
        finally:
            self._ready.set()
        while (item := self._calls.get()) is not _STOP:
            future, ctx, fn, args, kwargs = item
            try:
                if self._abort.is_set():
                    raise RuntimeError(f"GpuExecutor aborted: {self._abort_reason}")
                future.set_result(ctx.run(fn, *args, **kwargs))
            except BaseException as exc:
                if not isinstance(exc, GpuFatalError) and is_fatal_gpu_error(exc):
                    failure = GpuFatalError(str(exc))
                    failure.__cause__ = exc
                    future.set_exception(failure)
                    del failure
                else:
                    future.set_exception(exc)
            finally:
                del item, future, ctx, fn, args, kwargs
        _finalize_gpu()


_executor: GpuExecutor | None = None


def assert_lookup_owner() -> None:
    """Standalone reverse lookups own an isolated process. Never race a live search executor."""
    if _executor is not None and _executor.is_running and threading.current_thread() is not _executor._thread:
        raise RuntimeError("reverse lookup must run on the GPU owner thread or in its own process")


def get_gpu_executor() -> GpuExecutor:
    """The process's GPU executor."""
    global _executor
    if _executor is None:
        _executor = GpuExecutor()
    return _executor


def start_gpu_executor() -> GpuExecutor:
    """The process's GPU executor, started. On macOS the Taichi runtime is materialized first, on the main thread: MoltenVK
    takes a GLFW/Cocoa context in materialize_runtime, which traps off the main thread (Linux and Windows initialize on
    the owner thread)."""
    if sys.platform == "darwin":
        from . import device

        try:
            device.ensure_ready()
        except Exception as exc:
            raise GpuFatalError(f"GPU runtime initialization failed: {exc}") from exc
    executor = get_gpu_executor()
    executor.start()
    return executor
