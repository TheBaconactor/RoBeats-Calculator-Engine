"""Per-slot GPU-resident FG tables and upload kernels."""

from dataclasses import dataclass
from typing import Any

import numpy as np

from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import GRID_SIZE

from . import fields
from .runtime import register_reset_hook, ti

_U32_2D = ti.types.ndarray(dtype=ti.u32, ndim=2)
_I32_2D = ti.types.ndarray(dtype=ti.i32, ndim=2)
_I32_1D = ti.types.ndarray(dtype=ti.i32, ndim=1)
_F32_2D = ti.types.ndarray(dtype=ti.f32, ndim=2)
_F32_1D = ti.types.ndarray(dtype=ti.f32, ndim=1)
_EMPTY_I32_1D = np.zeros(1, dtype=np.int32)
_EMPTY_COUNTS = np.zeros((1, 3), dtype=np.int32)
_EMPTY_PW = np.zeros((1, 8), dtype=np.uint32)
_EMPTY_HC = np.zeros((1, 4), dtype=np.int32)
_EMPTY_HG = np.zeros((1, 2), dtype=np.int32)
_FG_MIN_SURF_CAP = 65536
_FG_MIN_PAT_CAP = 1024
_FG_MIN_EXT_CAP = 65536


@dataclass
class _FgSlot:
    bundle_key: tuple | None = None
    surf_buf: Any = None
    pw_buf: Any = None
    pm_buf: Any = None


_fg_slots: list[_FgSlot] = [_FgSlot() for _ in range(fields.GPU_SLOTS)]


def _clear_fg_state() -> None:
    global _fg_slots
    _fg_slots = [_FgSlot() for _ in range(fields.GPU_SLOTS)]


register_reset_hook(_clear_fg_state)


@ti.kernel
def upload_fg_bundle_kernel(
    slot: ti.i32,
    meta: ti.types.vector(4, ti.i32),  # head_len, body_total, n_frontiers, n_surfaces
    f_idx: _I32_2D,
    f_off: _I32_1D,
    f_len: _I32_1D,
    surf_in: _I32_2D,
    pat_meta_in: _I32_2D,
):
    """Upload the song's FG frontier index into `slot` and compute per-frontier upper-bound shapes directly on GPU."""
    for d in ti.static(range(4)):
        fields.fg_meta[slot, d] = meta[d]
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        fields.fg_frontier_idx[slot, ft, ff] = f_idx[ft, ff]
    for f in range(meta[2]):
        fields.fg_f_off[slot, f] = f_off[f]
        fields.fg_f_len[slot, f] = f_len[f]
        body_total = ti.cast(meta[1], ti.f32)
        max_a, max_f, tot_ae, tot_fg = ti.f32(0.0), ti.f32(0.0), ti.f32(0.0), ti.f32(0.0)
        max_bf = ti.i32(0)
        off, length = f_off[f], f_len[f]
        for r in range(off, off + length):
            pid = surf_in[r, 0]
            bf_i = surf_in[r, 1]
            if bf_i > max_bf:
                max_bf = bf_i
            bf = ti.cast(bf_i, ti.f32)
            bn = body_total - bf
            n_hn, n_hf = ti.cast(pat_meta_in[pid, 0], ti.f32), ti.cast(pat_meta_in[pid, 1], ti.f32)
            rn, rf = ti.cast(pat_meta_in[pid, 2], ti.f32) * 0.01, ti.cast(pat_meta_in[pid, 3], ti.f32) * 0.01
            a, e, fv, gv = bf + rf, bn + rn, n_hf - rf, n_hn - rn
            max_a = ti.max(max_a, a)
            max_f = ti.max(max_f, fv)
            tot_ae = a + e
            tot_fg = fv + gv
        fields.fg_f_max_bf[slot, f] = max_bf
        fields.fg_f_shape[slot, f] = ti.Vector([max_a, tot_ae - max_a, max_f, tot_fg - max_f])


