"""A song end to end: prepare_native_song -> run_exact_search (GPU-accelerated capless Exact Voronoi Branch-and-Cut for Base and
GPU Point-Wise Pincer Branch-and-Cut for Force Greats, overlapped with loading the FG scoring bundle) -> finish_song
(decode -> FG plan -> FG materialization -> SongSolve, host only)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.domain.jobs import SongTask
from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
from gear_optimizer.pipeline.results import SongSolve


def run_exact_search(
    song: Any,
    executor: Any,
    limit: int = LOADOUTS_PER_SONG_LIMIT,
    *,
    prior_fg_state: Any = None,
) -> tuple:
    """Solve a prepared song's Base and FG boards via capless GPU Exact Voronoi + Pincer Branch-and-Cut,
    overlapping FG bundle loading with the fused GPU seed+polish pass."""
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload
    from gear_optimizer.pipeline.fg import fg_turn, prepare_fg_static
    from gear_optimizer.solver.exact_base import solve_base_exact
    from gear_optimizer.solver.exact_bnb import SearchBackend

    inputs = song.gpu_inputs
    fg = song.runtime.fg
    payload = build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload

    def load_fg() -> None:
        if fg.fg_response_scoring_bundle is None:
            prepare_fg_static(song)

    if hasattr(executor, "make_search_backend"):
        # Decoupled remote GPU slot proxy: runs on a pure CPU worker without importing Taichi.
        backend: SearchBackend = executor.make_search_backend(song, payload)
    else:
        from gear_optimizer.gpu import exact_search, fg_extract, fg_scoring

        def gpu(fn, *args, **kwargs):
            return executor.call(fn, *args, abort_requested=executor.abort_requested, **kwargs)

        def evaluate_batch(genomes: np.ndarray, min_floor: int, on_submitted: Callable[[], None] | None):
            return gpu(exact_search.eval_genomes, inputs, genomes, min_floor=min_floor, on_submitted=on_submitted)

        def seed_and_polish(centers: np.ndarray, on_submitted: Callable[[], None] | None):
            return gpu(exact_search.eval_seed_and_polish, inputs, centers, on_submitted=on_submitted)

        def scan_voronoi(surfaces, relief, vertices, box, params):
            return gpu(exact_search.voronoi_scan, surfaces, relief, vertices, box, params)

        def scan_pincer(request):
            return gpu(exact_search.voronoi_pincer_scan, request)

        def extract_fg_pincer(request):
            return gpu(fg_extract.extract_fg_pincer_gpu, request)

        def evaluate_bulk(genomes, floor):
            return gpu(exact_search.eval_base_then_fg, inputs, genomes, fg.fg_response_scoring_bundle, floor)

        def evaluate_fg(base_components: np.ndarray, floors: np.ndarray | None) -> dict:
            return gpu(
                fg_scoring.eval_fg_batch, base_components, inputs.timed_song, inputs.meta_primary_color,
                fg.fg_response_scoring_bundle, floors=floors,
            )

        backend = SearchBackend(
            seed_and_polish=seed_and_polish,
            evaluate_batch=evaluate_batch,
            voronoi_scan=scan_voronoi,
            pincer_scan=scan_pincer,
            extract_fg=extract_fg_pincer,
            evaluate_fg=evaluate_fg,
            evaluate_bulk=evaluate_bulk,
        )

    exact = solve_base_exact(
        inputs,
        payload,
        (inputs.fg_gear_name_rank, inputs.fg_mini_sig_id),
        backend.evaluate_batch,
        limit=LOADOUTS_PER_SONG_LIMIT,
        on_submitted=load_fg if fg.fg_response_scoring_bundle is None else None,
        callbacks=backend.base_callbacks,
    )
    load_fg()

    last_fg_state = prior_fg_state

    def search_fg(limit: int):
        nonlocal last_fg_state
        if last_fg_state is None:
            result = fg_turn(song, exact, payload=payload, backend=backend, limit=limit)
        else:
            result = fg_turn(song, exact, payload=payload, backend=backend, limit=limit, prior_state=last_fg_state)
        state = getattr(result, "search_state", None)
        if state is not None:
            last_fg_state = state
        return result

    return search_fg(limit), search_fg


def finish_song(song: Any, search_result: Any) -> SongSolve:
    """Materialize the FG board, expanding the exact search if it omitted possible refill rows."""
    from gear_optimizer.frontier.fg_cache import release_fg_response_song_memory
    from gear_optimizer.pipeline.fg import FgReplayCache, finish_fg
    from gear_optimizer.trace.materialize import FgTraceMaterializationCache

    trace_cache = FgTraceMaterializationCache()
    replay_cache = FgReplayCache()
    candidates, search_fg = search_result
    limit = LOADOUTS_PER_SONG_LIMIT
    fg = song.runtime.fg
    try:
        while True:
            solved = finish_fg(song, candidates, trace_cache, replay_cache)
            if not candidates.unsearched_score or (
                len(solved.fg) == LOADOUTS_PER_SONG_LIMIT and solved.fg[-1][1].score >= candidates.unsearched_score
            ):
                return solved
            limit *= 2
            candidates = candidates.refill() if candidates.refill else search_fg(limit)
    finally:
        if fg.fg_response_scoring_bundle is not None:
            release_fg_response_song_memory(fg.fg_response_scoring_bundle.cache_key)
            fg.fg_response_scoring_bundle = None


def solve_queued_song(task: SongTask, gpu_client) -> SongSolve:
    """Release the slot before replay. A certified refill uses only the worker's ranked rows."""
    from gear_optimizer.pipeline.prepare import prepare_native_song

    song = prepare_native_song(task, cache_shortlist=False)

    last_fg_state = None

    def search(limit: int):
        nonlocal last_fg_state
        with gpu_client.lease_slot() as proxy:
            if last_fg_state is None:
                page, _ = run_exact_search(song, proxy, limit)
            else:
                page, _ = run_exact_search(song, proxy, limit, prior_fg_state=last_fg_state)
            state = getattr(page, "search_state", None)
            if state is not None:
                last_fg_state = state
            return page

    return finish_song(song, (search(LOADOUTS_PER_SONG_LIMIT), search))


def solve_song(task: SongTask, executor: Any, *, search_lock=None) -> SongSolve:
    """The SongSolve of one queue task."""
    from gear_optimizer.pipeline.prepare import prepare_native_song

    song = prepare_native_song(task)
    if search_lock is None:
        return finish_song(song, run_exact_search(song, executor))

    # Uploaded charts build their cold frontiers outside the device lease.
    from gear_optimizer.pipeline.fg import prepare_fg_static

    prepare_fg_static(song)
    with search_lock:
        first, refill = run_exact_search(song, executor)

    def locked_refill(limit):
        with search_lock:
            return refill(limit)

    return finish_song(song, (first, locked_refill))
