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
from gear_optimizer.solver.search_contracts import FgExtractRequest, PincerDual, PincerScanRequest, PincerScanResult
from gear_optimizer.solver.search_inputs import SearchInputs

from . import (
    base_eval_kernels,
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
from .runtime import register_reset_hook, ti
from .scoring import gpu_color_flags

_BATCH_GENOMES = MAX_GENOMES
_DUMMY_I32_1D = np.zeros(1, dtype=np.int32)
_DUMMY_I32_2D = np.zeros((1, 1), dtype=np.int32)
_NO_TIMING_CELLS = np.empty((0, 8), dtype=np.int32)

# Single-copy process-wide compaction scratch swapped with a slot's resident pincer buffers on compaction.
_pincer_eff_tmp = None
_pincer_grt_tmp = None
_pincer_mm_tmp = None
_pincer_spans_tmp = None
_dummy_dev_i32_2d = None


class ResidentSurfaceMissError(RuntimeError):
    """Raised when a remote caller omitted surface arrays expecting a resident surface handle that was reset."""


def _clear_pincer_tmp() -> None:
    global _pincer_eff_tmp, _pincer_grt_tmp, _pincer_mm_tmp, _pincer_spans_tmp, _dummy_dev_i32_2d
    _pincer_eff_tmp = _pincer_grt_tmp = _pincer_mm_tmp = _pincer_spans_tmp = _dummy_dev_i32_2d = None


def _get_dummy_dev_i32_2d() -> Any:
    global _dummy_dev_i32_2d
    if _dummy_dev_i32_2d is None:
        _dummy_dev_i32_2d = ti.ndarray(dtype=ti.i32, shape=(1, 1))
    return _dummy_dev_i32_2d


register_reset_hook(_clear_pincer_tmp)


def _as_c_f32(arr: np.ndarray) -> np.ndarray:
    return arr if (arr.dtype == np.float32 and arr.flags.c_contiguous) else np.ascontiguousarray(arr, dtype=np.float32)


def _as_c_i32(arr: np.ndarray) -> np.ndarray:
    return arr if (arr.dtype == np.int32 and arr.flags.c_contiguous) else np.ascontiguousarray(arr, dtype=np.int32)


def _ensure_pincer_tmp_surfaces(n_u: int) -> tuple[Any, Any, Any]:
    global _pincer_eff_tmp, _pincer_grt_tmp, _pincer_mm_tmp
    need = max(1, n_u)
    if _pincer_eff_tmp is None or _pincer_eff_tmp.shape[0] < need:
        cap = max(need, 4096 if _pincer_eff_tmp is None else (_pincer_eff_tmp.shape[0] * 3) // 2)
        _pincer_eff_tmp = ti.ndarray(dtype=ti.f32, shape=(cap, 4))
        _pincer_grt_tmp = ti.ndarray(dtype=ti.f32, shape=(cap, 4))
        _pincer_mm_tmp = ti.ndarray(dtype=ti.i32, shape=(cap, 4))
    return _pincer_eff_tmp, _pincer_grt_tmp, _pincer_mm_tmp


def _ensure_pincer_tmp_spans(n_u: int, n_cm: int) -> Any:
    global _pincer_spans_tmp
    need_u = max(1, n_u)
    need_c = max(41, n_cm)
    if _pincer_spans_tmp is None or _pincer_spans_tmp.shape[0] < need_u or _pincer_spans_tmp.shape[1] < need_c:
        cap_u = max(need_u, 4096 if _pincer_spans_tmp is None else (_pincer_spans_tmp.shape[0] * 3) // 2)
        cap_c = max(need_c, _pincer_spans_tmp.shape[1] if _pincer_spans_tmp is not None else 41)
        _pincer_spans_tmp = ti.ndarray(dtype=ti.i32, shape=(cap_u, cap_c))
    return _pincer_spans_tmp


def _prepare_eval_device(
    inputs: SearchInputs, payload: Any, *, slot: int = 0
) -> tuple[Any, Any, tuple[Any], tuple[Any, Any, Any]]:
    device.ensure_ready()
    if payload is not None:
        tl_bufs = device.upload_timeline(inputs.timed_song.timeline_key, payload, slot=slot)
    else:
        tl_bufs = device.timeline_buffers(slot)
    items_buf = device.upload_items(
        inputs.item_stats,
        inputs.slot_start,
        inputs.slot_count,
        inputs.base_fixed_stats_arr,
        token=inputs.pool_token,
        slot=slot,
    )
    shortlist = device.upload_shortlist(inputs.ftff_shortlist, token=inputs.shortlist_token, slot=slot)
    return gpu_color_flags(inputs.color_flags), items_buf, shortlist, tl_bufs


def _eval_genomes_on_slot(
    slot: int,
    flags: Any,
    items_buf: Any,
    shortlist: tuple[Any],
    tl_bufs: tuple[Any, Any, Any],
    genomes: np.ndarray,
    check: Callable[[str], None],
    min_floor: int,
    on_submitted: Callable[[], None] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    n = genomes.shape[0]
    out = np.empty((n, 14), dtype=np.int32)
    for off in range(0, n, _BATCH_GENOMES):
        check(f"before genome batch {off}")
        m = min(_BATCH_GENOMES, n - off)
        sub = _as_c_i32(genomes[off : off + m])
        if on_submitted is None or off > 0:
            base_eval_kernels.eval_genomes_fused_kernel(
                slot, m, flags, sub, items_buf, *shortlist, *tl_bufs, min_floor, out[off : off + m],
            )
        else:
            upload_kernels.load_population_kernel(sub, m)
            base_eval_kernels.evaluate_kernel(slot, m, flags, items_buf, *shortlist, *tl_bufs, min_floor)
            on_submitted()
            base_eval_kernels.read_evaluated_kernel(m, out[off : off + m])
    return out[:, :7], out[:, 7:14]


def _eval_genomes(
    inputs: SearchInputs,
    genomes: np.ndarray,
    payload: Any,
    check: Callable[[str], None],
    min_floor: int,
    on_submitted: Callable[[], None] | None = None,
    *,
    slot: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    flags, items_buf, shortlist, tl_bufs = _prepare_eval_device(inputs, payload, slot=slot)
    return _eval_genomes_on_slot(slot, flags, items_buf, shortlist, tl_bufs, genomes, check, min_floor, on_submitted)


def eval_genomes_resident(
    slot: int,
    color_flags: dict[str, int],
    genomes: np.ndarray,
    min_floor: int,
    abort_requested: Callable[[], bool],
) -> tuple[np.ndarray, np.ndarray]:
    """Evaluate `(N, 9)` genomes using `slot`'s already-uploaded timeline, item stats, and shortlist."""
    def check(where: str) -> None:
        if abort_requested():
            raise RuntimeError(f"GpuExecutor aborted: {where}")

    flags = gpu_color_flags(color_flags)
    return _eval_genomes_on_slot(
        slot, flags, device.items_buffer(slot), device.shortlist_buffers(slot),
        device.timeline_buffers(slot), genomes, check, min_floor,
    )


def _eval_seed_and_polish_on_slot(
    slot: int,
    flags: Any,
    items_buf: Any,
    shortlist: tuple[Any],
    tl_bufs: tuple[Any, Any, Any],
    slot_count: np.ndarray,
    centers: np.ndarray,
    check: Callable[[str], None],
    waves: tuple[int, int, int],
    on_submitted: Callable[[], None] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    check("before seed_and_polish")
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
    base_eval_kernels.evaluate_kernel(slot, -1, flags, items_buf, *shortlist, *tl_bufs, 0)
    if eff_pol2 > 0:
        polish_kernels.seed_pick_expand_kernel(slot, eff_pol2, n2_bound)
        base_eval_kernels.evaluate_kernel(slot, -1, flags, items_buf, *shortlist, *tl_bufs, 0)
    if eff_pol3 > 0:
        polish_kernels.seed_pick_expand_kernel(slot, eff_pol3, n3_bound)
        base_eval_kernels.evaluate_kernel(slot, -1, flags, items_buf, *shortlist, *tl_bufs, 0)
    if on_submitted is not None:
        on_submitted()
    g_out = np.empty((n3_bound, MAX_SLOTS), dtype=np.int32)
    e_out = np.empty((n3_bound, 14), dtype=np.int32)
    cnt_out = np.empty(1, dtype=np.int32)
    polish_kernels.read_seed_polish_kernel(n3_bound, g_out, e_out, cnt_out)
    used = min(n3_bound, int(cnt_out[0]))
    return g_out[:used], e_out[:used, :7], e_out[:used, 7:14]


def _eval_seed_and_polish(
    inputs: SearchInputs,
    centers: np.ndarray,
    payload: Any,
    check: Callable[[str], None],
    waves: tuple[int, int, int],
    on_submitted: Callable[[], None] | None = None,
    *,
    slot: int = 0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    flags, items_buf, shortlist, tl_bufs = _prepare_eval_device(inputs, payload, slot=slot)
    return _eval_seed_and_polish_on_slot(
        slot, flags, items_buf, shortlist, tl_bufs, inputs.slot_count, centers, check, waves, on_submitted,
    )


def eval_seed_and_polish_resident(
    slot: int,
    color_flags: dict[str, int],
    slot_count: np.ndarray,
    centers: np.ndarray,
    waves: tuple[int, int, int],
    abort_requested: Callable[[], bool],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fused 3-wave primal seeding using `slot`'s already-uploaded song tables."""
    def check(where: str) -> None:
        if abort_requested():
            raise RuntimeError(f"GpuExecutor aborted: {where}")

    flags = gpu_color_flags(color_flags)
    return _eval_seed_and_polish_on_slot(
        slot, flags, device.items_buffer(slot), device.shortlist_buffers(slot),
        device.timeline_buffers(slot), slot_count, centers, check, waves,
    )


def _run_with_timeline(
    inputs: SearchInputs,
    abort_requested: Callable[[], bool],
    run_fn: Callable[[Any, Callable[[str], None]], Any],
    *,
    slot: int = 0,
    payload: Any = None,
) -> Any:
    def check(where: str) -> None:
        if abort_requested():
            raise RuntimeError(f"GpuExecutor aborted: {where}")

    timeline_key = None if inputs.timed_song is None else inputs.timed_song.timeline_key

    def run():
        nonlocal payload
        if timeline_key is None or not device.has_timeline(timeline_key, slot=slot):
            payload = payload or build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload
        return run_fn(payload, check)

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

    flags = gpu_color_flags(color_flags)
    items_buf = device.items_buffer(slot)
    shortlist = device.shortlist_buffers(slot)
    tl_bufs = device.timeline_buffers(slot)
    buffers = fg_slot_buffers(slot)
    step = min(_BATCH_GENOMES, fields.FG_MAX_BATCH)
    packed = np.empty((len(genomes), 22), dtype=np.int32)
    for offset in range(0, len(genomes), step):
        check("before fused Base and FG")
        batch = _as_c_i32(genomes[offset : offset + step])
        upload_kernels.load_population_kernel(batch, len(batch))
        base_eval_kernels.evaluate_kernel(slot, len(batch), flags, items_buf, *shortlist, *tl_bufs, 0)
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

    def run(tl_payload, check):
        flags, items_buf, shortlist, tl_bufs = _prepare_eval_device(inputs, tl_payload, slot=slot)
        n_notes = inputs.timed_song.chart.total_notes
        buffers = upload_fg_bundle(bundle, min(n_notes, 100), max(0, n_notes - 100), slot=slot)
        chart = inputs.timed_song.chart
        step = min(_BATCH_GENOMES, fields.FG_MAX_BATCH)
        packed = np.empty((len(genomes), 22), dtype=np.int32)
        for offset in range(0, len(genomes), step):
            check("before fused Base and FG")
            batch = _as_c_i32(genomes[offset : offset + step])
            upload_kernels.load_population_kernel(batch, len(batch))
            base_eval_kernels.evaluate_kernel(slot, len(batch), flags, items_buf, *shortlist, *tl_bufs, 0)
            check("before fg_score_chunk")
            fg_scoring.score_into(
                packed[offset : offset + step], fields.GEM_BUDGET, inputs.color_flags,
                int(chart.primary == chart.secondary), buffers, min_floor=min_floor, slot=slot,
            )
        base, stats = packed[:, 8:15], packed[:, 15:]
        floors = np.maximum(min_floor, base[:, 0] + 1)
        return base, stats, fg_scoring.decode_winners(bundle, packed[:, :8], stats, floors)

    return _run_with_timeline(inputs, abort_requested, run, slot=slot, payload=payload)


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
    if slot == 0:
        return _run_with_timeline(
            inputs, abort_requested,
            lambda tl_payload, check: _eval_genomes(inputs, genomes, tl_payload, check, min_floor, on_submitted),
            slot=0, payload=payload,
        )
    return _run_with_timeline(
        inputs, abort_requested,
        lambda tl_payload, check: _eval_genomes(inputs, genomes, tl_payload, check, min_floor, on_submitted, slot=slot),
        slot=slot, payload=payload,
    )


def eval_seed_and_polish(
    inputs: SearchInputs,
    centers: np.ndarray,
    abort_requested: Callable[[], bool],
    *,
    n_expand: int = 3,
    n_polish: int = 5,
    n_polish3: int = 2,
    on_submitted: Callable[[], None] | None = None,
    slot: int = 0,
    payload: Any = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fused GPU 3-wave primal seeding: evaluates `centers` + 1-swap neighbors, then 1-swap polishes top distinct-stat
    winners across waves 2 and 3 in one device submission; returns `(genomes, results, base_stats)`."""
    return _run_with_timeline(
        inputs, abort_requested,
        lambda tl_payload, check: _eval_seed_and_polish(
            inputs, centers, tl_payload, check, (n_expand, n_polish, n_polish3), on_submitted, slot=slot,
        ),
        slot=slot, payload=payload,
    )


def _decode_voronoi_slacks(arr: np.ndarray) -> np.ndarray:
    out = np.where(arr > VORONOI_NEG_INF // 2, arr.astype(np.float64) / VORONOI_SLACK_SCALE, -1.0e18)
    return np.where(arr >= VORONOI_POS_INF - 1_000_000, 1.0e18, out)


def _read_voronoi_tables(n_j: int, do_sub: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int], tuple | None]:
    sl_i = np.empty((n_j, n_j), dtype=np.int32)
    wpt = np.empty((n_j, 3), dtype=np.int32)
    cp = np.empty((n_j, 5), dtype=np.int32)
    bx = np.empty(4, dtype=np.int32)
    if do_sub:
        tot_b = n_j * VORONOI_SUB_BINS
        b_sl_i = np.empty((tot_b, n_j), dtype=np.int32)
        b_cp = np.empty((tot_b, 5), dtype=np.int32)
        b_mn = np.empty((tot_b, 4), dtype=np.int32)
        voronoi_kernels.read_voronoi_kernel(ti.Vector([n_j, 1]), sl_i, wpt, cp, bx, b_sl_i, b_cp, b_mn)
        subs = (_decode_voronoi_slacks(b_sl_i), b_cp, b_mn)
    else:
        voronoi_kernels.read_voronoi_kernel(ti.Vector([n_j, 0]), sl_i, wpt, cp, bx, _DUMMY_I32_2D, _DUMMY_I32_2D, _DUMMY_I32_2D)
        subs = None
    return _decode_voronoi_slacks(sl_i), wpt, cp, (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3])), subs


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
        assert surfaces is not None
        if 0 < n_u <= MAX_VORONOI_SURFACES:
            rel_c = _as_c_f32(relief[:n_u])
            eff_c = _as_c_f32(surfaces[0][:n_u])
            mm_c = _as_c_i32(surfaces[1][:n_u])
            spec = voronoi_kernels.VoronoiScanSpec(
                n_u=n_u, u_offset=0, surf_offset=0, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                threshold=float(threshold), do_sub=do_sub_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            sl_i = np.empty((n_j, n_j), dtype=np.int32)
            wpt = np.empty((n_j, 3), dtype=np.int32)
            cp = np.empty((n_j, 5), dtype=np.int32)
            bx = np.empty(4, dtype=np.int32)
            if do_sub:
                tot_b = n_j * VORONOI_SUB_BINS
                b_sl_i = np.empty((tot_b, n_j), dtype=np.int32)
                b_cp = np.empty((tot_b, 5), dtype=np.int32)
                b_mn = np.empty((tot_b, 4), dtype=np.int32)
                voronoi_kernels.voronoi_scan_fused_kernel(
                    spec, vertex_rows, eff_c, mm_c, rel_c, sl_i, wpt, cp, bx, b_sl_i, b_cp, b_mn,
                )
                subs = (_decode_voronoi_slacks(b_sl_i), b_cp, b_mn)
            else:
                voronoi_kernels.voronoi_scan_fused_kernel(
                    spec, vertex_rows, eff_c, mm_c, rel_c, sl_i, wpt, cp, bx, _DUMMY_I32_2D, _DUMMY_I32_2D, _DUMMY_I32_2D,
                )
                subs = None
            return _decode_voronoi_slacks(sl_i), wpt, cp, (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3])), subs
        voronoi_kernels.voronoi_reset_kernel(n_j, do_sub_i, vertex_rows)
        for off in range(0, n_u, MAX_VORONOI_SURFACES):
            if abort_requested():
                raise RuntimeError(f"GpuExecutor aborted: voronoi_scan chunk {off}")
            cnt = min(MAX_VORONOI_SURFACES, n_u - off)
            rel_c = _as_c_f32(relief[off : off + cnt])
            eff_c = _as_c_f32(surfaces[0][off : off + cnt])
            mm_c = _as_c_i32(surfaces[1][off : off + cnt])
            spec = voronoi_kernels.VoronoiScanSpec(
                n_u=cnt, u_offset=off, surf_offset=0, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                threshold=float(threshold), do_sub=do_sub_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            voronoi_kernels.voronoi_scan_chunk_kernel(spec, eff_c, mm_c, rel_c)
        return _read_voronoi_tables(n_j, do_sub)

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
    v_elem, v_free = dual.element_caps, dual.free_caps
    cost_e, cost_f = dual.element_cost, dual.free_cost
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
    need_pre_i = (1 if bool(np.any(mus[:, 3] != 0.0)) else 0) | (2 if bool(np.any(mus[:, 4] != 0.0)) else 0)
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
    lams32 = _as_c_f32(lams)
    mus32 = _as_c_f32(mus)
    ve32 = _as_c_f32(v_elem)
    vf32 = _as_c_f32(v_free)
    ce32 = _as_c_f32(cost_e)
    cf32 = _as_c_f32(cost_f)

    def run():
        global _pincer_eff_tmp, _pincer_grt_tmp, _pincer_mm_tmp, _pincer_spans_tmp
        device.ensure_ready()
        device.ensure_pincer_base_dp(tl_key, tl_payload, slot=slot)
        st = device.slot_state(slot)
        # Always pass `ti.ndarray` buffers to `voronoi_pincer_chunk_kernel` so Taichi compiles exactly 2 SPIR-V
        # variants (`stride == 1` and `stride > 1`) at warmup and never recompiles mid-solve for numpy vs ti.ndarray.
        eff_dev = grt_dev = mm_dev = None
        if n_u > 0:
            if request.surface_id != 0 and st.pincer_surf_id == request.surface_id and st.pincer_eff is not None and st.pincer_n_u == n_u:
                eff_dev, grt_dev, mm_dev = st.pincer_eff, st.pincer_grt, st.pincer_mm
            elif surfaces is None:
                raise ResidentSurfaceMissError(f"Pincer surface {request.surface_id} not resident in slot {slot}")
            else:
                eff_dev, grt_dev, mm_dev = device.ensure_pincer_surface_buffers(slot, n_u)
                pincer_kernels.upload_pincer_surfaces_kernel(
                    n_u, _as_c_f32(surfaces[0]), _as_c_f32(surfaces[1]), _as_c_i32(surfaces[2]),
                    eff_dev, grt_dev, mm_dev,
                )
                st.pincer_surf_id = request.surface_id
                st.pincer_n_u = n_u
                st.pincer_spans_id = 0
        spans_dev = None
        host_spans = row_spans is not None and not use_gpu_spans and n_u > 0
        init_spans_val = -1
        if use_gpu_spans and n_u > 0:
            spans_dev = device.ensure_pincer_spans_buffer(slot, n_u, n_cm_coarse)
            if (
                request.gpu_spans_mode == 1
                or st.pincer_spans_id != request.surface_id
                or st.pincer_spans_stride != stride_i
                or st.pincer_spans_ncm != n_cm_coarse
            ):
                init_spans_val = (min_fm << 8) | max_fm
                st.pincer_spans_id = request.surface_id
                st.pincer_spans_stride = stride_i
                st.pincer_spans_ncm = n_cm_coarse
            track_rows_i = 1
            spans_arg = spans_dev
        elif host_spans:
            assert row_spans is not None
            spans_dev = device.ensure_pincer_spans_buffer(slot, n_u, n_cm_coarse)
            pincer_kernels.copy_pincer_spans_kernel(n_u, n_cm_coarse, _as_c_i32(row_spans), spans_dev)
            st.pincer_spans_id = 0
            track_rows_i = 1
            spans_arg = spans_dev
        else:
            track_rows_i = 0
            spans_arg = _get_dummy_dev_i32_2d()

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

        if 0 < n_u <= MAX_PINCER_SURFACES and not host_spans:
            do_compact = 1 if (request.surface_id != 0 and request.next_surface_id != 0 and want_alive) else 0
            if do_compact:
                eff_tmp, grt_tmp, mm_tmp = _ensure_pincer_tmp_surfaces(n_u)
                s_tmp = _ensure_pincer_tmp_spans(n_u, n_cm_coarse) if use_gpu_spans else _get_dummy_dev_i32_2d()
            else:
                eff_tmp, grt_tmp, mm_tmp = eff_dev, grt_dev, mm_dev
                s_tmp = spans_arg
            dual_flat = np.concatenate((lams32.ravel(), mus32.ravel(), ve32.ravel(), vf32.ravel(), ce32.ravel(), cf32.ravel()))
            bx = np.empty(8, dtype=np.int32)
            spec = voronoi_kernels.VoronoiPincerSpec(
                track_rows=track_rows_i, do_timing=int(do_timing), n_u=n_u, u_offset=0, surf_offset=0, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                min_ft=min_ft, min_ff=min_ff,
                threshold=float(threshold), c_pp=float(c_pp), margin=float(margin),
                w_ov_minus_ff=float(w_ov_m_ff), w_ov_minus_ft=float(w_ov_m_ft),
                w_ov_minus_ff_pos=float(max(0.0, w_ov_m_ff)), w_ov_minus_ft_pos=float(max(0.0, w_ov_m_ft)),
                do_sub=do_sub_i, need_pre=need_pre_i, stride=stride_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            fuse_alive = n_u if alive is not None else 0
            tail_alive = alive if alive is not None else _DUMMY_I32_1D
            pincer_kernels.pincer_scan_fused_kernel(
                spec, stride_i == 1,
                ti.Vector([n_j, do_sub_i, fuse_alive, int(do_timing), init_spans_val, do_compact, n_cm_coarse, 1 if use_gpu_spans else 0]),
                dual_flat, spans_arg, eff_dev, grt_dev, mm_dev, eff_tmp, grt_tmp, mm_tmp, s_tmp,
                sl_i, v_meta, bx, b_sl_i, b_meta, tail_alive, timing,
            )
            narrower = (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3]))
            alive_bool = (alive != 0) if alive is not None else None
            if do_compact:
                n_alive, did_surf, did_spans, new_n_cm = int(bx[4]), int(bx[5]), int(bx[6]), int(bx[7])
                if narrower[0] <= narrower[1] and n_alive > 0:
                    if did_surf:
                        st.pincer_eff, _pincer_eff_tmp = eff_tmp, eff_dev
                        st.pincer_grt, _pincer_grt_tmp = grt_tmp, grt_dev
                        st.pincer_mm, _pincer_mm_tmp = mm_tmp, mm_dev
                    if did_spans:
                        st.pincer_spans, _pincer_spans_tmp = s_tmp, spans_dev
                    st.pincer_surf_id = request.next_surface_id
                    st.pincer_n_u = n_alive
                    if use_gpu_spans and spans_dev is not None:
                        st.pincer_spans_id = request.next_surface_id
                        st.pincer_spans_stride = stride_i
                        st.pincer_spans_ncm = new_n_cm
                    else:
                        st.pincer_spans_id = 0
                else:
                    st.pincer_surf_id = 0
                    st.pincer_spans_id = 0
        else:
            if init_spans_val >= 0 and spans_dev is not None:
                pincer_kernels.init_pincer_spans_kernel(n_u, n_cm_coarse, init_spans_val, spans_dev)
            voronoi_kernels.pincer_prep_kernel(ti.Vector([n_j, do_sub_i, int(do_timing)]), lams32, mus32, ve32, vf32, ce32, cf32)
            last_off, last_cnt = 0, 0
            for off in range(0, n_u, MAX_PINCER_SURFACES):
                if abort_requested():
                    raise RuntimeError(f"GpuExecutor aborted: voronoi_pincer_scan chunk {off}")
                cnt = min(MAX_PINCER_SURFACES, n_u - off)
                spec = voronoi_kernels.VoronoiPincerSpec(
                    track_rows=track_rows_i, do_timing=int(do_timing), n_u=cnt, u_offset=off, surf_offset=off, n_j=n_j,
                    min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                    min_ft=min_ft, min_ff=min_ff,
                    threshold=float(threshold), c_pp=float(c_pp), margin=float(margin),
                    w_ov_minus_ff=float(w_ov_m_ff), w_ov_minus_ft=float(w_ov_m_ft),
                    w_ov_minus_ff_pos=float(max(0.0, w_ov_m_ff)), w_ov_minus_ft_pos=float(max(0.0, w_ov_m_ft)),
                    do_sub=do_sub_i, need_pre=need_pre_i, stride=stride_i,
                    cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
                )
                pincer_kernels.voronoi_pincer_chunk_kernel(spec, stride_i == 1, spans_arg, eff_dev, grt_dev, mm_dev)
                last_off, last_cnt = off, cnt
                if alive is not None and off + cnt < n_u:
                    voronoi_kernels.read_voronoi_alive_kernel(cnt, alive[off : off + cnt])
            if host_spans:
                assert row_spans is not None and spans_dev is not None
                pincer_kernels.copy_pincer_spans_kernel(n_u, n_cm_coarse, spans_dev, row_spans)
            bx = np.empty(4, dtype=np.int32)
            fuse_alive = last_cnt if (alive is not None and last_cnt > 0) else 0
            tail_alive = alive[last_off:] if alive is not None and fuse_alive else _DUMMY_I32_1D
            pincer_kernels.read_pincer_kernel(
                ti.Vector([n_j, do_sub_i, fuse_alive, int(do_timing)]), sl_i, v_meta, bx, b_sl_i, b_meta, tail_alive, timing
            )
            narrower = (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3]))
            alive_bool = (alive != 0) if alive is not None else None
            if request.surface_id != 0 and request.next_surface_id != 0 and alive_bool is not None and n_u > 0:
                n_alive = int(np.count_nonzero(alive_bool))
                if narrower[0] <= narrower[1] and n_alive > 0:
                    do_surf = 1 if n_alive < n_u else 0
                    lo_cm = (narrower[0] - min_cm) // stride_i if use_gpu_spans else 0
                    hi_cm = (narrower[1] - min_cm) // stride_i + 1 if use_gpu_spans else 0
                    new_n_cm = (hi_cm - lo_cm) if use_gpu_spans else 0
                    do_spans = 1 if (use_gpu_spans and spans_dev is not None and (n_alive < n_u or lo_cm > 0 or new_n_cm != n_cm_coarse)) else 0
                    if do_surf or do_spans:
                        alive_idx = np.flatnonzero(alive_bool).astype(np.int32)
                        eff_tmp, grt_tmp, mm_tmp = _ensure_pincer_tmp_surfaces(n_alive) if do_surf else (eff_dev, grt_dev, mm_dev)
                        s_src = spans_dev if do_spans else _get_dummy_dev_i32_2d()
                        s_tmp = _ensure_pincer_tmp_spans(n_alive, new_n_cm) if do_spans else _get_dummy_dev_i32_2d()
                        pincer_kernels.compact_pincer_state_kernel(
                            n_alive, do_surf, do_spans, lo_cm, new_n_cm, alive_idx,
                            eff_dev, grt_dev, mm_dev, eff_tmp, grt_tmp, mm_tmp, s_src, s_tmp,
                        )
                        if do_surf:
                            st.pincer_eff, _pincer_eff_tmp = eff_tmp, eff_dev
                            st.pincer_grt, _pincer_grt_tmp = grt_tmp, grt_dev
                            st.pincer_mm, _pincer_mm_tmp = mm_tmp, mm_dev
                        if do_spans:
                            st.pincer_spans, _pincer_spans_tmp = s_tmp, spans_dev
                    st.pincer_surf_id = request.next_surface_id
                    st.pincer_n_u = n_alive
                    if use_gpu_spans and spans_dev is not None:
                        st.pincer_spans_id = request.next_surface_id
                        st.pincer_spans_stride = stride_i
                        st.pincer_spans_ncm = new_n_cm
                    else:
                        st.pincer_spans_id = 0
                else:
                    st.pincer_surf_id = 0
                    st.pincer_spans_id = 0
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
    """Warm up every production GPU kernel on a synthetic song so real solves skip kernel compilation."""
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
    _eval_seed_and_polish(inputs, centers, payload, lambda _w: None, (1, 1, 1))
    _eval_genomes(inputs, centers, None, lambda _w: None, 1)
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
    # Warm both compiled stride paths plus GPU-resident surface upload, span init, and compaction kernels.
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
    # Trigger compact_pincer_state_kernel compilation explicitly (1 alive of 2).
    st0 = device.slot_state(0)
    eff_t, grt_t, mm_t = _ensure_pincer_tmp_surfaces(1)
    sp_t = _ensure_pincer_tmp_spans(1, 3)
    pincer_kernels.compact_pincer_state_kernel(
        1, 1, 1, 0, 3, np.array([0], dtype=np.int32),
        st0.pincer_eff, st0.pincer_grt, st0.pincer_mm, eff_t, grt_t, mm_t, st0.pincer_spans, sp_t,
    )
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
