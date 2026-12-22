"""Thin multi-slot GPU server and zero-copy shared-memory client for decoupled CPU/GPU worker pools.

CPU workers run all dual cuts, DFS, dedup, winner decoding, FG trace reconstruction, and SQLite writes without
importing Taichi. Dedicated GPU server processes run only atomic Taichi kernels directly on their main thread over
`GPU_SLOTS` resident song slots, transferring arrays via per-worker `SharedMemory` arenas and named-pipe control RPCs.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import pickle
import multiprocessing
from multiprocessing.connection import Client, Listener, wait
from multiprocessing.shared_memory import SharedMemory
import os
import queue
import threading
import traceback
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from typing import Any

import numpy as np

from gear_optimizer.frontier.timeline_producer import GRID_SIZE
from gear_optimizer.gpu.executor import GpuFatalError, is_fatal_gpu_error
from gear_optimizer.rules import GEM_BUDGET
from gear_optimizer.solver.fg_scoring import unique_stats
from gear_optimizer.solver.gem_search import decoded_winners
from gear_optimizer.solver.search_contracts import FgExtractRequest, PincerScanRequest, PincerScanResult

logger = logging.getLogger(__name__)

_ARENA_BYTES = 3 << 20  # Large contiguous arrays share this space. Overflow travels inline.
_POLL_S = 0.2
_MAX_STARVE_AGE = 4
_CONTROL_OPS = frozenset({"acquire", "release"})
_PINCER_OPS = frozenset({"pincer_scan", "extract_fg"})


class _RehydrateNeeded(Exception):
    """Internal signal that the GPU server reset its VRAM state and the slot needs re-upload."""

    def __init__(self, new_epoch: int) -> None:
        super().__init__(f"GPU epoch advanced to {new_epoch}")
        self.new_epoch = new_epoch


def _encode(value: Any, shm: SharedMemory) -> tuple[bytes, list[tuple[int, int]]]:
    """Protocol 5 keeps array shapes and types in the message. Only bulk data uses the arena."""
    spans = []
    offset = 0

    def store(buffer: pickle.PickleBuffer) -> bool:
        nonlocal offset
        data = buffer.raw()
        end = offset + len(data)
        if len(data) < 1024 or end > shm.size:
            return True
        shm.buf[offset:end] = data
        spans.append((offset, end))
        offset = (end + 63) & ~63
        return False

    return pickle.dumps(value, protocol=5, buffer_callback=store), spans


def _decode(message, shm: SharedMemory, *, copy: bool):
    # Requests borrow the worker arena until dispatch returns. Replies must
    # survive subsequent calls, which overwrite that same arena.
    data, spans = message
    buffers = (shm.buf[start:end] for start, end in spans)
    return pickle.loads(data, buffers=map(bytearray, buffers) if copy else buffers)


def _safe_close_shm(shm: SharedMemory | None, *, unlink: bool = False) -> None:
    if shm is None:
        return
    with suppress(Exception):
        shm.close()
    if unlink:
        with suppress(Exception):
            shm.unlink()


def _wait_ready_handles(handles: list[Any], timeout: float) -> list[Any]:
    """Wait on OS connection handles safely even if worker count exceeds Windows' 63-handle wait cap."""
    if os.name == "nt":
        # Our messages are nonempty. PipeConnection.poll(0) also starts a
        # cancellable overlapped read for each empty pipe on Windows.
        from _winapi import PeekNamedPipe
        ready = []
        for handle in handles:
            try:
                if PeekNamedPipe(handle.fileno())[0]:
                    ready.append(handle)
            except (EOFError, OSError):
                ready.append(handle)
        if ready or timeout == 0:
            return ready
    if len(handles) <= 60:
        return list(wait(handles, timeout=timeout))
    ready = list(wait(handles[:60], timeout=min(timeout, 0.005)))
    for h in handles[60:]:
        try:
            if h.poll(0.0):
                ready.append(h)
        except (EOFError, BrokenPipeError, OSError):
            ready.append(h)
    return ready


def _pick_next_request(pending: list[tuple[Any, tuple, int]], active_pincer_slot: int) -> int:
    """Choose the next request: control ops first, bounded starvation, then Pincer DP slot affinity."""
    for idx, (_conn, req, _age) in enumerate(pending):
        if req[0] in _CONTROL_OPS:
            return idx
    if pending[0][2] >= _MAX_STARVE_AGE:
        return 0
    if active_pincer_slot >= 0:
        for idx, (_conn, req, _age) in enumerate(pending):
            if req[0] in _PINCER_OPS and req[1] == active_pincer_slot:
                return idx
    return 0


