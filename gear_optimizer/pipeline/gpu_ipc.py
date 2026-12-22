"""Thin multi-slot GPU server and zero-copy shared-memory client for decoupled CPU/GPU worker pools.

CPU workers run all dual cuts, DFS, dedup, winner decoding, FG trace reconstruction, and SQLite writes without
importing Taichi. Dedicated GPU server processes run only atomic Taichi kernels directly on their main thread over
`GPU_SLOTS` resident song slots, transferring arrays via per-worker `SharedMemory` arenas and named-pipe control RPCs.
"""

from __future__ import annotations

import logging
import multiprocessing
from multiprocessing.connection import Client, Listener, wait
from multiprocessing.shared_memory import SharedMemory
import os
import queue
import threading
import traceback
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from typing import Any

import numpy as np

from gear_optimizer.frontier.timeline_producer import GRID_SIZE
from gear_optimizer.gpu.executor import GpuFatalError, is_fatal_gpu_error
from gear_optimizer.rules import GEM_BUDGET
from gear_optimizer.solver.fg_scoring import unique_stats
from gear_optimizer.solver.gem_search import decoded_winners
from gear_optimizer.solver.search_contracts import FgExtractRequest, PincerDual, PincerScanRequest, PincerScanResult

logger = logging.getLogger(__name__)

_ARENA_BYTES = 6 << 20  # 6 MiB per CPU worker; rare larger payloads use one-shot overflow shared memory.
_POLL_S = 0.2
_MAX_STARVE_AGE = 4
_CONTROL_OPS = frozenset({"acquire", "release", "init_base", "init_fg"})
_PINCER_OPS = frozenset({"pincer_scan", "extract_fg"})


class _RehydrateNeeded(Exception):
    """Internal signal that the GPU server reset its VRAM state and the slot needs re-upload."""

    def __init__(self, new_epoch: int) -> None:
        super().__init__(f"GPU epoch advanced to {new_epoch}")
        self.new_epoch = new_epoch


def _align64(n: int) -> int:
    return (n + 63) & ~63


def _pack_arrays(
    shm: SharedMemory, arrays: Sequence[np.ndarray]
) -> tuple[list[tuple[int, tuple[int, ...], str]], SharedMemory | None]:
    """Copy contiguous array bytes into `shm` (or a one-shot overflow `SharedMemory` if larger)."""
    contig = [a if a.flags.c_contiguous else np.ascontiguousarray(a) for a in arrays]
    total = 0
    for a in contig:
        total = _align64(total + a.nbytes)
    overflow: SharedMemory | None = None
    target = shm
    if total > shm.size:
        overflow = SharedMemory(create=True, size=max(64, total))
        target = overflow
    buf = target.buf
    assert buf is not None
    specs: list[tuple[int, tuple[int, ...], str]] = []
    off = 0
    for a in contig:
        nbytes = a.nbytes
        if nbytes:
            dst = np.ndarray(a.shape, dtype=a.dtype, buffer=buf, offset=off)
            np.copyto(dst, a)
        specs.append((off, a.shape, a.dtype.str))
        off = _align64(off + nbytes)
    return specs, overflow


def _view_arrays(
    shm: SharedMemory,
    specs: Sequence[tuple[int, tuple[int, ...], str]],
    overflow_name: str | None,
    *,
    copy: bool = False,
) -> tuple[list[np.ndarray], SharedMemory | None]:
    """Create NumPy views (zero-copy when `copy=False`) over `shm` or a one-shot overflow segment."""
    overflow = SharedMemory(name=overflow_name) if overflow_name is not None else None
    source = overflow if overflow is not None else shm
    buf = source.buf
    assert buf is not None
    arrays: list[np.ndarray] = []
    try:
        for off, shape, dt in specs:
            view = np.ndarray(shape, dtype=np.dtype(dt), buffer=buf, offset=off)
            arrays.append(view.copy() if copy else view)
    finally:
        if copy and overflow is not None:
            overflow.close()
            overflow = None
    return arrays, overflow


