"""A process's GPU state: Taichi, constant tables (ensure_ready), and `GPU_SLOTS` resident song slots."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from gear_optimizer.frontier.timeline_producer import GRID_SIZE, TimelineFrontierGridPayload
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.rules import GEM_BUDGET, STAT_GEM_GAIN_NORMAL
from gear_optimizer.solver.ftff_combos import FtffShortlist, ftff_combo_arrays

from . import fields, upload_kernels, voronoi_kernels
from .runtime import finalize_taichi, init_taichi, register_reset_hook, reset_taichi, ti
from .scoring import float64_words


@dataclass
class _SlotState:
    """Per-slot resident song buffers and O(1) upload tokens."""

    timeline_key: tuple | None = None
    tl_body: Any = None
    tl_masks: Any = None
    tl_shape: Any = None
    items_token: tuple | None = None
    items_fallback: tuple[np.ndarray, ...] | None = None
    items_buf: Any = None
    shortlist_token: tuple | None = None
    shortlist_fallback: tuple[np.ndarray, ...] | None = None
    shortlist_combos: Any = None
    pincer_surf_id: int = 0
    pincer_n_u: int = 0
    pincer_eff: Any = None
    pincer_grt: Any = None
    pincer_mm: Any = None
    pincer_spans: Any = None
    pincer_spans_id: int = 0
    pincer_spans_stride: int = 0
    pincer_spans_ncm: int = 0


_ready = False
_reset_epoch = 0
# Slot 0's timeline key and the active Pincer Base DP key stay mirrored at module scope for single-slot callers/tests.
_timeline_key: tuple | None = None
_pincer_dp_key: tuple | None = None
_pincer_dp_slot: int = -1
_slots: list[_SlotState] = [_SlotState() for _ in range(fields.GPU_SLOTS)]
_TL_MIN_CAPACITY = 8192
_ITEMS_MIN_CAPACITY = 1024
_SHORTLIST_MIN_CAPACITY = 1 << 19  # 1 MiB int16: covers typical songs; grows 1.5x for larger charts.
_PINCER_SURF_MIN_CAP = 4096
_PINCER_SPANS_MIN_CM = 41
_EMPTY_I16 = np.zeros(1, dtype=np.int16)
_VULKAN_RETRIES = 1


def slot_state(slot: int) -> _SlotState:
    if not (0 <= slot < fields.GPU_SLOTS):
        raise ValueError(f"GPU slot {slot} out of range 0..{fields.GPU_SLOTS - 1}")
    return _slots[slot]


_slot_state = slot_state


def _get_timeline_key(slot: int) -> tuple | None:
    return _timeline_key if slot == 0 else _slots[slot].timeline_key


def _set_timeline_key(slot: int, key: tuple | None) -> None:
    global _timeline_key
    _slots[slot].timeline_key = key
    if slot == 0:
        _timeline_key = key


def active_pincer_dp_slot() -> int:
    """The GPU slot whose Base Pincer DP tables are currently hot, or -1 if none."""
    return _pincer_dp_slot


def reset_epoch() -> int:
    """Monotonic counter incremented on every Taichi reset so remote slot clients detect lost VRAM state."""
    return _reset_epoch


def shutdown_server(reason: str) -> None:
    """Persist the offline kernel cache and tear down Taichi when a dedicated GPU server process exits."""
    finalize_taichi(reason)


def is_vulkan_semaphore_failure(exc: BaseException) -> bool:
    return _is_vulkan_semaphore_failure(exc)


def _is_vulkan_semaphore_failure(exc: BaseException) -> bool:
    msg = str(exc)
    return ("failed to create semaphore" in msg) or ("RHI Error" in msg and "semaphore" in msg)


def with_vulkan_retry(fn: Callable[[], Any]) -> Any:
    """Run a GPU operation, retrying once after a Taichi reset on Vulkan semaphore exhaustion."""
    for attempt in range(_VULKAN_RETRIES + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt >= _VULKAN_RETRIES or not _is_vulkan_semaphore_failure(exc):
                raise
            hard_reset(str(exc).splitlines()[0][:200])
    raise AssertionError("the loop returns or raises")


def _pp_best_gems_prefix(pp_ref: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(flags, PP stat, gems) -> (best PP gems, its base-value extra) for the best PP/element split of at most `gems`
    gems: removes the inner O(B) PP scan from each (CM, FM) pair of the exact gem search (O(B^3) -> O(B^2))."""
    gems = np.arange(GEM_BUDGET + 1, dtype=np.int32)
    cur_pp = np.arange(GRID_SIZE, dtype=np.int32)[:, None]
    pp_extra = pp_ref[np.minimum(cur_pp + (gems[None, :] * STAT_GEM_GAIN_NORMAL), GRID_SIZE - 1)]
    deltas = np.array([((6 * (flags & 1)) + (3 * ((flags >> 1) & 1))) - ((12 * ((flags >> 2) & 1)) + (6 * ((flags >> 3) & 1)))
                       for flags in range(16)], dtype=np.int32)
    extra = pp_extra[None, :, :] + (deltas[:, None, None].astype(np.float32) * gems[None, None, :])
    best_idx = np.zeros((16, GRID_SIZE, GEM_BUDGET + 1), dtype=np.int16)
    best_val_prefix = np.empty((16, GRID_SIZE, GEM_BUDGET + 1), dtype=np.float32)
    best_val = extra[:, :, 0].copy()
    best_val_prefix[:, :, 0] = best_val
    for g_pp in range(1, GEM_BUDGET + 1):
        best_idx[:, :, g_pp] = best_idx[:, :, g_pp - 1]
        better = extra[:, :, g_pp] > best_val
        best_idx[:, :, g_pp][better] = g_pp
        best_val[better] = extra[:, :, g_pp][better]
        best_val_prefix[:, :, g_pp] = best_val
    return best_idx, best_val_prefix