def serve_gpu_loop(
    server_idx: int,
    n_slots: int,
    listener: Listener,
    slot_pool: Any,
    stop: Any,
    dispatch_fn: Callable[[Any, tuple, SharedMemory, list[Any]], tuple],
    *,
    active_pincer_slot_fn: Callable[[], int] = lambda: -1,
    on_orphan_slot: Callable[[int], None] = lambda _slot: None,
    before_serve: Callable[[], None] | None = None,
) -> None:
    """Main-thread IPC event loop for one GPU server (also testable on host without Taichi)."""
    wake_r, wake_w = multiprocessing.Pipe(duplex=False)
    new_clients: queue.SimpleQueue = queue.SimpleQueue()

    def accept_loop() -> None:
        while not stop.is_set():
            try:
                conn = listener.accept()
            except (OSError, EOFError):
                return
            try:
                hello = conn.recv()
            except (OSError, EOFError):
                conn.close()
                continue
            new_clients.put((conn, hello))
            try:
                wake_w.send_bytes(b"1")
            except (OSError, BrokenPipeError):
                return

    def stop_watch() -> None:
        stop.wait()
        with suppress(OSError):
            wake_w.send_bytes(b"0")
        with suppress(OSError):
            listener.close()

    threading.Thread(target=accept_loop, name=f"GpuAccept-{server_idx}", daemon=True).start()
    threading.Thread(target=stop_watch, name=f"GpuStop-{server_idx}", daemon=True).start()

    clients: dict[Any, SharedMemory] = {}
    slot_owner: list[Any] = [None] * n_slots
    pending: list[tuple[Any, tuple, int]] = []

    def disconnect(conn: Any) -> None:
        shm = clients.pop(conn, None)
        _safe_close_shm(shm, unlink=False)
        with suppress(OSError):
            conn.close()
        pending[:] = [item for item in pending if item[0] is not conn]
        for s in range(n_slots):
            if slot_owner[s] is conn:
                slot_owner[s] = None
                with suppress(Exception):
                    on_orphan_slot(s)
                if not stop.is_set():
                    with suppress(Exception):
                        slot_pool.put((server_idx, s))

    def accept_pending() -> None:
        while True:
            try:
                conn, hello = new_clients.get_nowait()
            except queue.Empty:
                break
            _tag, _worker_id, shm_name = hello
            try:
                shm = SharedMemory(name=shm_name)
                clients[conn] = shm
            except Exception:
                with suppress(OSError):
                    conn.close()

    try:
        if before_serve is not None and not stop.is_set():
            before_serve()
        while not stop.is_set():
            accept_pending()
            handles: list[Any] = [wake_r, *clients]
            timeout = 0.0 if pending else _POLL_S
            ready = _wait_ready_handles(handles, timeout)
            for h in ready:
                if h is wake_r:
                    try:
                        while wake_r.poll():
                            wake_r.recv_bytes()
                    except (EOFError, BrokenPipeError, OSError):
                        pass
                    accept_pending()
                    continue
                if h not in clients:
                    continue
                try:
                    req = h.recv()
                except (EOFError, BrokenPipeError, OSError):
                    disconnect(h)
                    continue
                pending.append((h, req, 0))
            if stop.is_set() or not pending:
                continue
            pick = _pick_next_request(pending, active_pincer_slot_fn())
            conn, req, _age = pending.pop(pick)
            if pending:
                pending = [(c, r, a + 1) for c, r, a in pending]
            if conn not in clients:
                continue
            try:
                reply = dispatch_fn(conn, req, clients[conn], slot_owner)
            except Exception as exc:
                reply = ("err", (is_fatal_gpu_error(exc), str(exc), traceback.format_exc()))
            try:
                conn.send(reply)
            except (EOFError, BrokenPipeError, OSError):
                disconnect(conn)
    finally:
        for conn in list(clients):
            disconnect(conn)
        for h in (wake_r, wake_w):
            with suppress(OSError):
                h.close()
        with suppress(OSError):
            listener.close()