def _safe_close_shm(shm: SharedMemory | None, *, unlink: bool = False) -> None:
    if shm is None:
        return
    try:
        shm.close()
    except Exception:
        pass
    if unlink:
        try:
            shm.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass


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
    dispatch_fn: Callable[[Any, tuple, SharedMemory, list[Any], dict[Any, SharedMemory | None]], tuple],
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
        try:
            wake_w.send_bytes(b"0")
        except (OSError, BrokenPipeError):
            pass
        try:
            listener.close()
        except OSError:
            pass

    threading.Thread(target=accept_loop, name=f"GpuAccept-{server_idx}", daemon=True).start()
    threading.Thread(target=stop_watch, name=f"GpuStop-{server_idx}", daemon=True).start()

    clients: dict[Any, SharedMemory] = {}
    reply_overflows: dict[Any, SharedMemory | None] = {}
    slot_owner: list[Any] = [None] * n_slots
    pending: list[tuple[Any, tuple, int]] = []

    def disconnect(conn: Any) -> None:
        shm = clients.pop(conn, None)
        ov = reply_overflows.pop(conn, None)
        _safe_close_shm(ov, unlink=True)
        _safe_close_shm(shm, unlink=False)
        try:
            conn.close()
        except OSError:
            pass
        pending[:] = [item for item in pending if item[0] is not conn]
        for s in range(n_slots):
            if slot_owner[s] is conn:
                slot_owner[s] = None
                try:
                    on_orphan_slot(s)
                except Exception:
                    pass
                if not stop.is_set():
                    try:
                        slot_pool.put((server_idx, s))
                    except Exception:
                        pass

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
                reply_overflows[conn] = None
            except Exception:
                try:
                    conn.close()
                except OSError:
                    pass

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
                # Release any prior one-shot reply overflow now that the worker has consumed it and sent the next op.
                prev_ov = reply_overflows.get(h)
                if prev_ov is not None:
                    reply_overflows[h] = None
                    _safe_close_shm(prev_ov, unlink=True)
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
                reply = dispatch_fn(conn, req, clients[conn], slot_owner, reply_overflows)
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
            try:
                h.close()
            except OSError:
                pass
        try:
            listener.close()
        except OSError:
            pass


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
        try:
            ready_conn.send(("error", str(exc), traceback.format_exc()))
        except Exception:
            pass
        return
    finally:
        try:
            ready_conn.close()
        except OSError:
            pass

    def _pack_reply(
        conn: Any, shm: SharedMemory, reply_overflows: dict[Any, SharedMemory | None],
        meta: Any, out_arrays: Sequence[np.ndarray],
    ) -> tuple:
        if not out_arrays:
            return ("ok", meta, [], None)
        out_specs, out_ov = _pack_arrays(shm, out_arrays)
        if out_ov is not None:
            reply_overflows[conn] = out_ov
            return ("ok", meta, out_specs, out_ov.name)
        return ("ok", meta, out_specs, None)

    def dispatch(
        conn: Any,
        req: tuple,
        shm: SharedMemory,
        slot_owner: list[Any],
        reply_overflows: dict[Any, SharedMemory | None],
    ) -> tuple:
        op = req[0]
        slot = req[1]
        if op == "acquire":
            slot_owner[slot] = conn
            device.ensure_ready()
            device.clear_slot_surfaces(slot)
            tl_k, items_t, sl_t = device.slot_resident_keys(slot)
            fg_k = fg_upload.fg_bundle_key(slot)
            return ("ok", (device.reset_epoch(), tl_k, items_t, sl_t, fg_k), [], None)
        if op == "release":
            device.clear_slot_surfaces(slot)
            if slot_owner[slot] is conn:
                slot_owner[slot] = None
            return ("ok", None, [], None)

        expected_epoch, meta, in_specs, in_ov_name = req[2], req[3], req[4], req[5]
        if expected_epoch != device.reset_epoch():
            return ("rehydrate", device.reset_epoch())

        in_arrays, in_ov = _view_arrays(shm, in_specs, in_ov_name, copy=False) if in_specs else ([], None)
        try:
            device.ensure_ready()
            if op == "init_base":
                tl_info, items_token, sl_token = meta
                cursor = 0
                if tl_info is not None:
                    tl_key, head_len, used = tl_info
                    device.upload_timeline_arrays(
                        tl_key, head_len,
                        in_arrays[cursor], in_arrays[cursor + 1], used,
                        in_arrays[cursor + 2], in_arrays[cursor + 3],
                        in_arrays[cursor + 4], in_arrays[cursor + 5],
                        slot=slot,
                    )
                    cursor += 6
                if items_token is not None:
                    device.upload_items(
                        in_arrays[cursor], in_arrays[cursor + 1], in_arrays[cursor + 2], in_arrays[cursor + 3],
                        token=items_token, slot=slot,
                    )
                    cursor += 4
                if sl_token is not None:
                    from gear_optimizer.solver.ftff_combos import FtffShortlist

                    device.upload_shortlist(
                        FtffShortlist(in_arrays[cursor], in_arrays[cursor + 1], in_arrays[cursor + 2]),
                        token=sl_token, slot=slot,
                    )
                    cursor += 3
                return ("ok", None, [], None)

            if op == "init_fg":
                fg_key, head_len, body_total = meta
                fg_upload.upload_fg_bundle_arrays(
                    fg_key, head_len, body_total,
                    in_arrays[0], in_arrays[1], in_arrays[2], in_arrays[3],
                    in_arrays[4], in_arrays[5], in_arrays[6], in_arrays[7],
                    slot=slot,
                )
                return ("ok", None, [], None)

            if op == "seed_and_polish":
                color_flags, waves, init_meta = meta
                cursor = 0
                if init_meta is not None:
                    tl_info, items_token, sl_token = init_meta
                    if tl_info is not None:
                        tl_key, head_len, used = tl_info
                        device.upload_timeline_arrays(
                            tl_key, head_len,
                            in_arrays[cursor], in_arrays[cursor + 1], used,
                            in_arrays[cursor + 2], in_arrays[cursor + 3],
                            in_arrays[cursor + 4], in_arrays[cursor + 5],
                            slot=slot,
                        )
                        cursor += 6
                    if items_token is not None:
                        device.upload_items(
                            in_arrays[cursor], in_arrays[cursor + 1], in_arrays[cursor + 2], in_arrays[cursor + 3],
                            token=items_token, slot=slot,
                        )
                        cursor += 4
                    if sl_token is not None:
                        from gear_optimizer.solver.ftff_combos import FtffShortlist

                        device.upload_shortlist(
                            FtffShortlist(in_arrays[cursor], in_arrays[cursor + 1], in_arrays[cursor + 2]),
                            token=sl_token, slot=slot,
                        )
                        cursor += 3
                slot_count, centers = in_arrays[cursor], in_arrays[cursor + 1]
                g_out, r_out, s_out = exact_search.eval_seed_and_polish_resident(
                    slot, color_flags, slot_count, centers, waves, abort_fn,
                )
                return _pack_reply(conn, shm, reply_overflows, None, (g_out, r_out, s_out))

            if op == "eval_genomes":
                color_flags, min_floor = meta
                res, stats = exact_search.eval_genomes_resident(slot, color_flags, in_arrays[0], min_floor, abort_fn)
                return _pack_reply(conn, shm, reply_overflows, None, (res, stats))

            if op == "voronoi_scan":
                box, params = meta
                sl, wpt, cp, out_box, subs = exact_search.voronoi_scan(
                    (in_arrays[0], in_arrays[1]), in_arrays[2], (in_arrays[3], in_arrays[4]),
                    box, params, abort_fn,
                )
                out_arrs = [sl, wpt, cp]
                if subs is not None:
                    out_arrs.extend(subs)
                return _pack_reply(conn, shm, reply_overflows, (out_box, subs is not None), out_arrs)

            if op == "extract_fg":
                tl_key, notes, cmfm, ftff, threshold, c_pp, surface_id = meta
                values, prices = in_arrays[0], in_arrays[1]
                eff, grt, mm, out_box = fg_extract.extract_fg_pincer_gpu(
                    FgExtractRequest(
                        None, tl_key, None, None, notes, cmfm, ftff, (values, prices),
                        threshold, c_pp, surface_id=surface_id,
                    ),
                    abort_fn,
                    slot=slot,
                )
                return _pack_reply(conn, shm, reply_overflows, out_box, (eff, grt, mm))

            if op == "pincer_scan":
                (
                    tl_key, box, threshold, c_pp, margin, min_ft, min_ff,
                    w_ov_m_ff, w_ov_m_ft, do_sub, want_alive, stride, do_timing,
                    surface_id, next_sid, gpu_spans_mode, n_surfaces,
                    has_surf, has_spans, has_timing,
                ) = meta
                cur = 0
                if has_surf:
                    surfaces = (in_arrays[cur], in_arrays[cur + 1], in_arrays[cur + 2])
                    cur += 3
                else:
                    surfaces = None
                dual = PincerDual(
                    in_arrays[cur], in_arrays[cur + 1], in_arrays[cur + 2],
                    in_arrays[cur + 3], in_arrays[cur + 4], in_arrays[cur + 5],
                )
                cur += 6
                spans = in_arrays[cur] if has_spans else None
                if has_spans:
                    cur += 1
                timing_posts = in_arrays[cur] if has_timing else None
                result = exact_search.voronoi_pincer_scan(
                    PincerScanRequest(
                        tl_key, None, surfaces, dual, box, threshold, c_pp, margin,
                        min_ft, min_ff, w_ov_m_ff, w_ov_m_ft, do_sub, want_alive, stride, do_timing,
                        row_spans=spans, surface_id=surface_id, next_surface_id=next_sid,
                        gpu_spans_mode=gpu_spans_mode, n_surfaces=n_surfaces,
                    ),
                    abort_fn,
                    slot=slot,
                    timing_posts=timing_posts,
                )
                out_arrs = [
                    result.slacks, result.witnesses, result.pre, result.caps, result.limits, result.minima,
                ]
                has_alive = result.alive is not None
                if has_alive:
                    out_arrs.append(result.alive)
                has_sub = result.subboxes is not None
                if has_sub:
                    out_arrs.extend(result.subboxes)
                return _pack_reply(conn, shm, reply_overflows, (result.box, has_alive, has_sub), out_arrs)

            if op == "eval_base_then_fg_raw":
                color_flags, single_color, min_floor = meta
                packed = exact_search.eval_base_then_fg_raw(
                    slot, color_flags, single_color, in_arrays[0], min_floor, abort_fn,
                )
                return _pack_reply(conn, shm, reply_overflows, None, (packed,))

            if op == "eval_fg_raw":
                color_flags, single_color, head_len, body_total, budget, fg_init = meta
                cursor = 0
                if fg_init is not None:
                    fg_key = fg_init
                    fg_upload.upload_fg_bundle_arrays(
                        fg_key, head_len, body_total,
                        in_arrays[0], in_arrays[1], in_arrays[2], in_arrays[3],
                        in_arrays[4], in_arrays[5], in_arrays[6], in_arrays[7],
                        slot=slot,
                    )
                    cursor = 8
                rows = fg_scoring.eval_fg_raw(
                    in_arrays[cursor], in_arrays[cursor + 1], color_flags, single_color, head_len, body_total, None,
                    budget=budget, slot=slot, abort_requested=abort_fn,
                )
                return _pack_reply(conn, shm, reply_overflows, None, (rows,))

            raise ValueError(f"Unknown GPU server op: {op!r}")
        except exact_search.ResidentSurfaceMissError:
            return ("rehydrate", device.reset_epoch())
        except Exception as exc:
            if device.reset_epoch() != expected_epoch or device.is_vulkan_semaphore_failure(exc):
                if device.is_vulkan_semaphore_failure(exc):
                    device.hard_reset(str(exc).splitlines()[0][:200])
                device.ensure_ready()
                return ("rehydrate", device.reset_epoch())
            return ("err", (is_fatal_gpu_error(exc), str(exc), traceback.format_exc()))
        finally:
            _safe_close_shm(in_ov, unlink=False)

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
        self._worker_id = worker_id
        self._server_addrs = tuple(server_addrs)
        self._slot_pool = slot_pool
        self._stop = stop
        self._authkey = authkey
        self._shm: SharedMemory | None = None
        self._conns: list[Any] = []
        if self._stop.is_set():
            raise RuntimeError("GpuExecutor aborted: stop requested")
        self._shm = SharedMemory(create=True, size=_ARENA_BYTES)
        try:
            for addr in self._server_addrs:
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
        released_on_server = False
        try:
            reply = self._raw_rpc(server_idx, ("acquire", slot))
            if reply[0] != "ok":
                fatal, msg, tb = reply[1]
                raise (GpuFatalError if fatal else RuntimeError)(f"{msg}\nGPU process {tb}")
            epoch, res_tl, res_items, res_sl, res_fg = reply[1]
            proxy = _SlotGpuProxy(self, server_idx, slot, epoch, res_tl, res_items, res_sl, res_fg)
            yield proxy
        finally:
            try:
                if not self._stop.is_set():
                    self._raw_rpc(server_idx, ("release", slot))
                    released_on_server = True
            except Exception:
                pass
            if released_on_server or not self._stop.is_set():
                try:
                    self._slot_pool.put((server_idx, slot))
                except Exception:
                    pass

    def close(self) -> None:
        for conn in self._conns:
            try:
                conn.close()
            except OSError:
                pass
        self._conns.clear()
        _safe_close_shm(self._shm, unlink=True)
        try:
            self._slot_pool.cancel_join_thread()
        except Exception:
            pass


