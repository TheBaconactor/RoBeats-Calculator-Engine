"""A song end to end: prepare_native_song -> run_exact_search (GPU-accelerated capless Exact Voronoi Branch-and-Cut for Base and
GPU Point-Wise Pincer Branch-and-Cut for Force Greats, overlapped with loading the FG scoring bundle) -> finish_song
(decode -> FG plan -> FG materialization -> SongSolve, host only)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.domain.jobs import SongTask
from gear_optimizer.pipeline.results import SongSolve


def _gpu_eval_batch(
    inputs: Any, genomes: np.ndarray, min_floor: int, *, on_submitted: Callable[[], None] | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """On the GPU owner thread: exact batch evaluation of genomes via gpu.exact_search.eval_genomes."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.exact_search import eval_genomes

    return eval_genomes(inputs, genomes, get_gpu_executor().abort_requested, min_floor=min_floor, on_submitted=on_submitted)


def _gpu_seed_polish(
    inputs: Any, centers: np.ndarray, *, on_submitted: Callable[[], None] | None = None
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """On the GPU owner thread: fused 3-wave primal seeding + 1-swap polish."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.exact_search import eval_seed_and_polish

    return eval_seed_and_polish(inputs, centers, get_gpu_executor().abort_requested, on_submitted=on_submitted)


def _gpu_voronoi_scan(
    surfaces: tuple[np.ndarray, np.ndarray],
    relief: np.ndarray,
    vertices: tuple[np.ndarray, np.ndarray],
    box: tuple[int, int, int, int],
    params: tuple[float, bool],
):
    """On the GPU owner thread: contention-free Base Voronoi + 8x8 sub-box scan."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.exact_search import voronoi_scan

    return voronoi_scan(surfaces, relief, vertices, box, params, get_gpu_executor().abort_requested)


def _gpu_pincer_scan(
    timeline_ctx: tuple[tuple | None, Any],
    surfaces: tuple[np.ndarray, np.ndarray, np.ndarray],
    dual_tables: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    box: tuple[int, int, int, int],
    params: tuple[float, float, float, int, int, float, float, bool, bool, int, bool],
    spans: np.ndarray | None,
):
    """On the GPU owner thread: exact point-wise FG Pincer Voronoi + 8x8 sub-box scan."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.exact_search import voronoi_pincer_scan

    return voronoi_pincer_scan(timeline_ctx, surfaces, dual_tables, box, params, get_gpu_executor().abort_requested, spans)


def _gpu_extract_fg_pincer(
    frontiers: tuple[Any, tuple[tuple | None, Any]],
    shortlist: Any,
    notes: tuple[int, int],
    boxes: tuple[int, int, int, int, int, int, int, int],
    dual_pair: tuple[np.ndarray, np.ndarray],
    fg_params: tuple[float, float],
):
    """On the GPU owner thread: parallel FG Pincer surface extraction from resident VRAM tables."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.fg_scoring import extract_fg_pincer_gpu

    return extract_fg_pincer_gpu(
        frontiers, shortlist, notes, boxes, dual_pair, fg_params, get_gpu_executor().abort_requested
    )


def _gpu_eval_fg_batch(
    base_components: np.ndarray,
    song: Any,
    selected_color: str,
    scoring_bundle: Any,
    floors: np.ndarray | None,
) -> dict:
    """On the GPU owner thread: exact batch FG gem evaluation via gpu.fg_scoring.eval_fg_batch."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.fg_scoring import eval_fg_batch

    return eval_fg_batch(
        base_components, song, selected_color, scoring_bundle,
        floors=floors, abort_requested=get_gpu_executor().abort_requested,
    )


def run_exact_search(song: Any, executor: Any) -> tuple:
    """Solve a prepared song's Base and FG boards via capless GPU Exact Voronoi + Pincer Branch-and-Cut,
    overlapping FG bundle loading with the fused GPU seed+polish pass."""
    from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload
    from gear_optimizer.pipeline.fg import fg_turn, prepare_fg_static
    from gear_optimizer.solver.exact_bnb import ExactCallbacks, solve_base_exact

    inputs = song.gpu_inputs
    fg_loaded = song.runtime.fg.fg_response_scoring_bundle is not None

    def load_fg() -> None:
        nonlocal fg_loaded
        if not fg_loaded and song.runtime.fg.fg_response_scoring_bundle is None:
            prepare_fg_static(song)
            fg_loaded = True

    def evaluate_batch(
        genomes: np.ndarray, min_floor: int, on_submitted: Callable[[], None] | None
    ) -> tuple[np.ndarray, np.ndarray]:
        return executor.call(_gpu_eval_batch, inputs, genomes, min_floor, on_submitted=on_submitted)

    def seed_and_polish(
        centers: np.ndarray, on_submitted: Callable[[], None] | None
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        return executor.call(_gpu_seed_polish, inputs, centers, on_submitted=on_submitted)

    def scan_voronoi(surfaces, relief, vertices, box, params):
        return executor.call(_gpu_voronoi_scan, surfaces, relief, vertices, box, params)

    def scan_pincer(tl_ctx, surfaces, dual_tables, box, params, spans):
        return executor.call(_gpu_pincer_scan, tl_ctx, surfaces, dual_tables, box, params, spans)

    def extract_fg_pincer(frontiers, shortlist, notes, boxes, dual_pair, fg_params):
        return executor.call(_gpu_extract_fg_pincer, frontiers, shortlist, notes, boxes, dual_pair, fg_params)

    def evaluate_fg(base_components: np.ndarray, floors: np.ndarray | None) -> dict:
        return executor.call(
            _gpu_eval_fg_batch,
            base_components,
            inputs.timed_song,
            inputs.meta_primary_color,
            song.runtime.fg.fg_response_scoring_bundle,
            floors,
        )

    payload = build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload
    exact = solve_base_exact(
        inputs,
        payload,
        (inputs.fg_gear_name_rank, inputs.fg_mini_sig_id),
        evaluate_batch,
        limit=LOADOUTS_PER_SONG_LIMIT,
        on_submitted=None if fg_loaded else load_fg,
        callbacks=ExactCallbacks(seed_and_polish=seed_and_polish, voronoi_scan=scan_voronoi),
    )
    load_fg()

    def search_fg(limit: int):
        return fg_turn(
            song, exact, payload=payload, limit=limit,
            pincer_scan=scan_pincer, extract_fg=extract_fg_pincer, evaluate_batch=evaluate_batch, evaluate_fg=evaluate_fg,
        )

    return search_fg(LOADOUTS_PER_SONG_LIMIT), search_fg


def finish_song(song: Any, search_result: Any) -> SongSolve:
    """Materialize the FG board, expanding the exact search if it omitted possible refill rows."""
    from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
    from gear_optimizer.frontier.fg_cache import release_fg_response_song_memory
    from gear_optimizer.pipeline.fg import finish_fg
    from gear_optimizer.trace.materialize import FgTraceMaterializationCache

    trace_cache = FgTraceMaterializationCache()
    candidates, search_fg = search_result
    limit = LOADOUTS_PER_SONG_LIMIT
    fg = song.runtime.fg
    try:
        while True:
            solved = finish_fg(song, candidates, trace_cache)
            if not candidates.unsearched_score or (
                len(solved.fg) == LOADOUTS_PER_SONG_LIMIT and solved.fg[-1][1].score >= candidates.unsearched_score
            ):
                return solved
            limit *= 2
            candidates = candidates.refill() if candidates.refill else search_fg(limit)
    finally:
        release_fg_response_song_memory(fg.fg_response_scoring_bundle.cache_key)
        fg.fg_response_scoring_bundle = None


def solve_song(task: SongTask, executor: Any) -> SongSolve:
    """The SongSolve of one queue task."""
    from gear_optimizer.pipeline.prepare import prepare_native_song

    song = prepare_native_song(task)
    return finish_song(song, run_exact_search(song, executor))