@ti.kernel
def upload_fg_grid_bounds_kernel(slot: ti.i32):
    """Populate per-cell `(a, f)`, song totals `(s_ae, s_fg)`, and 2D prefix maxima `(pref_a, pref_f)` for `slot`."""
    for x in range(GRID_SIZE):
        row_ae, row_fg = ti.f32(0.0), ti.f32(0.0)
        pa, pf = ti.f32(0.0), ti.f32(0.0)
        for y in range(GRID_SIZE):
            f = fields.fg_frontier_idx[slot, x, y]
            a, fv = ti.f32(0.0), ti.f32(0.0)
            if f >= 0:
                sh = fields.fg_f_shape[slot, f]
                a, fv = sh[0], sh[2]
                row_ae = ti.max(row_ae, sh[0] + sh[1])
                row_fg = ti.max(row_fg, sh[2] + sh[3])
            fields.fg_cell_a[slot, x, y] = a
            fields.fg_cell_f[slot, x, y] = fv
            pa = ti.max(pa, a)
            pf = ti.max(pf, fv)
            fields.fg_pref_a[slot, x, y] = pa
            fields.fg_pref_f[slot, x, y] = pf
        fields.fg_row_totals[x, 0] = row_ae
        fields.fg_row_totals[x, 1] = row_fg
    for y in range(GRID_SIZE):
        pa = fields.fg_pref_a[slot, 0, y]
        pf = fields.fg_pref_f[slot, 0, y]
        for x in range(1, GRID_SIZE):
            pa = ti.max(pa, fields.fg_pref_a[slot, x, y])
            pf = ti.max(pf, fields.fg_pref_f[slot, x, y])
            fields.fg_pref_a[slot, x, y] = pa
            fields.fg_pref_f[slot, x, y] = pf
    for _ in range(1):
        s_ae, s_fg = ti.f32(0.0), ti.f32(0.0)
        for x in range(GRID_SIZE):
            s_ae = ti.max(s_ae, fields.fg_row_totals[x, 0])
            s_fg = ti.max(s_fg, fields.fg_row_totals[x, 1])
        fields.fg_song_totals[slot, 0] = s_ae
        fields.fg_song_totals[slot, 1] = s_fg


@ti.kernel
def copy_fg_arrays_kernel(
    meta: ti.types.vector(3, ti.i32),  # [n_surf, n_pat, head_len]
    pat_ids_src: _I32_1D,
    counts_src: _I32_2D,
    surf_dst: _I32_2D,
    pw_src: _U32_2D,
    pw_dst: _U32_2D,
    hc_src: _I32_2D,
    hg_src: _I32_2D,
    pm_dst: _I32_2D,
):
    """Pack separate host surface/pattern columns directly into device buffers (zero host `column_stack` copies)."""
    n_surf, n_pat, h = meta[0], meta[1], ti.min(meta[2], 100)
    for r in range(n_surf):
        surf_dst[r, 0] = pat_ids_src[r]
        surf_dst[r, 1] = counts_src[r, 0]
        surf_dst[r, 2] = counts_src[r, 1]
        surf_dst[r, 3] = counts_src[r, 2]
    for p in range(n_pat):
        for w in ti.static(range(8)):
            pw_dst[p, w] = pw_src[p, w]
        for d in ti.static(range(4)):
            pm_dst[p, d] = hc_src[p, d]
        pm_dst[p, 4] = hg_src[p, 0]
        pm_dst[p, 5] = hg_src[p, 1]
        n_gn, n_gf, s_gn, s_gf = ti.i32(0), ti.i32(0), ti.i32(0), ti.i32(0)
        if (pw_src[p, 4] | pw_src[p, 5] | pw_src[p, 6] | pw_src[p, 7]) != ti.u32(0):
            for bi in range(h):
                w_idx, bit = bi >> 5, bi & 31
                if ((pw_src[p, 4 + w_idx] >> ti.u32(bit)) & ti.u32(1)) != ti.u32(0):
                    if ((pw_src[p, w_idx] >> ti.u32(bit)) & ti.u32(1)) != ti.u32(0):
                        n_gf += 1
                        s_gf += bi + 1
                    else:
                        n_gn += 1
                        s_gn += bi + 1
        pm_dst[p, 6], pm_dst[p, 7], pm_dst[p, 8], pm_dst[p, 9] = n_gn, n_gf, s_gn, s_gf


def has_fg_bundle(cache_key: tuple, head_len: int, body_total: int, *, slot: int = 0) -> bool:
    st = _fg_slots[slot]
    return st.bundle_key == (cache_key, head_len, body_total) and st.surf_buf is not None


def fg_bundle_key(slot: int = 0) -> tuple | None:
    st = _fg_slots[slot]
    return st.bundle_key if st.surf_buf is not None else None


