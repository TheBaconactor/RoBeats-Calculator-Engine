"""Per-process service resources. Parsing settings and starting workers are deferred until use."""

from __future__ import annotations

import atexit
import threading
from concurrent.futures import Future
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from gear_optimizer.core import memory
from gear_optimizer.settings import service_settings

from .errors import ServiceNotReady
from .workers import _LookupQueue, _LookupWorker, _run_root, _SolveWorker

if TYPE_CHECKING:
    from .catalog import _OfficialCharts

_MIN_FREE_BYTES = 3000 * 1024 * 1024


class ServiceRuntime:
    def __init__(self) -> None:
        self.worker = _SolveWorker(_run_root() / "persistent_solver")
        self.lookups = _LookupQueue(_LookupWorker(_run_root() / "lookups"))
        self.charts_lock = threading.Lock()
        self.charts: _OfficialCharts | None = None
        self.rebuild_lock = threading.Lock()
        self.rebuild: dict[str, Any] = dict(running=False, total=0, built=0, failed=0, startedAt=None,
                                            finishedAt=None, stopped=False)
        self.in_flight_lock = threading.Lock()
        self.in_flight: dict[str, Future[bytes]] = {}
        self.admission = threading.Condition()
        self.limit = service_settings().solve_pool
        self.active = self.uploads = 0
        self.draining = False

    def stop(self) -> None:
        self.worker.stop()
        self.lookups.worker.stop()

    @contextmanager
    def solve_slot(self, uploaded: bool = False):
        """Keep one uploaded build in flight. Waiters never occupy an official slot."""
        with self.admission:
            while not self.draining and (
                self.active >= self.limit or (uploaded and self.uploads)
                or (self.active and memory.available_bytes() < _MIN_FREE_BYTES)
            ):
                self.admission.wait(timeout=1.0)
            if self.draining:
                raise ServiceNotReady("the optimizer service is restarting into a new revision")
            self.active += 1
            self.uploads += int(uploaded)
        try:
            yield
        finally:
            with self.admission:
                self.active -= 1
                self.uploads -= int(uploaded)
                self.admission.notify_all()

    def drain(self) -> None:
        with self.admission:
            self.draining = True
            self.admission.notify_all()
            self.admission.wait_for(lambda: not self.active)

    def resume(self) -> None:
        with self.admission:
            self.draining = False
            self.admission.notify_all()


_runtime: ServiceRuntime | None = None
_lock = threading.Lock()


def runtime() -> ServiceRuntime:
    global _runtime
    with _lock:
        if _runtime is None:
            _runtime = ServiceRuntime()
            atexit.register(_runtime.stop)
        return _runtime
