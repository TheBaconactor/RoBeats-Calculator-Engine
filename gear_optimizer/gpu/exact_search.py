"""GPU exact solver operations on the GPU executor's thread: exact batch gem evaluation, fused on-device 1-swap
primal seeding + polish, and unified Voronoi/8x8-subbox dual-ceiling scanning (for both Base and FG). warmup runs
each kernel once on a synthetic song so real solves find every kernel compiled."""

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
from .runtime import ti
from .scoring import gpu_color_flags

_BATCH_GENOMES = MAX_GENOMES
_DUMMY_I32_1D = np.zeros(1, dtype=np.int32)
_DUMMY_I32_2D = np.zeros((1, 1), dtype=np.int32)
_NO_TIMING_CELLS = np.empty((0, 8), dtype=np.int32)


def _prepare_eval_device(inputs: SearchInputs, payload: Any) -> tuple[Any, tuple[object]]:
    device.ensure_ready()
    if payload is not None:
        device.upload_timeline(inputs.timed_song.timeline_key, payload)
    device.upload_items(inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr)
    return gpu_color_flags(inputs.color_flags), device.upload_shortlist(inputs.ftff_shortlist)


def _eval_genomes(
    inputs: SearchInputs,
    genomes: np.ndarray,
    payload: Any,
    check: Callable[[str], None],
    min_floor: int,
    on_submitted: Callable[[], None] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    flags, shortlist = _prepare_eval_device(inputs, payload)
    n = genomes.shape[0]
    out = np.empty((n, 14), dtype=np.int32)
    for off in range(0, n, _BATCH_GENOMES):
        check(f"before genome batch {off}")
        m = min(_BATCH_GENOMES, n - off)
        sub = np.ascontiguousarray(genomes[off : off + m], dtype=np.int32)
        upload_kernels.load_population_kernel(sub, m)
        base_eval_kernels.evaluate_kernel(m, flags, *shortlist, min_floor)
        if on_submitted is not None and off == 0:
            on_submitted()
        base_eval_kernels.read_evaluated_kernel(m, out[off : off + m])
    return out[:, :7], out[:, 7:14]


def _eval_seed_and_polish(
    inputs: SearchInputs,
    centers: np.ndarray,
    payload: Any,
    check: Callable[[str], None],
    waves: tuple[int, int, int],
    on_submitted: Callable[[], None] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    check("before seed_and_polish")
    flags, shortlist = _prepare_eval_device(inputs, payload)
    n_expand, n_pol2, n_pol3 = waves
    c_arr = np.ascontiguousarray(centers[:MAX_SWAP_CENTERS], dtype=np.int32)
    n_c = c_arr.shape[0]
    eff_exp = min(n_c, max(0, n_expand))
    eff_pol2 = min(MAX_SWAP_CENTERS, max(0, n_pol2))
    eff_pol3 = min(MAX_SWAP_CENTERS - eff_pol2, max(0, n_pol3))
    gear_hood = sum(max(0, int(inputs.slot_count[s]) - 1) for s in range(6))
    mini_hood = 3 * (int(inputs.slot_count[6]) - 3)
    hood_per = gear_hood + mini_hood
    n1_bound = min(MAX_GENOMES, n_c + eff_exp * hood_per)
    n2_bound = min(MAX_GENOMES, n1_bound + eff_pol2 * hood_per)
    n3_bound = min(MAX_GENOMES, n2_bound + eff_pol3 * hood_per)
    # Queue all 3 waves asynchronously on the device before a single readback sync (zero intermediate host stalls).
    polish_kernels.seed_init_expand_kernel(c_arr, n_c, eff_exp, n1_bound, n3_bound)
    base_eval_kernels.evaluate_kernel(n1_bound, flags, *shortlist, 0)
    if eff_pol2 > 0:
        polish_kernels.seed_pick_expand_kernel(eff_pol2, n2_bound)
        base_eval_kernels.evaluate_kernel(n2_bound, flags, *shortlist, 0)
    if eff_pol3 > 0:
        polish_kernels.seed_pick_expand_kernel(eff_pol3, n3_bound)
        base_eval_kernels.evaluate_kernel(n3_bound, flags, *shortlist, 0)
    if on_submitted is not None:
        on_submitted()
    g_out = np.empty((n3_bound, MAX_SLOTS), dtype=np.int32)
    e_out = np.empty((n3_bound, 14), dtype=np.int32)
    cnt_out = np.empty(1, dtype=np.int32)
    polish_kernels.read_seed_polish_kernel(n3_bound, g_out, e_out, cnt_out)
    used = min(n3_bound, int(cnt_out[0]))
    return g_out[:used], e_out[:used, :7], e_out[:used, 7:14]


def _run_with_timeline(
    inputs: SearchInputs, abort_requested: Callable[[], bool], run_fn: Callable[[Any, Callable[[str], None]], Any]
) -> Any:
    def check(where: str) -> None:
        if abort_requested():
            raise RuntimeError(f"GpuExecutor aborted: {where}")

    payload = None
    timeline_key = None if inputs.timed_song is None else inputs.timed_song.timeline_key

    def run():
        nonlocal payload
        if timeline_key is None or not device.has_timeline(timeline_key):
            payload = payload or build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload
        return run_fn(payload, check)

    return device.with_vulkan_retry(run)


def eval_base_then_fg(inputs: SearchInputs, genomes: np.ndarray, bundle: FgResponseFrontierScoringBundle,
                      min_floor: int, abort_requested: Callable[[], bool]) -> tuple[np.ndarray, np.ndarray, dict]:
    """Keep Base stats and floors on the device through FG and download both sets of winners together."""
    from .fg_upload import upload_fg_bundle

    def run(payload, check):
        flags, shortlist = _prepare_eval_device(inputs, payload)
        n_notes = inputs.timed_song.chart.total_notes
        buffers = upload_fg_bundle(bundle, min(n_notes, 100), max(0, n_notes - 100))
        chart = inputs.timed_song.chart
        step = min(_BATCH_GENOMES, fields.FG_MAX_BATCH)
        packed = np.empty((len(genomes), 22), dtype=np.int32)
        for offset in range(0, len(genomes), step):
            check("before fused Base and FG")
            batch = np.ascontiguousarray(genomes[offset:offset + step], dtype=np.int32)
            upload_kernels.load_population_kernel(batch, len(batch))
            base_eval_kernels.evaluate_kernel(len(batch), flags, *shortlist, 0)
            check("before fg_score_chunk")
            fg_scoring.score_into(
                packed[offset:offset + step], fields.GEM_BUDGET, inputs.color_flags,
                int(chart.primary == chart.secondary), buffers, min_floor=min_floor,
            )
        base, stats = packed[:, 8:15], packed[:, 15:]
        floors = np.maximum(min_floor, base[:, 0] + 1)
        return base, stats, fg_scoring.decode_winners(bundle, packed[:, :8], stats, floors)

    return _run_with_timeline(inputs, abort_requested, run)


def eval_genomes(
    inputs: SearchInputs,
    genomes: np.ndarray,
    abort_requested: Callable[[], bool],
    *,
    min_floor: int = 0,
    on_submitted: Callable[[], None] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Exact GPU evaluation of arbitrary `(N, 9)` genomes; returns `(results (N, 7), base_stats (N, 7))`."""
    return _run_with_timeline(
        inputs, abort_requested,
        lambda payload, check: _eval_genomes(inputs, genomes, payload, check, min_floor, on_submitted),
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
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fused GPU 3-wave primal seeding: evaluates `centers` + 1-swap neighbors, then 1-swap polishes top distinct-stat
    winners across waves 2 and 3 in one device submission; returns `(genomes, results, base_stats)`."""
    return _run_with_timeline(
        inputs, abort_requested,
        lambda payload, check: _eval_seed_and_polish(inputs, centers, payload, check, (n_expand, n_polish, n_polish3), on_submitted),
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
    eff_arr, mm_arr = surfaces
    values, prices = vertices
    min_cm, max_cm, min_fm, max_fm = box
    threshold, do_sub = params
    n_u, n_j = eff_arr.shape[0], values.shape[0]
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
        voronoi_kernels.voronoi_reset_kernel(n_j, do_sub_i, vertex_rows)
        for off in range(0, n_u, MAX_VORONOI_SURFACES):
            if abort_requested():
                raise RuntimeError(f"GpuExecutor aborted: voronoi_scan chunk {off}")
            cnt = min(MAX_VORONOI_SURFACES, n_u - off)
            eff_c = np.ascontiguousarray(eff_arr[off : off + cnt], dtype=np.float32)
            mm_c = np.ascontiguousarray(mm_arr[off : off + cnt], dtype=np.int32)
            rel_c = np.ascontiguousarray(relief[off : off + cnt], dtype=np.float32)
            spec = voronoi_kernels.VoronoiScanSpec(
                n_u=cnt, u_offset=off, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                threshold=float(threshold), do_sub=do_sub_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            voronoi_kernels.voronoi_scan_chunk_kernel(spec, eff_c, mm_c, rel_c)
        return _read_voronoi_tables(n_j, do_sub)

    return device.with_vulkan_retry(run)


def voronoi_pincer_scan(request: PincerScanRequest, abort_requested: Callable[[], bool]) -> PincerScanResult:
    """Run point-wise GPU FG Pincer Voronoi scan with the lease's timeline, including after reset."""
    tl_key, tl_payload = request.key, request.payload
    eff_arr, great_arr, mm_arr = request.surfaces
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
    n_u, n_j = eff_arr.shape[0], lams.shape[0]
    if n_j > MAX_VORONOI_VERTICES:
        raise ValueError(f"voronoi_pincer_scan supports at most {MAX_VORONOI_VERTICES} vertices, got {n_j}")
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before voronoi_pincer_scan")

    do_sub_i = 1 if do_sub else 0
    need_pre_i = (1 if bool(np.any(mus[:, 3] != 0.0)) else 0) | (2 if bool(np.any(mus[:, 4] != 0.0)) else 0)
    stride_i = max(1, int(stride))
    if row_spans is not None:
        expected = (n_u, (max_cm - min_cm) // stride_i + 1)
        if do_sub or stride_i == 1 or row_spans.shape != expected:
            raise ValueError("Pincer row spans require a matching coarse cut grid")
    cm_step = max(1, (max_cm - min_cm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    lams32 = np.ascontiguousarray(lams, dtype=np.float32)
    mus32 = np.ascontiguousarray(mus, dtype=np.float32)
    ve32 = np.ascontiguousarray(v_elem, dtype=np.float32)
    vf32 = np.ascontiguousarray(v_free, dtype=np.float32)
    ce32 = np.ascontiguousarray(cost_e, dtype=np.float32)
    cf32 = np.ascontiguousarray(cost_f, dtype=np.float32)

    def run():
        device.ensure_ready()
        device.ensure_pincer_base_dp(tl_key, tl_payload)
        voronoi_kernels.pincer_prep_kernel(ti.Vector([n_j, do_sub_i, int(do_timing)]), lams32, mus32, ve32, vf32, ce32, cf32)
        alive = np.empty(n_u, dtype=np.int32) if want_alive else None
        last_off, last_cnt = 0, 0
        for off in range(0, n_u, MAX_PINCER_SURFACES):
            if abort_requested():
                raise RuntimeError(f"GpuExecutor aborted: voronoi_pincer_scan chunk {off}")
            cnt = min(MAX_PINCER_SURFACES, n_u - off)
            eff_c = np.ascontiguousarray(eff_arr[off : off + cnt], dtype=np.float32)
            grt_c = np.ascontiguousarray(great_arr[off : off + cnt], dtype=np.float32)
            mm_c = np.ascontiguousarray(mm_arr[off : off + cnt], dtype=np.int32)
            spec = voronoi_kernels.VoronoiPincerSpec(
                track_rows=int(row_spans is not None), do_timing=int(do_timing), n_u=cnt, u_offset=off, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                min_ft=min_ft, min_ff=min_ff,
                threshold=float(threshold), c_pp=float(c_pp), margin=float(margin),
                w_ov_minus_ff=float(w_ov_m_ff), w_ov_minus_ft=float(w_ov_m_ft),
                w_ov_minus_ff_pos=float(max(0.0, w_ov_m_ff)), w_ov_minus_ft_pos=float(max(0.0, w_ov_m_ft)),
                do_sub=do_sub_i, need_pre=need_pre_i, stride=stride_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            spans = _DUMMY_I32_2D if row_spans is None else row_spans
            pincer_kernels.voronoi_pincer_chunk_kernel(spec, stride_i == 1, spans, eff_c, grt_c, mm_c)
            last_off, last_cnt = off, cnt
            if alive is not None and off + cnt < n_u:
                voronoi_kernels.read_voronoi_alive_kernel(cnt, alive[off : off + cnt])
        sl_i = np.empty((n_j, n_j), dtype=np.int32)
        v_meta = np.empty((n_j, 14), dtype=np.int32)
        bx = np.empty(4, dtype=np.int32)
        tot_b = n_j * VORONOI_SUB_BINS
        b_sl_i = np.empty((tot_b, n_j), dtype=np.int32) if do_sub else _DUMMY_I32_2D
        b_meta = np.empty((tot_b, 11), dtype=np.int32) if do_sub else _DUMMY_I32_2D
        timing = _DUMMY_I32_2D
        if do_timing:
            post = np.unique(mm_arr[:, 0] * GRID_SIZE + mm_arr[:, 2])
            timing = np.empty((post.size, 7), dtype=np.int32)
            timing[:, 0] = post
        fuse_alive = last_cnt if (alive is not None and last_cnt > 0) else 0
        tail_alive = alive[last_off:] if alive is not None and fuse_alive else _DUMMY_I32_1D
        pincer_kernels.read_pincer_kernel(
            ti.Vector([n_j, do_sub_i, fuse_alive, int(do_timing)]), sl_i, v_meta, bx, b_sl_i, b_meta, tail_alive, timing
        )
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
            (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3])),
            (alive != 0 if alive is not None else None),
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
    # Both compiled paths are needed on real songs. Timing collection is a runtime flag.
    for stride in (1, 4):
        voronoi_pincer_scan(PincerScanRequest(
            song.timeline_key, payload,
            (np.ones((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.int32)),
            PincerDual(
                np.zeros((2, 5), dtype=np.float64),
                np.zeros((2, 5), dtype=np.float64),
                np.full((2, fields.GEM_BUDGET + 1), 500.0, dtype=np.float64),
                np.full((2, fields.GEM_BUDGET + 1), 500.0, dtype=np.float64),
                np.zeros((fields.VORONOI_PINCER_COST_ROWS, fields.VORONOI_PINCER_K + 1), dtype=np.float64),
                np.zeros((fields.VORONOI_PINCER_COST_ROWS, fields.VORONOI_PINCER_K + 1), dtype=np.float64),
            ),
            (0, 10, 0, 10),
            1.0, 0.0, 50.0, 0, 0, 6.0, 6.0, True, True, stride, stride == 1),
            lambda: False,
        )
    fg_bundle = _warmup_fg_bundle()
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
        1.0, 0.0),
        lambda: False,
    )
    ti.sync()
