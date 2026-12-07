"""GPU exact solver operations on the GPU executor's thread: exact batch gem evaluation, fused on-device 1-swap
primal seeding + polish, and unified Voronoi/8x8-subbox dual-ceiling scanning (for both Base and FG). warmup runs
each kernel once on a synthetic song so real solves find every kernel compiled."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.chart import Chart
from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload, build_timeline_payload
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.solver.ftff_combos import ftff_shortlist, reachable_ftff_keys
from gear_optimizer.solver.genetic_pipeline import GaInputs
from gear_optimizer.solver.timing_envelope import TimedSong

from . import device, fields, kernels
from .fields import (
    MAX_GENOMES,
    MAX_SLOTS,
    MAX_SWAP_CENTERS,
    MAX_VORONOI_SURFACES,
    MAX_VORONOI_VERTICES,
    VORONOI_NEG_INF,
    VORONOI_SLACK_SCALE,
    VORONOI_SUB_BINS,
    VORONOI_SUB_SIDE,
)
from .runtime import ti
from .scoring import gpu_color_flags

_BATCH_GENOMES = MAX_GENOMES
_VULKAN_RETRIES = 1
_DUMMY_F32_2D = np.zeros((1, 4), dtype=np.float32)
_DUMMY_I32_2D = np.zeros((1, 1), dtype=np.int32)


def _is_vulkan_semaphore_failure(exc: BaseException) -> bool:
    msg = str(exc)
    return ("failed to create semaphore" in msg) or ("RHI Error" in msg and "semaphore" in msg)


def _with_vulkan_retry(fn: Callable[[], Any]) -> Any:
    for attempt in range(_VULKAN_RETRIES + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt >= _VULKAN_RETRIES or not _is_vulkan_semaphore_failure(exc):
                raise
            device.hard_reset(str(exc).splitlines()[0][:200])
    raise AssertionError("the loop returns or raises")


def _prepare_eval_device(inputs: GaInputs, payload: Any) -> tuple[Any, tuple[object]]:
    device.ensure_ready()
    if payload is not None:
        device.upload_timeline(None if inputs.timed_song is None else inputs.timed_song.timeline_key, payload)
    device.upload_items(inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr)
    return gpu_color_flags(inputs.color_flags), device.upload_shortlist(inputs.ftff_shortlist)


def _eval_genomes(
    inputs: GaInputs,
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
        kernels.load_population_kernel(sub, m)
        kernels.evaluate_kernel(m, flags, *shortlist, min_floor)
        if on_submitted is not None and off == 0:
            on_submitted()
        out_slice = np.empty((m, 14), dtype=np.int32)
        kernels.read_evaluated_kernel(m, out_slice)
        out[off : off + m] = out_slice
    return out[:, :7], out[:, 7:14]


def _eval_seed_and_polish(
    inputs: GaInputs,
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
    m_cnt = int(inputs.slot_count[6])
    mini_hood = 3 * max(0, m_cnt - 3) if m_cnt >= 3 else 0
    hood_per = gear_hood + mini_hood
    n1_bound = min(MAX_GENOMES, n_c + eff_exp * hood_per)
    n2_bound = min(MAX_GENOMES, n1_bound + eff_pol2 * hood_per)
    n3_bound = min(MAX_GENOMES, n2_bound + eff_pol3 * hood_per)
    # Queue all 3 waves asynchronously on the device before a single readback sync (zero intermediate host stalls).
    kernels.seed_init_expand_kernel(c_arr, n_c, eff_exp, n1_bound, n3_bound)
    kernels.evaluate_kernel(n1_bound, flags, *shortlist, 0)
    if eff_pol2 > 0:
        kernels.seed_pick_expand_kernel(eff_pol2, n2_bound)
        kernels.evaluate_kernel(n2_bound, flags, *shortlist, 0)
    if eff_pol3 > 0:
        kernels.seed_pick_expand_kernel(eff_pol3, n3_bound)
        kernels.evaluate_kernel(n3_bound, flags, *shortlist, 0)
    if on_submitted is not None:
        on_submitted()
    g_out = np.empty((n3_bound, MAX_SLOTS), dtype=np.int32)
    e_out = np.empty((n3_bound, 14), dtype=np.int32)
    cnt_out = np.empty(1, dtype=np.int32)
    kernels.read_seed_polish_kernel(n3_bound, g_out, e_out, cnt_out)
    used = min(n3_bound, int(cnt_out[0]))
    return g_out[:used], e_out[:used, :7], e_out[:used, 7:14]


def _run_with_timeline(
    inputs: GaInputs, abort_requested: Callable[[], bool], run_fn: Callable[[Any, Callable[[str], None]], Any]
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

    return _with_vulkan_retry(run)


def eval_genomes(
    inputs: GaInputs,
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
    inputs: GaInputs,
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


def voronoi_scan(
    surfaces: tuple[np.ndarray, np.ndarray | None, np.ndarray],
    relief: np.ndarray,
    vertices: tuple[np.ndarray, np.ndarray],
    box: tuple[int, int, int, int],
    params: tuple[float, float, bool],
    abort_requested: Callable[[], bool],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int], tuple[np.ndarray, np.ndarray, np.ndarray] | None]:
    """Run unified contention-free GPU Voronoi (+ optional 8x8 sub-box) scan for Base (`great is None`) or FG.

    Supports arbitrary surface counts by chunking in blocks of `MAX_VORONOI_SURFACES`. Returns
    `(v_slacks_f64, v_worst_pt, v_caps, surviving_box, subboxes_or_none)`.
    """
    eff_arr, great_arr, mm_arr = surfaces
    values, prices = vertices
    min_cm, max_cm, min_fm, max_fm = box
    threshold, c_pp, do_sub = params
    n_u = eff_arr.shape[0]
    n_j = values.shape[0]
    if n_j > MAX_VORONOI_VERTICES:
        raise ValueError(f"voronoi_scan supports at most {MAX_VORONOI_VERTICES} vertices, got {n_j}")
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before voronoi_scan")

    has_g = 1 if great_arr is not None else 0
    do_sub_i = 1 if do_sub else 0
    cm_step = max(1, (max_cm - min_cm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + VORONOI_SUB_SIDE) // VORONOI_SUB_SIDE)
    val32 = np.ascontiguousarray(values, dtype=np.float32)
    p1_32 = np.ascontiguousarray(prices[:, 1], dtype=np.float32)
    p2_32 = np.ascontiguousarray(prices[:, 2], dtype=np.float32)

    def run():
        device.ensure_ready()
        kernels.voronoi_reset_kernel(n_j, do_sub_i)
        for off in range(0, n_u, MAX_VORONOI_SURFACES):
            if abort_requested():
                raise RuntimeError(f"GpuExecutor aborted: voronoi_scan chunk {off}")
            cnt = min(MAX_VORONOI_SURFACES, n_u - off)
            eff_c = np.ascontiguousarray(eff_arr[off : off + cnt], dtype=np.float32)
            grt_c = _DUMMY_F32_2D if great_arr is None else np.ascontiguousarray(great_arr[off : off + cnt], dtype=np.float32)
            mm_c = np.ascontiguousarray(mm_arr[off : off + cnt], dtype=np.int32)
            rel_c = np.ascontiguousarray(relief[off : off + cnt], dtype=np.float32)
            kernels.upload_voronoi_surfaces_kernel(cnt, has_g, eff_c, grt_c, mm_c)
            kernels.upload_voronoi_vertices_kernel(cnt, 0, n_j, rel_c, val32, p1_32, p2_32)
            spec = kernels.VoronoiScanSpec(
                n_u=cnt, u_offset=off, n_j=n_j,
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                threshold=float(threshold), has_great=has_g, c_pp=float(c_pp), do_sub=do_sub_i,
                cm_lo=min_cm, cm_step=cm_step, fm_lo=min_fm, fm_step=fm_step,
            )
            kernels.voronoi_scan_chunk_kernel(spec)
        sl_i = np.empty((n_j, n_j), dtype=np.int32)
        wpt = np.empty((n_j, 3), dtype=np.int32)
        cp = np.empty((n_j, 5), dtype=np.int32)
        bx = np.empty(4, dtype=np.int32)
        if do_sub:
            tot_b = n_j * VORONOI_SUB_BINS
            b_sl_i = np.empty((tot_b, n_j), dtype=np.int32)
            b_cp = np.empty((tot_b, 5), dtype=np.int32)
            b_mn = np.empty((tot_b, 4), dtype=np.int32)
            kernels.read_voronoi_kernel(ti.Vector([n_j, 1]), sl_i, wpt, cp, bx, b_sl_i, b_cp, b_mn)
            subs = (
                np.where(b_sl_i > VORONOI_NEG_INF // 2, b_sl_i.astype(np.float64) / VORONOI_SLACK_SCALE, -1.0e18),
                b_cp,
                b_mn,
            )
        else:
            kernels.read_voronoi_kernel(ti.Vector([n_j, 0]), sl_i, wpt, cp, bx, _DUMMY_I32_2D, _DUMMY_I32_2D, _DUMMY_I32_2D)
            subs = None
        sl_f = np.where(sl_i > VORONOI_NEG_INF // 2, sl_i.astype(np.float64) / VORONOI_SLACK_SCALE, -1.0e18)
        return sl_f, wpt, cp, (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3])), subs

    return _with_vulkan_retry(run)


def _warmup_song() -> TimedSong:
    """A synthetic 48-note song whose Perfect envelopes are the chart itself."""
    timestamps = np.linspace(0.0, 18.0, 48, dtype=np.float32)
    chart = Chart(
        header={"Song Name": "__ga_warmup__", "Difficulty": "Warmup"},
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
    inputs = GaInputs(
        timed_song=song,
        curves=curves,
        color_flags=color_flags,
        num_runs=1,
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
        (np.ones((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.float32), np.zeros((2, 4), dtype=np.int32)),
        np.zeros((2, 2), dtype=np.float32),
        (np.full(2, 500.0, dtype=np.float64), np.zeros((2, 5), dtype=np.float64)),
        (0, 10, 0, 10),
        (1.0, 0.0, True),
        lambda: False,
    )
    ti.sync()