def fg_slot_buffers(slot: int = 0) -> tuple[Any, Any, Any]:
    st = _fg_slots[slot]
    if st.surf_buf is None:
        raise RuntimeError(f"GPU slot {slot} has no resident FG bundle")
    return st.surf_buf, st.pw_buf, st.pm_buf


def upload_fg_bundle_arrays(
    cache_key: tuple,
    head_len: int,
    body_total: int,
    f_idx: np.ndarray,
    f_off: np.ndarray,
    f_len: np.ndarray,
    pattern_ids: np.ndarray,
    counts: np.ndarray,
    pattern_words: np.ndarray,
    head_coeffs: np.ndarray,
    head_greats: np.ndarray,
    *,
    slot: int = 0,
) -> tuple[Any, Any, Any]:
    """Upload raw FG bundle arrays into `slot` without host `column_stack` copies."""
    st = _fg_slots[slot]
    key = (cache_key, head_len, body_total)
    if st.bundle_key == key and st.surf_buf is not None:
        return st.surf_buf, st.pw_buf, st.pm_buf
    st.bundle_key = None
    n_frontiers = int(f_off.shape[0])
    n_surf = int(pattern_ids.shape[0])
    n_pat = int(pattern_words.shape[0])
    if st.surf_buf is None or st.surf_buf.shape[0] < max(1, n_surf):
        cap = max(max(1, n_surf), _FG_MIN_SURF_CAP if st.surf_buf is None else (st.surf_buf.shape[0] * 3) // 2)
        st.surf_buf = ti.ndarray(dtype=ti.i32, shape=(cap, 4))
    if st.pw_buf is None or st.pw_buf.shape[0] < max(1, n_pat):
        cap = max(max(1, n_pat), _FG_MIN_PAT_CAP if st.pw_buf is None else (st.pw_buf.shape[0] * 3) // 2)
        st.pw_buf = ti.ndarray(dtype=ti.u32, shape=(cap, 8))
        st.pm_buf = ti.ndarray(dtype=ti.i32, shape=(cap, 10))
    pat_ids_src = np.ascontiguousarray(pattern_ids, dtype=np.int32) if n_surf > 0 else _EMPTY_I32_1D
    counts_src = np.ascontiguousarray(counts, dtype=np.int32) if n_surf > 0 else _EMPTY_COUNTS
    pw_src = np.ascontiguousarray(pattern_words, dtype=np.uint32) if n_pat > 0 else _EMPTY_PW
    hc_src = np.ascontiguousarray(head_coeffs, dtype=np.int32) if n_pat > 0 else _EMPTY_HC
    hg_src = np.ascontiguousarray(head_greats, dtype=np.int32) if n_pat > 0 else _EMPTY_HG
    f_off_src = np.ascontiguousarray(f_off, dtype=np.int32) if n_frontiers > 0 else _EMPTY_I32_1D
    f_len_src = np.ascontiguousarray(f_len, dtype=np.int32) if n_frontiers > 0 else _EMPTY_I32_1D
    copy_fg_arrays_kernel(
        ti.Vector([n_surf, n_pat, head_len]),
        pat_ids_src, counts_src, st.surf_buf, pw_src, st.pw_buf, hc_src, hg_src, st.pm_buf,
    )
    upload_fg_bundle_kernel(
        slot,
        ti.Vector([head_len, body_total, n_frontiers, n_surf]),
        np.ascontiguousarray(f_idx, dtype=np.int32),
        f_off_src,
        f_len_src,
        st.surf_buf,
        st.pm_buf,
    )
    upload_fg_grid_bounds_kernel(slot)
    st.bundle_key = key
    return st.surf_buf, st.pw_buf, st.pm_buf


def upload_fg_bundle(
    bundle: FgResponseFrontierScoringBundle, head_len: int, body_total: int, *, slot: int = 0
) -> tuple[Any, Any, Any]:
    """Upload the song's FG scoring bundle once per song into `slot`."""
    pool = bundle.pool
    return upload_fg_bundle_arrays(
        bundle.cache_key,
        head_len,
        body_total,
        bundle.frontier_idx_by_stat,
        pool.frontier_offsets,
        pool.frontier_lengths,
        pool.pattern_ids,
        pool.counts,
        pool.pattern_words,
        pool.head_coeffs,
        pool.head_greats,
        slot=slot,
    )