def ensure_ready() -> None:
    global _ready
    if _ready:
        return
    init_taichi()
    fields.allocate_fields()
    # No claimant yet on any memo slot: the sentinel must top every claim's atomic_min, whatever n_genomes is.
    fields.ga_eval_cache_owner.fill(fields.MAX_GENOMES)
    all_curves = stat_curves()
    curves = all_curves.f32
    fields.ref_pp_field.from_numpy(curves["Perfect Points"])
    fields.ref_cm_field.from_numpy(curves["Combo Multiplier"])
    fields.ref_fm_field.from_numpy(curves["Fever Multiplier"])
    pp_idx, pp_extra = _pp_best_gems_prefix(curves["Perfect Points"])
    fields.exact_pp_best_gems_prefix.from_numpy(pp_idx)
    fields.exact_pp_best_extra_prefix.from_numpy(pp_extra)
    note_combo = np.column_stack((all_curves.combo_ramp, all_curves.f64["Combo Multiplier"]))
    fields.note_combo.from_numpy(note_combo.astype(np.float32))
    fields.note_combo_bits.from_numpy(float64_words(note_combo))
    fields.fever_bits.from_numpy(float64_words(all_curves.f64["Fever Multiplier"]))
    ft, ff, _budget_left = ftff_combo_arrays(GEM_BUDGET)
    fields.ftff_combo_ft.from_numpy(ft.astype(np.int32))
    fields.ftff_combo_ff.from_numpy(ff.astype(np.int32))
    _ready = True


def _clear_device_state() -> None:
    global _ready, _reset_epoch, _timeline_key, _pincer_dp_key, _pincer_dp_slot, _slots
    _ready = False
    _reset_epoch += 1
    _timeline_key = None
    _pincer_dp_key = None
    _pincer_dp_slot = -1
    _slots = [_SlotState() for _ in range(fields.GPU_SLOTS)]


register_reset_hook(_clear_device_state)


def hard_reset(reason: str) -> None:
    """Taichi reset (frees its Vulkan resources; every field is gone): the next ensure_ready starts over."""
    reset_taichi(reason=reason)
    _clear_device_state()


