"""Multiplexed worker processes and ordered lookup queue."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import count
from pathlib import Path
from typing import Any

import orjson

from gear_optimizer.settings import paths, service_child_env, service_settings

from .errors import ServiceNotReady

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]

_SOLVE_TIMEOUT_S = 30 * 60
_LOOKUP_TIMEOUT_S = 120
# Lookups in the queue and running; past that a host hears the service is busy instead of waiting.
_LOOKUPS_QUEUED = 64


def _run_root() -> Path:
    configured = service_settings().run_dir
    return Path(configured) if configured else paths().bin_path("robeatsmeta_api_runs")


class _SolveWorker:
    """A warm worker with one solve reply per request and separate catalog commit acknowledgments.

    `frontier_root` overrides the shared frontier caches. A fatal solve stops the worker after its writes drain.
    """

    _module = "gear_optimizer.service.worker"

    def __init__(self, root: Path, frontier_root: Path | None = None) -> None:
        self._root, self._frontier_root = root, frontier_root
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._ids = count()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, Future] = {}
        self._promotions: dict[int, Future] = {}
        self._closed = threading.Event()

    def _timeout_s(self) -> float:
        return _SOLVE_TIMEOUT_S

    def _frontier_env(self) -> dict[str, str]:
        root = self._frontier_root
        return {
            "TIMELINE_FRONTIER_CACHE_DIR": str(root / "timeline" if root else paths().timeline_cache),
            "FG_RESPONSE_FRONTIER_CACHE_DIR": str(root / "fg" if root else paths().fg_cache),
        }

    def _start(self) -> subprocess.Popen[bytes]:
        shutil.rmtree(self._root / "bin", ignore_errors=True)
        (self._root / "bin").mkdir(parents=True)
        env = {
            **service_child_env(),
            "EVOLUTION_DB_PATH": str(self._root / "bin" / "service_result.db"),
            "ROBEATSMETA_OPTIMIZER_BIN_DIR": str(self._root / "bin"),
            **self._frontier_env(),
            "ROBEATSMETA_OPTIMIZER_SERVICE_MODE": "1",
            "METAFINDER_PROGRESS": "0",
            "METAFINDER_OUTPUT": "0",
            "PYTHONUNBUFFERED": "1",
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", self._module], cwd=str(REPO_ROOT), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        self._pending = pending = {}
        self._promotions = promotions = {}
        self._closed = closed = threading.Event()

        def read_answers() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    header, _, data = line.rstrip(b"\r\n").partition(b"\t")
                    try:
                        answer = orjson.loads(header)
                    except orjson.JSONDecodeError:
                        logger.warning("worker emitted non-JSON output: %s", header[:256])
                        continue
                    if "promotionId" in answer:
                        with self._pending_lock:
                            future = promotions.pop(answer["promotionId"])
                        if answer["error"] is None:
                            future.set_result(None)
                        else:
                            future.set_exception(RuntimeError(answer["error"]))
                    else:
                        with self._pending_lock:
                            future = pending.pop(answer["id"])
                        future.set_result((answer, data))
            finally:
                with self._pending_lock:
                    closed.set()
                    unanswered = tuple(pending.values())
                    uncommitted = tuple(promotions.values())
                    pending.clear()
                    promotions.clear()
                for future in unanswered:
                    future.set_exception(RuntimeError("solve worker exited"))
                for future in uncommitted:
                    future.set_exception(RuntimeError("solve worker exited before catalog promotion acknowledgment"))

        def drain_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                logger.debug("[solve-worker] %s", line.rstrip())

        self._reader = threading.Thread(target=read_answers, name="solve-worker-stdout", daemon=True)
        self._reader.start()
        threading.Thread(target=drain_stderr, name="solve-worker-stderr", daemon=True).start()
        self._proc = proc
        return proc

    def _stop(self, *, graceful: bool = False) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        if graceful:
            with contextlib.suppress(OSError):
                proc.stdin.close()
            proc.wait()
        elif proc.poll() is None:
            with contextlib.suppress(OSError):
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)  # with its GPU children
                else:
                    proc.kill()  # Windows: no killpg; TerminateProcess leaves any grandchildren
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                logger.warning("solve worker pid %s did not exit within 5 s of SIGKILL", proc.pid)
        self._reader.join(timeout=5.0)
        proc.stdout.close()
        proc.stderr.close()
        with contextlib.suppress(OSError):  # already closed on graceful shutdown, or broken pipe on kill
            proc.stdin.close()

    def request(self, payload: dict[str, Any], *, promotion: Future | None = None) -> bytes:
        """Serialize writes only. CPU preparation and trace finalization can finish out of order."""
        with self._lock:
            proc = self._proc
            if proc is None or self._closed.is_set() or proc.poll() is not None:
                self._stop()
                proc = self._start()
            token = next(self._ids)
            if promotion is not None:
                payload = {**payload, "promotionId": token}
            frame = orjson.dumps({**payload, "id": token}, option=orjson.OPT_APPEND_NEWLINE)
            response: Future = Future()
            with self._pending_lock:
                if self._closed.is_set():
                    raise RuntimeError("solve worker exited")
                self._pending[token] = response
                if promotion is not None:
                    self._promotions[token] = promotion
            try:
                assert proc.stdin is not None
                proc.stdin.write(frame)
                proc.stdin.flush()
            except OSError as exc:
                self._stop()
                raise RuntimeError("the solve worker disconnected") from exc
        try:
            header, data = response.result(timeout=self._timeout_s())
        except TimeoutError as exc:
            with self._lock:
                if self._proc is proc:
                    self._stop()
            raise RuntimeError(f"the request timed out after {self._timeout_s()} s") from exc
        if header.get("restart"):
            with self._lock:
                if self._proc is proc:
                    self._stop(graceful=True)
        if not header["ok"]:
            if promotion is not None:
                with self._pending_lock:
                    self._promotions.pop(token, None)
            raise RuntimeError(header["error"])
        return data

    def stop(self) -> None:
        with self._lock:
            self._stop(graceful=True)


class _LookupWorker(_SolveWorker):
    """The process that answers score lookups."""

    _module = "gear_optimizer.reverse.worker"

    def _timeout_s(self) -> float:
        return _LOOKUP_TIMEOUT_S


class _LookupQueue:
    """Score lookups, in arrival order, on one worker with its own GPU context. Up to _LOOKUPS_QUEUED wait; a host past that
    hears the service is busy."""

    def __init__(self, worker: _SolveWorker) -> None:
        self.worker = worker
        self._turns = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lookup")
        self._places = threading.BoundedSemaphore(_LOOKUPS_QUEUED)

    def lookup(self, payload: dict[str, Any]) -> bytes:
        if not self._places.acquire(blocking=False):
            raise ServiceNotReady("too many score lookups are waiting")
        try:
            return self._turns.submit(self.worker.request, payload).result()
        finally:
            self._places.release()
