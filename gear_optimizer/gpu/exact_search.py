"""GPU exact solver operations: exact batch gem evaluation, fused on-device 1-swap primal seeding + polish,
and unified Voronoi/8x8-subbox dual-ceiling scanning (for both Base and FG) over `GPU_SLOTS` resident slots.
`warmup` runs each kernel once on a synthetic song so real solves find every kernel compiled."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.chart import Chart
from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.domain.frontier_types import SurfacePool
from gear_optimizer.domain.timing_envelope import TimedSong
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload, build_timeline_payload
from gear_optimizer.frontier.timeline_producer import GRID_SIZE
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.solver.ftff_combos import ftff_shortlist, reachable_ftff_keys
from gear_optimizer.solver.search_contracts import Box, FgExtractRequest, PincerDual, PincerScanRequest, PincerScanResult
from gear_optimizer.solver.search_inputs import SearchInputs

from . import (
    base_eval_kernels,
    batches,
    device,
    fg_extract,
    fg_scoring,
    fields,
    pincer_kernels,
    polish_kernels,
    upload_kernels,
    voronoi_kernels,
)
from .fields import (
    MAX_GENOMES,
    MAX_PINCER_SURFACES,
    MAX_SLOTS,
    MAX_SWAP_CENTERS,
    MAX_VORONOI_SURFACES,
    MAX_VORONOI_VERTICES,
    VORONOI_NEG_INF,
    VORONOI_POS_INF,
    VORONOI_SLACK_SCALE,
    VORONOI_SUB_BINS,
    VORONOI_SUB_SIDE,
)
from .runtime import ti
from .scoring import gpu_color_flags

_BATCH_GENOMES = MAX_GENOMES
_DUMMY_I32_1D = np.zeros(1, dtype=np.int32)
_DUMMY_I32_2D = np.zeros((1, 1), dtype=np.int32)
_NO_TIMING_CELLS = np.empty((0, 8), dtype=np.int32)


class ResidentSurfaceMissError(RuntimeError):
    """Raised when a remote caller omitted surface arrays expecting a resident surface handle that was reset."""


def _as_c_f32(arr: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(arr, dtype=np.float32)


def _as_c_i32(arr: np.ndarray) -> np.ndarray:
    return np.ascontiguousarray(arr, dtype=np.int32)


def _prepare_eval_device(inputs: SearchInputs, payload: Any, slot: int) -> None:
    device.ensure_ready()
    if payload is not None:
        device.upload_timeline(inputs.timed_song.timeline_key, payload, slot=slot)
    device.upload_items(inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr,
                        token=inputs.pool_token, slot=slot)
    device.upload_shortlist(inputs.ftff_shortlist, token=inputs.shortlist_token, slot=slot)


def _resident_args(slot: int, color_flags: dict[str, int]) -> tuple[Any, Any, Any, Any, Any, Any]:
    return (gpu_color_flags(color_flags), device.items_buffer(slot), *device.shortlist_buffers(slot),
            *device.timeline_buffers(slot))


def eval_genomes_resident(slot, color_flags, genomes, min_floor, abort_requested, on_submitted=None):
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before genome evaluation")
    args = _resident_args(slot, color_flags)
    n = genomes.shape[0]
    out = np.empty((n, 14), dtype=np.int32)
    for off in range(0, n, _BATCH_GENOMES):
        if off and abort_requested():
            raise RuntimeError(f"GpuExecutor aborted: before genome batch {off}")
        m = min(_BATCH_GENOMES, n - off)
        sub = _as_c_i32(genomes[off : off + m])
        if on_submitted is None or off > 0:
            base_eval_kernels.evaluate_kernel(
                slot, m, *args, min_floor, transfer=(sub, out[off : off + m]),
            )
        else:
            upload_kernels.load_population_kernel(sub, m)
            base_eval_kernels.evaluate_kernel(slot, m, *args, min_floor)
            on_submitted()
            base_eval_kernels.read_evaluated_kernel(m, out[off : off + m])
    # Keep the readback contiguous for protocol 5 until it reaches the caller.
    return out


def eval_seed_and_polish_resident(slot, color_flags, slot_count, centers, waves, abort_requested, on_submitted=None):
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before seed_and_polish")
    args = _resident_args(slot, color_flags)
    n_expand, n_pol2, n_pol3 = waves
    c_arr = _as_c_i32(centers[:MAX_SWAP_CENTERS])
    n_c = c_arr.shape[0]
    eff_exp = min(n_c, max(0, n_expand))
    eff_pol2 = min(MAX_SWAP_CENTERS, max(0, n_pol2))
    eff_pol3 = min(MAX_SWAP_CENTERS - eff_pol2, max(0, n_pol3))
    gear_hood = sum(max(0, int(slot_count[s]) - 1) for s in range(6))
    mini_hood = 3 * (int(slot_count[6]) - 3)
    hood_per = gear_hood + mini_hood
    n1_bound = min(MAX_GENOMES, n_c + eff_exp * hood_per)
    n2_bound = min(MAX_GENOMES, n1_bound + eff_pol2 * hood_per)
    n3_bound = min(MAX_GENOMES, n2_bound + eff_pol3 * hood_per)
    # Queue all 3 waves asynchronously on device; each wave evaluates only its newly expanded range (`n_genomes = -1`).
    polish_kernels.seed_init_expand_kernel(slot, c_arr, n_c, eff_exp, n1_bound, n3_bound)
    base_eval_kernels.evaluate_kernel(slot, -1, *args, 0)
    if eff_pol2 > 0:
        polish_kernels.seed_pick_expand_kernel(slot, eff_pol2, n2_bound)
        base_eval_kernels.evaluate_kernel(slot, -1, *args, 0)
    if eff_pol3 > 0:
        polish_kernels.seed_pick_expand_kernel(slot, eff_pol3, n3_bound)
        base_eval_kernels.evaluate_kernel(slot, -1, *args, 0)
    if on_submitted is not None:
        on_submitted()
    g_out = np.empty((n3_bound, MAX_SLOTS), dtype=np.int32)
    e_out = np.empty((n3_bound, 14), dtype=np.int32)
    cnt_out = np.empty(1, dtype=np.int32)
    polish_kernels.read_seed_polish_kernel(n3_bound, g_out, e_out, cnt_out)
    used = min(n3_bound, int(cnt_out[0]))
    return g_out[:used], e_out[:used]


def _run_with_timeline(inputs, slot, payload, run_fn):
    """Re-establish all resident inputs after a device reset, before retrying the operation."""
    def run():
        current = payload
        if current is None and not device.has_timeline(inputs.timed_song.timeline_key, slot=slot):
            current = build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload
        _prepare_eval_device(inputs, current, slot)
        return run_fn()

    return device.with_vulkan_retry(run)


def eval_base_then_fg_raw(
    slot: int,
    color_flags: dict[str, int],
    single_color: int,
    genomes: np.ndarray,
    min_floor: int,
    abort_requested: Callable[[], bool],
) -> np.ndarray:
    """Run fused Base + FG on `slot`'s resident tables and return packed `(N, 22)` int32 without decoding winners."""
    from .fg_upload import fg_slot_buffers

    def check(where: str) -> None:
        if abort_requested():
            raise RuntimeError(f"GpuExecutor aborted: {where}")

    args = _resident_args(slot, color_flags)
    buffers = fg_slot_buffers(slot)
    step = min(_BATCH_GENOMES, fields.FG_MAX_BATCH)
    packed = np.empty((len(genomes), 22), dtype=np.int32)
    for offset in range(0, len(genomes), step):
        check("before fused Base and FG")
        batch = _as_c_i32(genomes[offset : offset + step])
        upload_kernels.load_population_kernel(batch, len(batch))
        base_eval_kernels.evaluate_kernel(slot, len(batch), *args, 0)
        check("before fg_score_chunk")
        fg_scoring.score_into(
            packed[offset : offset + step], fields.GEM_BUDGET, color_flags,
            single_color, buffers, min_floor=min_floor, slot=slot,
        )
    return packed