class _SlotGpuProxy:
    """Song-scoped remote GPU proxy bound to one leased `(server_idx, slot)`."""

    def __init__(
        self,
        pool: GpuPoolClient,
        server_idx: int,
        slot: int,
        epoch: int,
        res_tl: tuple | None,
        res_items: tuple | None,
        res_sl: tuple | None,
        res_fg: tuple | None,
    ) -> None:
        self._pool = pool
        self._server_idx = server_idx
        self._slot = slot
        self._epoch = epoch
        self._res_tl = res_tl
        self._res_items = res_items
        self._res_sl = res_sl
        self._res_fg = res_fg
        self._pincer_surf_id = 0

    def _call_op(
        self,
        op: str,
        meta: Any,
        in_arrays: Sequence[np.ndarray] = (),
        *,
        on_submitted: Callable[[], None] | None = None,
    ) -> tuple[Any, list[np.ndarray]]:
        in_specs: list[tuple[int, tuple[int, ...], str]] = []
        in_ov: SharedMemory | None = None
        if in_arrays:
            in_specs, in_ov = _pack_arrays(self._pool._shm, in_arrays)
        try:
            reply = self._pool._raw_rpc(
                self._server_idx,
                (op, self._slot, self._epoch, meta, in_specs, in_ov.name if in_ov is not None else None),
                on_submitted=on_submitted,
            )
        finally:
            _safe_close_shm(in_ov, unlink=True)
        status = reply[0]
        if status == "ok":
            _, res_meta, out_specs, out_ov_name = reply
            out_arrays = _view_arrays(self._pool._shm, out_specs, out_ov_name, copy=True)[0] if out_specs else []
            return res_meta, out_arrays
        if status == "rehydrate":
            raise _RehydrateNeeded(int(reply[1]))
        fatal, msg, tb = reply[1]
        raise (GpuFatalError if fatal else RuntimeError)(f"{msg}\nGPU process {tb}")

    def make_search_backend(self, song: Any, payload: Any) -> tuple:
        """Build the 7 exact-search callbacks backed by this remote GPU slot without importing Taichi."""
        inputs = song.gpu_inputs
        fg = song.runtime.fg
        tl_key = inputs.timed_song.timeline_key
        pool_token = inputs.pool_token if inputs.pool_token is not None else ("pid", os.getpid(), id(inputs.item_stats))
        sl_token = inputs.shortlist_token if inputs.shortlist_token is not None else ("pid", os.getpid(), id(inputs.ftff_shortlist))
        chart = inputs.timed_song.chart
        single_color = int(chart.primary == chart.secondary)
        n_notes = int(chart.total_notes)
        head_len, body_total = min(n_notes, 100), max(0, n_notes - 100)
        base_ready = False
        fg_ready = False

        def _base_init_payload() -> tuple[tuple | None, list[np.ndarray]]:
            arrs: list[np.ndarray] = []
            tl_info = None
            if self._res_tl != tl_key:
                used = int(payload.frontier_pool_used)
                span = max(1, used)
                tl_info = (tl_key, int(payload.grid_head_len[0, 0, 0]), used)
                arrs.extend((
                    payload.grid_frontier_count[0],
                    payload.grid_frontier_offset[0],
                    payload.grid_frontier_body_fever_pool[0, :span],
                    payload.grid_frontier_body_normal_pool[0, :span],
                    payload.grid_frontier_masks_bits_pool[0, :span],
                    payload.grid_frontier_head_coeffs_pool[0, :span],
                ))
            items_tok = None
            if self._res_items != pool_token:
                items_tok = pool_token
                arrs.extend((
                    inputs.item_stats[:, :10],
                    inputs.slot_start,
                    inputs.slot_count,
                    inputs.base_fixed_stats_arr,
                ))
            shortlist_tok = None
            if self._res_sl != sl_token:
                shortlist_tok = sl_token
                sl = inputs.ftff_shortlist
                arrs.extend((sl.start, sl.count, sl.combos))
            if tl_info is not None or items_tok is not None or shortlist_tok is not None:
                return (tl_info, items_tok, shortlist_tok), arrs
            return None, arrs

        def ensure_base_uploaded() -> None:
            nonlocal base_ready
            if base_ready:
                return
            init_meta, arrs = _base_init_payload()
            if init_meta is not None:
                self._call_op("init_base", init_meta, arrs)
                self._res_tl = tl_key
                self._res_items = pool_token
                self._res_sl = sl_token
            base_ready = True

        def _fg_init_payload() -> tuple[tuple | None, list[np.ndarray]]:
            bundle = fg.fg_response_scoring_bundle
            assert bundle is not None, "FG search requires the prepared bundle"
            key = (bundle.cache_key, head_len, body_total)
            if self._res_fg == key:
                return None, []
            p = bundle.pool
            return bundle.cache_key, [
                bundle.frontier_idx_by_stat,
                p.frontier_offsets,
                p.frontier_lengths,
                p.pattern_ids,
                p.counts,
                p.pattern_words,
                p.head_coeffs,
                p.head_greats,
            ]

        def ensure_fg_uploaded() -> None:
            nonlocal fg_ready
            if fg_ready:
                return
            fg_key, arrs = _fg_init_payload()
            if fg_key is not None:
                self._call_op("init_fg", (fg_key, head_len, body_total), arrs)
                self._res_fg = (fg_key, head_len, body_total)
            fg_ready = True

        def on_rehydrate(new_epoch: int) -> None:
            nonlocal base_ready, fg_ready
            self._epoch = new_epoch
            self._res_tl = None
            self._res_items = None
            self._res_sl = None
            self._res_fg = None
            self._pincer_surf_id = 0
            base_ready = False
            fg_ready = False

        def with_rehydrate(fn: Callable[[], Any], *, need_base: bool = True, need_fg: bool = False) -> Any:
            for attempt in range(2):
                try:
                    if need_base:
                        ensure_base_uploaded()
                    if need_fg:
                        ensure_fg_uploaded()
                    return fn()
                except _RehydrateNeeded as exc:
                    if attempt >= 1:
                        raise GpuFatalError(f"GPU server slot rehydration failed: {exc}") from exc
                    on_rehydrate(exc.new_epoch)
            raise AssertionError("unreachable")

        def seed_and_polish(centers: np.ndarray, on_submitted: Callable[[], None] | None):
            submitted_ran = False

            def run_once():
                nonlocal submitted_ran, base_ready
                cb = None
                if on_submitted is not None and not submitted_ran:
                    def _wrapped() -> None:
                        nonlocal submitted_ran
                        submitted_ran = True
                        on_submitted()
                    cb = _wrapped
                init_meta, in_arrs = (None, []) if base_ready else _base_init_payload()
                in_arrs.extend((inputs.slot_count, np.ascontiguousarray(centers, dtype=np.int32)))
                _meta, out = self._call_op(
                    "seed_and_polish",
                    (inputs.color_flags, (3, 5, 2), init_meta),
                    in_arrs,
                    on_submitted=cb,
                )
                if not base_ready:
                    self._res_tl = tl_key
                    self._res_items = pool_token
                    self._res_sl = sl_token
                    base_ready = True
                return out[0], out[1], out[2]

            return with_rehydrate(run_once, need_base=False)

        def evaluate_batch(genomes: np.ndarray, min_floor: int, on_submitted: Callable[[], None] | None):
            def run_once():
                _meta, out = self._call_op(
                    "eval_genomes",
                    (inputs.color_flags, int(min_floor)),
                    (np.ascontiguousarray(genomes, dtype=np.int32),),
                    on_submitted=on_submitted,
                )
                return out[0], out[1]

            return with_rehydrate(run_once)

        def scan_voronoi(surfaces, relief, vertices, box, params):
            eff_arr, mm_arr = surfaces
            values, prices = vertices

            def run_once():
                (out_box, has_sub), out = self._call_op(
                    "voronoi_scan", (box, params), (eff_arr, mm_arr, relief, values, prices),
                )
                subs = (out[3], out[4], out[5]) if has_sub else None
                return out[0], out[1], out[2], out_box, subs

            return with_rehydrate(run_once)

        def extract_fg_pincer(request: FgExtractRequest):
            def run_once():
                out_box, out = self._call_op(
                    "extract_fg",
                    (
                        request.key, request.notes, request.cmfm, request.ftff,
                        float(request.threshold), float(request.c_pp), int(request.surface_id),
                    ),
                    (request.dual[0], request.dual[1]),
                )
                if request.surface_id != 0 and out[0].shape[0] > 0:
                    self._pincer_surf_id = request.surface_id
                return out[0], out[1], out[2], out_box

            return with_rehydrate(run_once, need_fg=True)

        def scan_pincer(request: PincerScanRequest) -> PincerScanResult:
            assert request.surfaces is not None
            eff_arr, grt_arr, mm_arr = request.surfaces
            n_u = int(eff_arr.shape[0])
            dual = request.dual
            timing_posts = (
                np.unique(mm_arr[:, 0] * GRID_SIZE + mm_arr[:, 2]).astype(np.int32)
                if request.do_timing
                else None
            )

            def run_once() -> PincerScanResult:
                resident_ok = request.surface_id != 0 and self._pincer_surf_id == request.surface_id and n_u > 0
                in_arrs: list[np.ndarray] = []
                if not resident_ok:
                    in_arrs.extend((eff_arr, grt_arr, mm_arr))
                in_arrs.extend((
                    dual.lams, dual.mus, dual.element_caps, dual.free_caps, dual.element_cost, dual.free_cost,
                ))
                has_spans = request.row_spans is not None
                if has_spans:
                    assert request.row_spans is not None
                    in_arrs.append(request.row_spans)
                has_timing = timing_posts is not None
                if has_timing:
                    assert timing_posts is not None
                    in_arrs.append(timing_posts)
                meta = (
                    request.key, request.box, float(request.threshold), float(request.c_pp),
                    float(request.margin), int(request.min_ft), int(request.min_ff),
                    float(request.w_ov_m_ff), float(request.w_ov_m_ft),
                    bool(request.do_sub), bool(request.want_alive), int(request.stride), bool(request.do_timing),
                    int(request.surface_id), int(request.next_surface_id), int(request.gpu_spans_mode), n_u,
                    not resident_ok, has_spans, has_timing,
                )
                (out_box, has_alive, has_sub), out = self._call_op("pincer_scan", meta, in_arrs)
                cur = 6
                alive = out[cur] if has_alive else None
                if has_alive:
                    cur += 1
                subs = tuple(out[cur : cur + 5]) if has_sub else None
                if request.surface_id != 0 and n_u > 0:
                    if request.next_surface_id != 0 and alive is not None:
                        self._pincer_surf_id = (
                            request.next_surface_id if (out_box[0] <= out_box[1] and bool(np.any(alive))) else 0
                        )
                    else:
                        self._pincer_surf_id = request.surface_id
                return PincerScanResult(
                    out[0], out[1], out[2], out[3], out[4], out[5], out_box, alive, subs,
                )

            return with_rehydrate(run_once, need_fg=True)

        def evaluate_bulk(genomes: np.ndarray, min_floor: int):
            bundle = fg.fg_response_scoring_bundle
            assert bundle is not None

            def run_once():
                _meta, out = self._call_op(
                    "eval_base_then_fg_raw",
                    (inputs.color_flags, single_color, int(min_floor)),
                    (np.ascontiguousarray(genomes, dtype=np.int32),),
                )
                packed = out[0]
                base, stats = packed[:, 8:15], packed[:, 15:]
                floors = np.maximum(min_floor, base[:, 0] + 1)
                hits = decoded_winners(bundle.pool, packed[:, :8], stats, floors, GEM_BUDGET)
                return base, stats, {key: winner for _, key, winner in hits}

            return with_rehydrate(run_once, need_fg=True)

        def evaluate_fg(base_components: np.ndarray, floors: np.ndarray | None) -> dict:
            arr = np.ascontiguousarray(base_components, dtype=np.int32)
            if len(arr) == 0:
                return {}
            bundle = fg.fg_response_scoring_bundle
            assert bundle is not None
            uniq_stats, required = unique_stats(arr, floors)
            if required is None:
                required = np.full(len(uniq_stats), -1, dtype=np.int32)
            uniq_floors = np.ascontiguousarray(required, dtype=np.int32)

            def run_once():
                nonlocal fg_ready
                fg_key, in_arrs = (None, []) if fg_ready else _fg_init_payload()
                in_arrs.extend((uniq_stats, uniq_floors))
                _meta, out = self._call_op(
                    "eval_fg_raw",
                    (inputs.color_flags, single_color, head_len, body_total, GEM_BUDGET, fg_key),
                    in_arrs,
                )
                if not fg_ready:
                    self._res_fg = (bundle.cache_key, head_len, body_total)
                    fg_ready = True
                hits = decoded_winners(bundle.pool, out[0], uniq_stats, uniq_floors, GEM_BUDGET)
                return {key: winner for _, key, winner in hits}

            return with_rehydrate(run_once, need_fg=False)

        return (
            seed_and_polish,
            evaluate_batch,
            scan_voronoi,
            scan_pincer,
            extract_fg_pincer,
            evaluate_fg,
            evaluate_bulk,
        )