def serve_gpu_process(
    server_idx: int, ready_conn: Any, slot_pool: Any, stop: Any, authkey: bytes
) -> None:
    """Dedicated thin GPU process main: publish listener so CPU workers boot in parallel, init/warm up Taichi on
    main thread, then serve atomic GPU ops across `GPU_SLOTS` resident slots until stop."""
    from gear_optimizer.gpu import device, exact_search, fg_extract, fg_scoring, fg_upload, fields

    abort_fn = stop.is_set

    try:
        listener = Listener(authkey=authkey)
        ready_conn.send(("ready", listener.address, fields.GPU_SLOTS))
    except Exception as exc:
        with suppress(Exception):
            ready_conn.send(("error", str(exc), traceback.format_exc()))
        return
    finally:
        with suppress(OSError):
            ready_conn.close()

    def dispatch(conn, req, shm, slot_owner):
        op, slot = req[:2]
        if op == "acquire":
            slot_owner[slot] = conn
            device.ensure_ready()
            device.clear_slot_surfaces(slot)
            tl_k, items_t, sl_t = device.slot_resident_keys(slot)
            fg_k = fg_upload.fg_bundle_key(slot)
            return ("ok", (device.reset_epoch(), tl_k, items_t, sl_t, fg_k))
        if op == "release":
            device.clear_slot_surfaces(slot)
            if slot_owner[slot] is conn:
                slot_owner[slot] = None
            return ("ok", None)

        expected_epoch, message = req[2:]
        if expected_epoch != device.reset_epoch():
            return ("rehydrate", device.reset_epoch())
        try:
            device.ensure_ready()
            uploads, args = _decode(message, shm, copy=False)
            for kind, data in uploads:
                if kind == "timeline":
                    device.upload_timeline_arrays(*data, slot=slot)
                elif kind == "items":
                    device.upload_items(*data[1:], token=data[0], slot=slot)
                elif kind == "shortlist":
                    device.upload_shortlist(data[1], token=data[0], slot=slot)
                elif kind == "fg":
                    fg_upload.upload_fg_bundle_arrays(*data, slot=slot)
                else:
                    raise ValueError(f"Unknown GPU upload: {kind!r}")

            if op == "seed_and_polish":
                result = exact_search.eval_seed_and_polish_resident(slot, *args, abort_fn)
            elif op == "eval_genomes":
                result = exact_search.eval_genomes_resident(slot, *args, abort_fn)
            elif op == "voronoi_scan":
                result = exact_search.voronoi_scan(*args, abort_fn)
            elif op == "extract_fg":
                result = fg_extract.extract_fg_pincer_gpu(*args, abort_fn, slot=slot)
            elif op == "pincer_scan":
                result = exact_search.voronoi_pincer_scan(args[0], abort_fn, slot=slot, timing_posts=args[1])
            elif op == "eval_base_then_fg_raw":
                result = exact_search.eval_base_then_fg_raw(slot, *args, abort_fn)
            elif op == "eval_fg_raw":
                result = fg_scoring.eval_fg_raw(*args, None, budget=GEM_BUDGET, slot=slot, abort_requested=abort_fn)
            else:
                raise ValueError(f"Unknown GPU server op: {op!r}")
            return ("ok", _encode(result, shm))
        except exact_search.ResidentSurfaceMissError:
            return ("rehydrate", device.reset_epoch())
        except Exception as exc:
            if device.reset_epoch() != expected_epoch or device.is_vulkan_semaphore_failure(exc):
                if device.is_vulkan_semaphore_failure(exc):
                    device.hard_reset(str(exc).splitlines()[0][:200])
                device.ensure_ready()
                return ("rehydrate", device.reset_epoch())
            return ("err", (is_fatal_gpu_error(exc), str(exc), traceback.format_exc()))

    def boot_taichi() -> None:
        device.ensure_ready()
        exact_search.warmup()

    try:
        serve_gpu_loop(
            server_idx,
            fields.GPU_SLOTS,
            listener,
            slot_pool,
            stop,
            dispatch,
            active_pincer_slot_fn=device.active_pincer_dp_slot,
            on_orphan_slot=device.clear_slot_surfaces,
            before_serve=boot_taichi,
        )
    finally:
        device.shutdown_server("solve GPU server stopped")