def eval_base_then_fg(
    inputs: SearchInputs,
    genomes: np.ndarray,
    bundle: FgResponseFrontierScoringBundle,
    min_floor: int,
    abort_requested: Callable[[], bool],
    *,
    slot: int = 0,
    payload: Any = None,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """Keep Base stats and floors on the device through FG and download both sets of winners together."""
    from .fg_upload import upload_fg_bundle

    def run():
        chart = inputs.timed_song.chart
        n_notes = chart.total_notes
        upload_fg_bundle(bundle, min(n_notes, 100), max(0, n_notes - 100), slot=slot)
        packed = eval_base_then_fg_raw(
            slot, inputs.color_flags, int(chart.primary == chart.secondary), genomes, min_floor, abort_requested,
        )
        return batches.unpack_fused(bundle, packed, min_floor)

    return _run_with_timeline(inputs, slot, payload, run)


def eval_genomes(
    inputs: SearchInputs,
    genomes: np.ndarray,
    abort_requested: Callable[[], bool],
    *,
    min_floor: int = 0,
    on_submitted: Callable[[], None] | None = None,
    slot: int = 0,
    payload: Any = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Exact GPU evaluation of arbitrary `(N, 9)` genomes; returns `(results (N, 7), base_stats (N, 7))`."""
    packed = _run_with_timeline(
        inputs, slot, payload,
        lambda: eval_genomes_resident(slot, inputs.color_flags, genomes, min_floor, abort_requested, on_submitted),
    )
    return batches.unpack_base(packed)


def eval_seed_and_polish(
    inputs: SearchInputs,
    centers: np.ndarray,
    abort_requested: Callable[[], bool],
    *,
    waves: tuple[int, int, int] = batches.SEED_WAVES,
    on_submitted: Callable[[], None] | None = None,
    slot: int = 0,
    payload: Any = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fused GPU 3-wave primal seeding: evaluates `centers` + 1-swap neighbors, then 1-swap polishes top distinct-stat
    winners across waves 2 and 3 in one device submission; returns `(genomes, results, base_stats)`."""
    genomes, packed = _run_with_timeline(
        inputs, slot, payload,
        lambda: eval_seed_and_polish_resident(
            slot, inputs.color_flags, inputs.slot_count, centers, waves,
            abort_requested, on_submitted,
        ),
    )
    return genomes, *batches.unpack_base(packed)


def _decode_voronoi_slacks(arr: np.ndarray) -> np.ndarray:
    out = np.where(arr > VORONOI_NEG_INF // 2, arr.astype(np.float64) / VORONOI_SLACK_SCALE, -1.0e18)
    return np.where(arr >= VORONOI_POS_INF - 1_000_000, 1.0e18, out)


def voronoi_scan(
    surfaces: tuple[np.ndarray, np.ndarray],
    relief: np.ndarray,
    vertices: tuple[np.ndarray, np.ndarray],
    box: tuple[int, int, int, int],
    params: tuple[float, bool],
    abort_requested: Callable[[], bool],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int], tuple[np.ndarray, np.ndarray, np.ndarray] | None]:
    """Run contention-free GPU Base Voronoi (+ optional 8x8 sub-box) scan across arbitrary surface counts."""
    values, prices = vertices
    min_cm, max_cm, min_fm, max_fm = box
    threshold, do_sub = params
    n_u, n_j = int(surfaces[0].shape[0]), values.shape[0]
    if n_j > MAX_VORONOI_VERTICES:
        raise ValueError(f"voronoi_scan supports at most {MAX_VORONOI_VERTICES} vertices, got {n_j}")
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before voronoi_scan")

    do_sub_i = 1 if do_sub else 0
    cm_step = max(1, (max_cm - min_cm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    vertex_rows = np.empty((n_j, 3), dtype=np.float32)
    vertex_rows[:, 0], vertex_rows[:, 1:] = values, prices[:, 1:3]

    def run():
        device.ensure_ready()
        sl_i = np.empty((n_j, n_j), dtype=np.int32)
        wpt = np.empty((n_j, 3), dtype=np.int32)
        cp = np.empty((n_j, 5), dtype=np.int32)
        bx = np.empty(4, dtype=np.int32)
        bins = n_j * VORONOI_SUB_BINS
        b_sl, b_cp, b_mn = (
            np.empty((bins, cols), dtype=np.int32) if do_sub else _DUMMY_I32_2D for cols in (n_j, 5, 4)
        )
        outputs = sl_i, wpt, cp, bx, b_sl, b_cp, b_mn
        fused = 0 < n_u <= MAX_VORONOI_SURFACES
        if not fused:
            voronoi_kernels.voronoi_reset_kernel(n_j, do_sub_i, vertex_rows)
        for off in range(0, n_u, MAX_VORONOI_SURFACES):
            if not fused and abort_requested():
                raise RuntimeError(f"GpuExecutor aborted: voronoi_scan chunk {off}")
            cnt = min(MAX_VORONOI_SURFACES, n_u - off)
            chunk = slice(off, off + cnt)
            data = _as_c_f32(surfaces[0][chunk]), _as_c_i32(surfaces[1][chunk]), _as_c_f32(relief[chunk])
            spec = voronoi_kernels.VoronoiScanSpec(
                n_u=cnt, u_offset=off, surf_offset=0, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                threshold=float(threshold), do_sub=do_sub_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            if fused:
                voronoi_kernels.voronoi_scan_fused_kernel(spec, vertex_rows, *data, *outputs)
            else:
                voronoi_kernels.voronoi_scan_chunk_kernel(spec, *data)
        if not fused:
            voronoi_kernels.read_voronoi_kernel(ti.Vector([n_j, do_sub_i]), *outputs)
        subs = (_decode_voronoi_slacks(b_sl), b_cp, b_mn) if do_sub else None
        out_box: Box = (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3]))
        return _decode_voronoi_slacks(sl_i), wpt, cp, out_box, subs

    return device.with_vulkan_retry(run)


def voronoi_pincer_scan(
    request: PincerScanRequest,
    abort_requested: Callable[[], bool],
    *,
    slot: int = 0,
    timing_posts: np.ndarray | None = None,
) -> PincerScanResult:
    """Run point-wise GPU FG Pincer Voronoi scan on `slot`, optionally keeping surfaces and row spans GPU-resident."""
    tl_key, tl_payload = request.key, request.payload
    surfaces = request.surfaces
    dual = request.dual
    lams, mus = dual.lams, dual.mus
    min_cm, max_cm, min_fm, max_fm = request.box
    threshold, c_pp, margin = request.threshold, request.c_pp, request.margin
    min_ft, min_ff = request.min_ft, request.min_ff
    w_ov_m_ff, w_ov_m_ft = request.w_ov_m_ff, request.w_ov_m_ft
    do_sub, want_alive, stride = request.do_sub, request.want_alive, request.stride
    do_timing, row_spans = request.do_timing, request.row_spans
    n_u = request.n_surfaces if surfaces is None else int(surfaces[0].shape[0])
    n_j = lams.shape[0]
    if n_j > MAX_VORONOI_VERTICES:
        raise ValueError(f"voronoi_pincer_scan supports at most {MAX_VORONOI_VERTICES} vertices, got {n_j}")
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before voronoi_pincer_scan")

    do_sub_i = 1 if do_sub else 0
    need_pre_i = (
        3
        if (do_sub or do_timing)
        else ((1 if bool(np.any(mus[:, 3] != 0.0)) else 0) | (2 if bool(np.any(mus[:, 4] != 0.0)) else 0))
    )
    stride_i = max(1, int(stride))
    n_cm_coarse = (max_cm - min_cm) // stride_i + 1
    use_gpu_spans = request.gpu_spans_mode != 0
    if use_gpu_spans:
        if do_sub or stride_i == 1:
            raise ValueError("GPU Pincer row spans require a coarse cut grid")
    elif row_spans is not None:
        expected = (n_u, n_cm_coarse)
        if do_sub or stride_i == 1 or row_spans.shape != expected:
            raise ValueError("Pincer row spans require a matching coarse cut grid")
    cm_step = max(1, (max_cm - min_cm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    dual_flat = np.concatenate([a.ravel() for a in (
        lams, mus, dual.element_caps, dual.free_caps, dual.element_cost, dual.free_cost,
    )], dtype=np.float32)

    def run():
        device.ensure_ready()
        scratch = device.pincer_scratch
        device.ensure_pincer_base_dp(tl_key, tl_payload, slot=slot)
        st = device.slot_state(slot)
        # Use device buffers consistently to avoid compiling separate host-array variants.
        eff_dev = grt_dev = mm_dev = None
        if n_u > 0:
            if request.surface_id != 0 and st.pincer_surf_id == request.surface_id and st.pincer_surfaces is not None and st.pincer_n_u == n_u:
                eff_dev, grt_dev, mm_dev = st.pincer_surfaces
            elif surfaces is None:
                raise ResidentSurfaceMissError(f"Pincer surface {request.surface_id} not resident in slot {slot}")
            else:
                eff_dev, grt_dev, mm_dev = device.ensure_pincer_surface_buffers(st, n_u)
                pincer_kernels.upload_pincer_surfaces_kernel(
                    n_u, _as_c_f32(surfaces[0]), _as_c_f32(surfaces[1]), _as_c_i32(surfaces[2]),
                    eff_dev, grt_dev, mm_dev,
                )
                st.pincer_surf_id = request.surface_id
                st.pincer_n_u = n_u
                st.pincer_spans_id = 0
        host_spans = row_spans is not None and not use_gpu_spans and n_u > 0
        track_rows_i = int(n_u > 0 and (use_gpu_spans or host_spans))
        init_spans_val = -1
        # With tracking off, the kernel never reads the spans argument.
        spans_arg = mm_dev
        if track_rows_i:
            spans_arg = device.ensure_pincer_spans_buffer(st, n_u, n_cm_coarse)
            if host_spans and row_spans is not None:
                pincer_kernels.copy_pincer_spans_kernel(n_u, n_cm_coarse, _as_c_i32(row_spans), spans_arg)
                st.pincer_spans_id = 0
            elif (request.gpu_spans_mode == 1 or st.pincer_spans_id != request.surface_id
                  or st.pincer_spans_stride != stride_i or st.pincer_spans_ncm != n_cm_coarse):
                init_spans_val = (min_fm << 8) | max_fm
                st.pincer_spans_id = request.surface_id
                st.pincer_spans_stride = stride_i
                st.pincer_spans_ncm = n_cm_coarse

        sl_i = np.empty((n_j, n_j), dtype=np.int32)
        v_meta = np.empty((n_j, 14), dtype=np.int32)
        tot_b = n_j * VORONOI_SUB_BINS
        b_sl_i = np.empty((tot_b, n_j), dtype=np.int32) if do_sub else _DUMMY_I32_2D
        b_meta = np.empty((tot_b, 11), dtype=np.int32) if do_sub else _DUMMY_I32_2D
        timing = _DUMMY_I32_2D
        if do_timing:
            if timing_posts is not None:
                post = _as_c_i32(timing_posts)
            else:
                assert surfaces is not None
                post = np.unique(surfaces[2][:, 0] * GRID_SIZE + surfaces[2][:, 2])
            timing = np.empty((post.size, 7), dtype=np.int32)
            timing[:, 0] = post
        alive = np.empty(n_u, dtype=np.int32) if want_alive else None

        def scan_spec(off, count):
            return voronoi_kernels.VoronoiPincerSpec(
                track_rows=track_rows_i, do_timing=int(do_timing), n_u=count, u_offset=off, surf_offset=off, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                min_ft=min_ft, min_ff=min_ff,
                threshold=float(threshold), c_pp=float(c_pp), margin=float(margin),
                w_ov_minus_ff=float(w_ov_m_ff), w_ov_minus_ft=float(w_ov_m_ft),
                w_ov_minus_ff_pos=float(max(0.0, w_ov_m_ff)), w_ov_minus_ft_pos=float(max(0.0, w_ov_m_ft)),
                do_sub=do_sub_i, need_pre=need_pre_i, stride=stride_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )

        bx = np.empty(8, dtype=np.int32)
        do_compact = bool(request.surface_id and request.next_surface_id and want_alive and n_u)
        if do_compact:
            eff_tmp, grt_tmp, mm_tmp = device.ensure_pincer_surface_buffers(scratch, n_u)
            s_tmp = device.ensure_pincer_spans_buffer(scratch, n_u, n_cm_coarse) if use_gpu_spans else mm_tmp
        else:
            eff_tmp, grt_tmp, mm_tmp, s_tmp = eff_dev, grt_dev, mm_dev, spans_arg
        if 0 < n_u <= MAX_PINCER_SURFACES:
            spec = scan_spec(0, n_u)
            fuse_alive = n_u if want_alive else 0
            tail_alive = alive if want_alive else _DUMMY_I32_1D
            pincer_kernels.pincer_scan_fused_kernel(
                spec,
                ti.Vector([n_j, do_sub_i, fuse_alive, int(do_timing), init_spans_val, int(do_compact), n_cm_coarse, int(use_gpu_spans)]),
                dual_flat, spans_arg, eff_dev, grt_dev, mm_dev, eff_tmp, grt_tmp, mm_tmp, s_tmp,
                sl_i, v_meta, bx, b_sl_i, b_meta, tail_alive, timing,
            )
        else:
            if init_spans_val >= 0 and spans_arg is not None:
                pincer_kernels.init_pincer_spans_kernel(n_u, n_cm_coarse, init_spans_val, spans_arg)
            pincer_kernels.pincer_prep_kernel(n_j, do_sub_i, int(do_timing), dual_flat, timing)
            last_off, last_cnt = 0, 0
            for off in range(0, n_u, MAX_PINCER_SURFACES):
                if abort_requested():
                    raise RuntimeError(f"GpuExecutor aborted: voronoi_pincer_scan chunk {off}")
                cnt = min(MAX_PINCER_SURFACES, n_u - off)
                spec = scan_spec(off, cnt)
                pincer_kernels.voronoi_pincer_chunk_kernel(spec, spans_arg, eff_dev, grt_dev, mm_dev)
                last_off, last_cnt = off, cnt
                if alive is not None and off + cnt < n_u:
                    voronoi_kernels.read_voronoi_alive_kernel(cnt, alive[off : off + cnt])
            fuse_alive = last_cnt if (alive is not None and last_cnt > 0) else 0
            tail_alive = alive[last_off:] if alive is not None and fuse_alive else _DUMMY_I32_1D
            pincer_kernels.read_pincer_kernel(
                ti.Vector([n_j, do_sub_i, fuse_alive, int(do_timing)]), sl_i, v_meta, bx, b_sl_i, b_meta, tail_alive, timing
            )
            if do_compact:
                assert alive is not None
                alive_idx = np.flatnonzero(alive).astype(np.int32)
                count = len(alive_idx)
                lo = (int(bx[0]) - min_cm) // stride_i if use_gpu_spans else 0
                width = (int(bx[1]) - min_cm) // stride_i + 1 - lo if use_gpu_spans else 0
                move = count < n_u
                shift = use_gpu_spans and (move or lo != 0 or width != n_cm_coarse)
                if bx[0] <= bx[1] and count and (move or shift):
                    pincer_kernels.compact_pincer_state_kernel(
                        count, int(move), int(shift), lo, width, alive_idx,
                        eff_dev, grt_dev, mm_dev, eff_tmp, grt_tmp, mm_tmp, spans_arg, s_tmp,
                    )
                bx[4:] = count, move, shift, width

        if host_spans and row_spans is not None:
            pincer_kernels.copy_pincer_spans_kernel(n_u, n_cm_coarse, spans_arg, row_spans)
        narrower: Box = (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3]))
        alive_bool = alive != 0 if want_alive else None
        if do_compact:
            count, move, shift, width = map(int, bx[4:])
            st.pincer_surf_id = st.pincer_spans_id = 0
            if narrower[0] <= narrower[1] and count:
                if move:
                    st.pincer_surfaces, scratch.pincer_surfaces = scratch.pincer_surfaces, st.pincer_surfaces
                if shift:
                    st.pincer_spans, scratch.pincer_spans = scratch.pincer_spans, st.pincer_spans
                st.pincer_surf_id = request.next_surface_id
                st.pincer_n_u = count
                if use_gpu_spans:
                    st.pincer_spans_id = request.next_surface_id
                    st.pincer_spans_stride = stride_i
                    st.pincer_spans_ncm = width
        subs = None
        if do_sub:
            cells = _NO_TIMING_CELLS
            if do_timing:
                kept = timing[timing[:, 1] < GRID_SIZE]
                post = kept[:, 0]
                cells = np.column_stack((post // GRID_SIZE, post % GRID_SIZE, kept[:, 1:]))
            subs = (_decode_voronoi_slacks(b_sl_i), b_meta[:, :5].copy(), b_meta[:, 5:9].copy(), b_meta[:, 9:11].copy(), cells)
        return PincerScanResult(
            _decode_voronoi_slacks(sl_i),
            v_meta[:, 0:3].copy(),
            v_meta[:, 3:5].copy(),
            v_meta[:, 5:7].copy(),
            v_meta[:, 7:12].copy(),
            v_meta[:, 12:14].copy(),
            narrower,
            alive_bool,
            subs,
        )

    return device.with_vulkan_retry(run)


def _warmup_fg_bundle() -> FgResponseFrontierScoringBundle:
    """Minimal synthetic FG bundle with both Perfect and Great head/body notes so every FG kernel compiles at startup."""
    f_idx = np.zeros((GRID_SIZE, GRID_SIZE), dtype=np.int32)
    pool = SurfacePool(
        frontier_offsets=np.array([0], dtype=np.int32),
        frontier_lengths=np.array([2], dtype=np.int32),
        pattern_ids=np.array([0, 1], dtype=np.int32),
        pattern_words=np.array([[0, 0, 0, 0, 0, 0, 0, 0], [1, 0, 0, 0, 2, 0, 0, 0]], dtype=np.uint32),
        counts=np.array([[0, 0, 0], [0, 0, 0]], dtype=np.int32),
        head_coeffs=np.array([[48, 0, 1128, 0], [47, 1, 1128, 0]], dtype=np.int32),
        head_greats=np.array([[0, 0], [1, 0]], dtype=np.int32),
    )
    zeros = np.zeros(GRID_SIZE, dtype=np.float32)
    return FgResponseFrontierScoringBundle(
        cache_key=("__fg_warmup__",),
        frontier_idx_by_stat=f_idx,
        raw_fill_by_ff=zeros,
        non_fever_base_by_ff=np.zeros(GRID_SIZE, dtype=np.int32),
        real_time_by_ft=zeros,
        pool=pool,
        total_notes=48,
        long_notes=0,
        use_forced_great_timing=True,
    )


def _warmup_song() -> TimedSong:
    """A synthetic 48-note song whose Perfect envelopes are the chart itself."""
    timestamps = np.linspace(0.0, 18.0, 48, dtype=np.float32)
    chart = Chart(
        header={"Song Name": "__exact_search_warmup__", "Difficulty": "Warmup", "Primary Color": "Rush", "Secondary Color": "Flow"},
        timestamps=timestamps,
        note_types=np.zeros((timestamps.shape[0],), dtype=np.int16),
        lanes=np.arange(timestamps.shape[0], dtype=np.int32) % 4,
        last_note_time=float(timestamps[-1]),
        long_notes=0,
    )
    return TimedSong(
        chart=chart, mode="precise", baseline_hash="", hit_timestamps=timestamps,
        perfect_candidates=timestamps, perfect_floor=timestamps, exit_ceiling=timestamps,
    )


def warmup() -> None:
    """Warm the common GPU path. Oversized multi-chunk scans compile on demand."""
    curves, song = stat_curves(), _warmup_song()
    device.ensure_ready()
    payload = build_timeline_payload(song, curves)
    item_stats = np.zeros((4, fields.ITEM_STAT_DIM), dtype=np.int32)
    slot_start = np.ones(MAX_SLOTS, dtype=np.int32)
    slot_count = np.full(MAX_SLOTS, 3, dtype=np.int32)
    base_fixed = np.zeros(fields.ITEM_STAT_DIM, dtype=np.int32)
    color_flags = build_color_flags("Rush", "Flow", "Rush")
    inputs = SearchInputs(
        timed_song=song,
        curves=curves,
        color_flags=color_flags,
        item_stats=item_stats,
        slot_start=slot_start,
        slot_count=slot_count,
        base_fixed_stats_arr=base_fixed,
        ftff_shortlist=ftff_shortlist(
            payload, reach=reachable_ftff_keys(item_stats, slot_start, slot_count, base_fixed), color_flags=color_flags
        ),
    )
    centers = np.asarray([[1, 1, 1, 1, 1, 1, 1, 2, 3]], dtype=np.int32)
    eval_seed_and_polish(inputs, centers, lambda: False, waves=(1, 1, 1), payload=payload)
    eval_genomes(inputs, centers, lambda: False, min_floor=1)
    voronoi_scan(
        (np.ones((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.int32)),
        np.zeros((2, 2), dtype=np.float32),
        (np.full(2, 500.0, dtype=np.float64), np.zeros((2, 5), dtype=np.float64)),
        (0, 10, 0, 10),
        (1.0, True),
        lambda: False,
    )
    pincer_dual = PincerDual(
        np.zeros((2, 5), dtype=np.float64),
        np.zeros((2, 5), dtype=np.float64),
        np.full((2, fields.GEM_BUDGET + 1), 500.0, dtype=np.float64),
        np.full((2, fields.GEM_BUDGET + 1), 500.0, dtype=np.float64),
        np.zeros((fields.VORONOI_PINCER_COST_ROWS, fields.VORONOI_PINCER_K + 1), dtype=np.float64),
        np.zeros((fields.VORONOI_PINCER_COST_ROWS, fields.VORONOI_PINCER_K + 1), dtype=np.float64),
    )
    pincer_surf = (
        np.ones((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.int32),
    )
    # Exercise both grid sizes plus GPU-resident surface upload, span init, and compaction kernels.
    voronoi_pincer_scan(PincerScanRequest(
        song.timeline_key, payload, pincer_surf, pincer_dual, (0, 10, 0, 10),
        1.0, 0.0, 50.0, 0, 0, 6.0, 6.0, True, True, 1, True,
        surface_id=2, next_surface_id=3,
    ), lambda: False)
    voronoi_pincer_scan(PincerScanRequest(
        song.timeline_key, payload, pincer_surf, pincer_dual, (0, 10, 0, 10),
        1.0, 0.0, 50.0, 0, 0, 6.0, 6.0, False, True, 4, False,
        surface_id=3, next_surface_id=4, gpu_spans_mode=1,
    ), lambda: False)
    fg_bundle = _warmup_fg_bundle()
    eval_base_then_fg(inputs, centers, fg_bundle, 0, lambda: False, payload=payload)
    fg_scoring.eval_fg_batch(
        np.array([[20, 20, 20, 100, 100, 150, 150], [30, 30, 30, 120, 120, 150, 150]], dtype=np.int32),
        song,
        "Rush",
        fg_bundle,
        floors=np.array([-1, 0], dtype=np.int64),
        abort_requested=lambda: False,
    )
    fg_extract.extract_fg_pincer_gpu(FgExtractRequest(
        fg_bundle, song.timeline_key, payload,
        inputs.ftff_shortlist,
        (48, 0),
        (0, 10, 0, 10), (0, 10, 0, 10),
        (np.full(2, 500.0, dtype=np.float64), np.zeros((2, 5), dtype=np.float64)),
        1.0, 0.0, surface_id=5),
        lambda: False,
    )
    device.clear_slot_surfaces(0)
    ti.sync()
