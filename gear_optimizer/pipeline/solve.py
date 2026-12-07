"""A song end to end: prepare_native_song -> run_ga (GPU-accelerated Exact Voronoi Multi-Vertex Dual-Ceiling BnB for
both Base and Force Greats, overlapped with loading the FG scoring bundle) -> finish_song (decode -> FG plan -> FG
materialization -> SongSolve, host only)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.domain.jobs import SongTask
from gear_optimizer.pipeline.results import SongSolve


def _gpu_eval_batch(
    inputs: Any, genomes: np.ndarray, min_floor: int, *, on_submitted: Callable[[], None] | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """On the GPU owner thread: exact batch evaluation of genomes via gpu.ga.eval_genomes."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.ga import eval_genomes

    return eval_genomes(inputs, genomes, get_gpu_executor().abort_requested, min_floor=min_floor, on_submitted=on_submitted)


def _gpu_seed_polish(
    inputs: Any, centers: np.ndarray, *, on_submitted: Callable[[], None] | None = None
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """On the GPU owner thread: fused 2-wave primal seeding + top-5 1-swap polish."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.ga import eval_seed_and_polish

    return eval_seed_and_polish(inputs, centers, get_gpu_executor().abort_requested, on_submitted=on_submitted)


def _gpu_voronoi_scan(
    surfaces: tuple[np.ndarray, np.ndarray | None, np.ndarray],
    relief: np.ndarray,
    vertices: tuple[np.ndarray, np.ndarray],
    box: tuple[int, int, int, int],
    params: tuple[float, float, bool],
):
    """On the GPU owner thread: unified contention-free Voronoi + 8x8 sub-box scan (Base & FG)."""
    from gear_optimizer.gpu.executor import get_gpu_executor
    from gear_optimizer.gpu.ga import voronoi_scan

    return voronoi_scan(surfaces, relief, vertices, box, params, get_gpu_executor().abort_requested)


def run_ga(song: Any, executor: Any) -> tuple:
    """Solve a prepared song's Base and FG boards via unified GPU Exact Voronoi Dual-Ceiling Branch-and-Bound,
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
    if song.runtime.fg.fg_response_scoring_bundle is None:
        prepare_fg_static(song)
    return fg_turn(
        song, exact.selection, dual=exact.dual, payload=payload, voronoi_scan=scan_voronoi,
        evaluate_batch=evaluate_batch, base_cert=(exact.certified_top1, exact.certified_top_k),
    )


def finish_song(song: Any, ga_result: Any) -> SongSolve:
    """The SongSolve of a song from its search result (no GPU work)."""
    from gear_optimizer.pipeline.fg import finish_fg

    return finish_fg(song, ga_result)


def solve_song(task: SongTask, executor: Any) -> SongSolve:
    """The SongSolve of one queue task."""
    from gear_optimizer.pipeline.prepare import prepare_native_song

    song = prepare_native_song(task)
    return finish_song(song, run_ga(song, executor))