class GpuPoolClient:
    """CPU worker's connection pool and reusable shared-memory arena to all GPU server processes."""

    def __init__(
        self,
        worker_id: int,
        server_addrs: Sequence[Any],
        slot_pool: Any,
        stop: Any,
        authkey: bytes,
    ) -> None:
        self._slot_pool = slot_pool
        self._stop = stop
        self._conns: list[Any] = []
        if self._stop.is_set():
            raise RuntimeError("GpuExecutor aborted: stop requested")
        self._shm = SharedMemory(create=True, size=_ARENA_BYTES)
        try:
            for addr in server_addrs:
                if self._stop.is_set():
                    raise RuntimeError("GpuExecutor aborted: stop requested")
                try:
                    conn = Client(addr, authkey=authkey)
                    conn.send(("hello", worker_id, self._shm.name))
                except (EOFError, BrokenPipeError, OSError):
                    if self._stop.is_set():
                        raise RuntimeError("GpuExecutor aborted: stop requested") from None
                    raise
                self._conns.append(conn)
        except Exception:
            self.close()
            raise

    def _raw_rpc(
        self,
        server_idx: int,
        message: tuple,
        *,
        on_submitted: Callable[[], None] | None = None,
    ) -> tuple:
        if self._stop.is_set():
            raise RuntimeError("GpuExecutor aborted: stop requested")
        conn = self._conns[server_idx]
        try:
            conn.send(message)
        except (EOFError, BrokenPipeError, OSError) as exc:
            if self._stop.is_set():
                raise RuntimeError("GpuExecutor aborted: stop requested") from None
            raise GpuFatalError(f"GPU server {server_idx} disconnected during send: {exc}") from exc
        if on_submitted is not None:
            on_submitted()
        while True:
            try:
                if conn.poll(_POLL_S):
                    return conn.recv()
            except (EOFError, BrokenPipeError, OSError) as exc:
                if self._stop.is_set():
                    raise RuntimeError("GpuExecutor aborted: stop requested") from None
                raise GpuFatalError(f"GPU server {server_idx} disconnected waiting for reply: {exc}") from exc
            if self._stop.is_set():
                raise RuntimeError("GpuExecutor aborted: stop requested")

    def _acquire_token(self) -> tuple[int, int]:
        while True:
            if self._stop.is_set():
                raise RuntimeError("GpuExecutor aborted: stop requested")
            try:
                return self._slot_pool.get(timeout=_POLL_S)
            except queue.Empty:
                continue

    @contextmanager
    def lease_slot(self):
        server_idx, slot = self._acquire_token()
        try:
            reply = self._raw_rpc(server_idx, ("acquire", slot))
            if reply[0] != "ok":
                fatal, msg, tb = reply[1]
                raise (GpuFatalError if fatal else RuntimeError)(f"{msg}\nGPU process {tb}")
            yield _SlotGpuProxy(self, server_idx, slot, *reply[1])
        finally:
            if not self._stop.is_set():
                with suppress(Exception):
                    self._raw_rpc(server_idx, ("release", slot))
                with suppress(Exception):
                    self._slot_pool.put((server_idx, slot))

    def close(self) -> None:
        for conn in self._conns:
            with suppress(OSError):
                conn.close()
        self._conns.clear()
        _safe_close_shm(self._shm, unlink=True)
        with suppress(Exception):
            self._slot_pool.cancel_join_thread()