def has_timeline(key: tuple, slot: int = 0) -> bool:
    """Whether `key`'s timeline frontier is already uploaded in `slot` on the initialized device."""
    return _ready and key == _get_timeline_key(slot) and _slot_state(slot).tl_body is not None


def timeline_buffers(slot: int = 0) -> tuple[Any, Any, Any]:
    """Return `(tl_body, tl_masks, tl_shape)` device ndarrays for `slot`."""
    st = _slot_state(slot)
    if st.tl_body is None:
        raise RuntimeError(f"GPU slot {slot} has no resident timeline")
    return st.tl_body, st.tl_masks, st.tl_shape


def upload_timeline_arrays(
    key: tuple,
    head_len: int,
    counts: np.ndarray,
    offsets: np.ndarray,
    used: int,
    body_fever: np.ndarray,
    body_normal: np.ndarray,
    masks: np.ndarray,
    head_coeffs: np.ndarray,
    *,
    slot: int = 0,
) -> tuple[Any, Any, Any]:
    """Upload raw timeline frontier arrays directly into `slot` (used by zero-copy shared-memory GPU servers)."""
    global _pincer_dp_key, _pincer_dp_slot
    st = _slot_state(slot)
    if key == _get_timeline_key(slot) and st.tl_body is not None:
        return st.tl_body, st.tl_masks, st.tl_shape
    _set_timeline_key(slot, None)
    if _pincer_dp_slot == slot:
        _pincer_dp_key = None
        _pincer_dp_slot = -1
    span = max(1, int(used))
    if st.tl_body is None or st.tl_body.shape[0] < span:
        cap = max(span, _TL_MIN_CAPACITY if st.tl_body is None else (st.tl_body.shape[0] * 3) // 2)
        st.tl_body = ti.ndarray(dtype=ti.i32, shape=(cap, 2))
        st.tl_masks = ti.ndarray(dtype=ti.u32, shape=(cap, 4))
        st.tl_shape = ti.ndarray(dtype=ti.f32, shape=(cap, 4))
    upload_kernels.upload_timeline_kernel(
        slot,
        int(head_len),
        counts if (counts.dtype == np.int32 and counts.flags.c_contiguous) else np.ascontiguousarray(counts, dtype=np.int32),
        offsets if (offsets.dtype == np.int32 and offsets.flags.c_contiguous) else np.ascontiguousarray(offsets, dtype=np.int32),
        int(used),
        body_fever[:span] if (body_fever.dtype == np.int32 and body_fever.flags.c_contiguous) else np.ascontiguousarray(body_fever[:span], dtype=np.int32),
        body_normal[:span] if (body_normal.dtype == np.int32 and body_normal.flags.c_contiguous) else np.ascontiguousarray(body_normal[:span], dtype=np.int32),
        masks[:span] if (masks.dtype == np.uint32 and masks.flags.c_contiguous) else np.ascontiguousarray(masks[:span], dtype=np.uint32),
        head_coeffs[:span] if (head_coeffs.dtype == np.int16 and head_coeffs.flags.c_contiguous) else np.ascontiguousarray(head_coeffs[:span], dtype=np.int16),
        st.tl_body,
        st.tl_masks,
        st.tl_shape,
    )
    _set_timeline_key(slot, key)
    return st.tl_body, st.tl_masks, st.tl_shape


def upload_timeline(key: tuple, payload: TimelineFrontierGridPayload, slot: int = 0) -> tuple[Any, Any, Any]:
    """Upload the song's timeline frontier into `slot` once per song and return its device pool buffers."""
    st = _slot_state(slot)
    if key == _get_timeline_key(slot) and st.tl_body is not None:
        return st.tl_body, st.tl_masks, st.tl_shape
    used = int(payload.frontier_pool_used)
    span = max(1, used)
    return upload_timeline_arrays(
        key,
        int(payload.grid_head_len[0, 0, 0]),
        payload.grid_frontier_count[0],
        payload.grid_frontier_offset[0],
        used,
        payload.grid_frontier_body_fever_pool[0, :span],
        payload.grid_frontier_body_normal_pool[0, :span],
        payload.grid_frontier_masks_bits_pool[0, :span],
        payload.grid_frontier_head_coeffs_pool[0, :span],
        slot=slot,
    )


def ensure_pincer_base_dp(
    key: tuple | None, payload: TimelineFrontierGridPayload | None, *, slot: int = 0
) -> None:
    """Build GPU Base Pincer DP witness tables directly from `slot`'s resident timeline frontier."""
    global _pincer_dp_key, _pincer_dp_slot
    if key is None:
        raise RuntimeError("Pincer DP requires a timeline key")
    if payload is not None:
        upload_timeline(key, payload, slot=slot)
    if not has_timeline(key, slot=slot):
        raise RuntimeError("Pincer DP requires the requested timeline to be resident")
    if key == _pincer_dp_key and _pincer_dp_slot == slot:
        return
    st = _slot_state(slot)
    voronoi_kernels.pincer_base_dp_init_kernel(slot, st.tl_shape)
    voronoi_kernels.pincer_base_dp_build_kernel()
    _pincer_dp_key = key
    _pincer_dp_slot = slot


def upload_items(
    item_stats: np.ndarray,
    slot_start: np.ndarray,
    slot_count: np.ndarray,
    base_fixed_stats: np.ndarray,
    *,
    token: tuple | None = None,
    slot: int = 0,
) -> Any:
    """Upload the song's item table into `slot`, skipped in O(1) when `token` matches."""
    st = _slot_state(slot)
    if token is not None and st.items_token == token and st.items_buf is not None:
        return st.items_buf
    n_items = len(item_stats)
    if n_items > fields.MAX_ITEMS:
        raise ValueError(f"Too many items: {n_items} > {fields.MAX_ITEMS}")
    arrays = (
        np.ascontiguousarray(item_stats[:, : fields.ITEM_STAT_DIM], dtype=np.int32),
        np.ascontiguousarray(slot_start, dtype=np.int32),
        np.ascontiguousarray(slot_count, dtype=np.int32),
        np.ascontiguousarray(base_fixed_stats, dtype=np.int32),
    )
    if token is None and st.items_buf is not None and st.items_fallback is not None:
        if all(np.array_equal(a, b) for a, b in zip(st.items_fallback, arrays, strict=True)):
            return st.items_buf
    st.items_token = None
    st.items_fallback = None
    need = max(1, n_items)
    if st.items_buf is None or st.items_buf.shape[0] < need:
        cap = max(need, _ITEMS_MIN_CAPACITY if st.items_buf is None else (st.items_buf.shape[0] * 3) // 2)
        st.items_buf = ti.ndarray(dtype=ti.i32, shape=(cap, fields.ITEM_STAT_DIM))
    upload_kernels.upload_items_kernel(slot, arrays[0], st.items_buf, n_items, arrays[1], arrays[2], arrays[3])
    if token is not None:
        st.items_token = token
    else:
        st.items_fallback = tuple(a.copy() for a in arrays)
    return st.items_buf


def upload_shortlist(shortlist: FtffShortlist, *, token: tuple | None = None, slot: int = 0) -> tuple:
    """Upload the song's FT/FF combo shortlist into `slot`, skipped in O(1) when `token` matches."""
    st = _slot_state(slot)
    if shortlist.combos.dtype != np.int16:
        raise TypeError("FT/FF shortlist indices must be int16")
    if token is not None and st.shortlist_token == token and st.shortlist_combos is not None:
        return (st.shortlist_combos,)
    keys = tuple(np.ascontiguousarray(values) for values in shortlist)
    if token is None and st.shortlist_combos is not None and st.shortlist_fallback is not None:
        if all(np.array_equal(a, b) for a, b in zip(st.shortlist_fallback, keys, strict=True)):
            return (st.shortlist_combos,)
    st.shortlist_token = None
    st.shortlist_fallback = None
    n_combos = len(keys[2])
    if st.shortlist_combos is None or st.shortlist_combos.shape[0] < n_combos:
        cap = max(
            n_combos,
            _SHORTLIST_MIN_CAPACITY if st.shortlist_combos is None else st.shortlist_combos.shape[0] * 3 // 2,
        )
        st.shortlist_combos = ti.ndarray(dtype=ti.i16, shape=(cap,))
    combos_src = keys[2] if n_combos else _EMPTY_I16
    upload_kernels.upload_shortlist_kernel(slot, keys[0], keys[1], combos_src, n_combos, st.shortlist_combos)
    if token is not None:
        st.shortlist_token = token
    else:
        st.shortlist_fallback = tuple(a.copy() for a in keys)
    return (st.shortlist_combos,)


def has_items_token(token: tuple, slot: int = 0) -> bool:
    st = _slot_state(slot)
    return _ready and st.items_token == token and st.items_buf is not None


def has_shortlist_token(token: tuple, slot: int = 0) -> bool:
    st = _slot_state(slot)
    return _ready and st.shortlist_token == token and st.shortlist_combos is not None


def items_buffer(slot: int = 0) -> Any:
    st = _slot_state(slot)
    if st.items_buf is None:
        raise RuntimeError(f"GPU slot {slot} has no resident item stats")
    return st.items_buf


def shortlist_buffers(slot: int = 0) -> tuple[Any]:
    st = _slot_state(slot)
    if st.shortlist_combos is None:
        raise RuntimeError(f"GPU slot {slot} has no resident shortlist")
    return (st.shortlist_combos,)


def ensure_pincer_surface_buffers(slot: int, n_u: int) -> tuple[Any, Any, Any]:
    """Return grow-only device buffers for `slot`'s resident FG Pincer surfaces."""
    st = _slot_state(slot)
    need = max(1, n_u)
    if st.pincer_eff is None or st.pincer_eff.shape[0] < need:
        cap = max(need, _PINCER_SURF_MIN_CAP if st.pincer_eff is None else (st.pincer_eff.shape[0] * 3) // 2)
        st.pincer_eff = ti.ndarray(dtype=ti.f32, shape=(cap, 4))
        st.pincer_grt = ti.ndarray(dtype=ti.f32, shape=(cap, 4))
        st.pincer_mm = ti.ndarray(dtype=ti.i32, shape=(cap, 4))
        st.pincer_surf_id = 0
    return st.pincer_eff, st.pincer_grt, st.pincer_mm


def ensure_pincer_spans_buffer(slot: int, n_u: int, n_cm: int) -> Any:
    """Return grow-only device 2D row-spans buffer for `slot`'s FG Pincer coarse cut scans."""
    st = _slot_state(slot)
    need_u = max(1, n_u)
    need_c = max(_PINCER_SPANS_MIN_CM, n_cm)
    if st.pincer_spans is None or st.pincer_spans.shape[0] < need_u or st.pincer_spans.shape[1] < need_c:
        cap_u = max(need_u, _PINCER_SURF_MIN_CAP if st.pincer_spans is None else (st.pincer_spans.shape[0] * 3) // 2)
        cap_c = max(need_c, st.pincer_spans.shape[1] if st.pincer_spans is not None else _PINCER_SPANS_MIN_CM)
        st.pincer_spans = ti.ndarray(dtype=ti.i32, shape=(cap_u, cap_c))
        st.pincer_spans_id = 0
    return st.pincer_spans


def clear_slot_surfaces(slot: int) -> None:
    """Invalidate per-song transient surface handles on `slot` (keeps resident song tables & allocations)."""
    st = _slot_state(slot)
    st.pincer_surf_id = 0
    st.pincer_spans_id = 0


def slot_resident_keys(slot: int) -> tuple[tuple | None, tuple | None, tuple | None]:
    """Return `(timeline_key, items_token, shortlist_token)` currently resident on `slot`."""
    st = _slot_state(slot)
    return _get_timeline_key(slot), st.items_token, st.shortlist_token
