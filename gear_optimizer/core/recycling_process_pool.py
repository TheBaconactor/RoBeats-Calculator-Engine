"""Independently recycled, bounded prebuild workers."""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from collections.abc import Callable
from concurrent.futures.process import BrokenProcessPool
from typing import Any


class BoundedRecyclingProcessPool:
    """Each dispatcher owns one spawn worker. Long charts never delay another worker's recycling."""

    def __init__(
        self,
        *,
        max_workers: int,
        max_tasks_per_worker: int,
        initializer: Callable[..., None] | None = None,
        initargs: tuple[Any, ...] = (),
    ) -> None:
        if int(max_workers) < 1:
            raise ValueError("max_workers must be positive")
        if int(max_tasks_per_worker) < 1:
            raise ValueError("max_tasks_per_worker must be positive")
        self._capacity = max_tasks_per_worker
        self._initializer, self._initargs = initializer, initargs
        self._local = threading.local()
        self._workers: set[ProcessPoolExecutor] = set()
        self._lock = threading.Lock()
        self._dispatchers = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="prebuild")

    def _run(self, fn, args, kwargs):
        local = self._local
        if getattr(local, "process", None) is None:
            local.process = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                                                initializer=self._initializer, initargs=self._initargs)
            local.remaining = self._capacity
            with self._lock:
                self._workers.add(local.process)
        local.remaining -= 1
        try:
            return local.process.submit(fn, *args, **kwargs).result()
        except BrokenProcessPool:
            local.remaining = 0
            raise
        finally:
            if not local.remaining:
                local.process.shutdown()
                with self._lock:
                    self._workers.remove(local.process)
                local.process = None

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> concurrent.futures.Future:
        return self._dispatchers.submit(self._run, fn, args, kwargs)

    def shutdown(self) -> None:
        self._dispatchers.shutdown()
        for worker in self._workers:
            worker.shutdown()
        self._workers.clear()

    def __enter__(self) -> BoundedRecyclingProcessPool:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.shutdown()