@dataclass(slots=True)
class _SlotGpuProxy:
    """Song-scoped remote GPU proxy bound to one leased (server, slot)."""

    _pool: GpuPoolClient
    _server_idx: int
    _slot: int
    _epoch: int
    _res_tl: tuple | None
    _res_items: tuple | None
    _res_sl: tuple | None
    _res_fg: tuple | None
    _pincer_surf_id: int = 0

    def _call_op(self, op, args, uploads=(), *, on_submitted=None):
        message = _encode((uploads, args), self._pool._shm)
        status, result = self._pool._raw_rpc(
            self._server_idx, (op, self._slot, self._epoch, message), on_submitted=on_submitted,
        )
        if status == "ok":
            return _decode(result, self._pool._shm, copy=True)
        if status == "rehydrate":
            raise _RehydrateNeeded(result)
        fatal, msg, tb = result
        raise (GpuFatalError if fatal else RuntimeError)(f"{msg}\nGPU process {tb}")

    def make_search_backend(self, song: Any, payload: Any) -> tuple:
        inputs = song.gpu_inputs
        fg = song.runtime.fg
        key = inputs.timed_song.timeline_key
        chart = inputs.timed_song.chart
        single = int(chart.primary == chart.secondary)
        notes = int(chart.total_notes)
        head, body = min(notes, 100), max(0, notes - 100)
        flags = inputs.color_flags
        base_keys = key, inputs.pool_token, inputs.shortlist_token
        base_ready = False

        def call(op, *args, need_fg=False, on_submitted=None):
            nonlocal base_ready
            for attempt in range(2):
                uploads = []
                if not base_ready:
                    if self._res_tl != key:
                        used = int(payload.frontier_pool_used)
                        span = max(1, used)
                        uploads.append(("timeline", (
                            key, int(payload.grid_head_len[0, 0, 0]), payload.grid_frontier_count[0],
                            payload.grid_frontier_offset[0], used, payload.grid_frontier_body_fever_pool[0, :span],
                            payload.grid_frontier_body_normal_pool[0, :span], payload.grid_frontier_masks_bits_pool[0, :span],
                            payload.grid_frontier_head_coeffs_pool[0, :span],
                        )))
                    if inputs.pool_token is None or self._res_items != inputs.pool_token:
                        uploads.append(("items", (inputs.pool_token, np.ascontiguousarray(inputs.item_stats[:, :10]), inputs.slot_start,
                                                  inputs.slot_count, inputs.base_fixed_stats_arr)))
                    if inputs.shortlist_token is None or self._res_sl != inputs.shortlist_token:
                        uploads.append(("shortlist", (inputs.shortlist_token, inputs.ftff_shortlist)))
                if need_fg:
                    bundle = fg.fg_response_scoring_bundle
                    assert bundle is not None
                    fg_key = (bundle.cache_key, head, body)
                    if self._res_fg != fg_key:
                        p = bundle.pool
                        uploads.append(("fg", (*fg_key, bundle.frontier_idx_by_stat, p.frontier_offsets,
                                               p.frontier_lengths, p.pattern_ids, p.counts, p.pattern_words,
                                               p.head_coeffs, p.head_greats)))
                send = args
                if op == "pincer_scan":
                    request, posts = args
                    resident = request.surface_id and self._pincer_surf_id == request.surface_id and request.n_surfaces
                    if resident:
                        send = (replace(request, surfaces=None), posts)
                try:
                    result = self._call_op(op, send, uploads, on_submitted=on_submitted if not attempt else None)
                except _RehydrateNeeded as exc:
                    if attempt:
                        raise GpuFatalError(f"GPU server slot rehydration failed: {exc}") from exc
                    self._epoch = exc.new_epoch
                    self._res_tl = self._res_items = self._res_sl = self._res_fg = None
                    self._pincer_surf_id = 0
                    base_ready = False
                    continue
                self._res_tl, self._res_items, self._res_sl = base_keys
                base_ready = True
                if need_fg:
                    self._res_fg = fg_key
                return result

        def seed_and_polish(centers, on_submitted):
            genomes, packed = call("seed_and_polish", flags, inputs.slot_count, centers, (3, 5, 2), on_submitted=on_submitted)
            return genomes, packed[:, :7], packed[:, 7:]

        def evaluate_batch(genomes, min_floor, on_submitted):
            packed = call("eval_genomes", flags, genomes, int(min_floor), on_submitted=on_submitted)
            return packed[:, :7], packed[:, 7:]

        def scan_voronoi(surfaces, relief, vertices, box, params):
            return call("voronoi_scan", surfaces, relief, vertices, box, params)

        def extract_fg_pincer(request: FgExtractRequest):
            wire = replace(request, bundle=None, payload=None, shortlist=None, shortlist_token=None)
            result = call("extract_fg", wire, need_fg=True)
            self._pincer_surf_id = request.surface_id if len(result[0]) else 0
            return result

        def scan_pincer(request: PincerScanRequest) -> PincerScanResult:
            assert request.surfaces is not None
            mm = request.surfaces[2]
            posts = np.unique(mm[:, 0] * GRID_SIZE + mm[:, 2]).astype(np.int32) if request.do_timing else None
            result = call("pincer_scan", replace(request, payload=None, n_surfaces=len(mm)), posts, need_fg=True)
            self._pincer_surf_id = request.surface_id
            if request.next_surface_id and result.alive is not None:
                kept = result.box[0] <= result.box[1] and np.any(result.alive)
                self._pincer_surf_id = request.next_surface_id if kept else 0
            return result

        def evaluate_bulk(genomes, min_floor):
            packed = call("eval_base_then_fg_raw", flags, single, genomes, int(min_floor), need_fg=True)
            base, stats = packed[:, 8:15], packed[:, 15:]
            floors = np.maximum(min_floor, base[:, 0] + 1)
            hits = decoded_winners(fg.fg_response_scoring_bundle.pool, packed[:, :8], stats, floors, GEM_BUDGET)
            return base, stats, {key: winner for _, key, winner in hits}

        def evaluate_fg(base_components, floors):
            if not len(base_components):
                return {}
            stats, required = unique_stats(np.ascontiguousarray(base_components, dtype=np.int32), floors)
            if required is None:
                required = np.full(len(stats), -1, dtype=np.int32)
            rows = call("eval_fg_raw", stats, np.ascontiguousarray(required, dtype=np.int32),
                        flags, single, head, body, need_fg=True)
            hits = decoded_winners(fg.fg_response_scoring_bundle.pool, rows, stats, required, GEM_BUDGET)
            return {key: winner for _, key, winner in hits}

        return seed_and_polish, evaluate_batch, scan_voronoi, scan_pincer, extract_fg_pincer, evaluate_fg, evaluate_bulk
