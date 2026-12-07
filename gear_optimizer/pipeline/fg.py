"""A song's Force Greats stage, around its GA.

During the GA: the song's FG scoring bundle (prepare_fg_static, overlapped once GA work is submitted). In the GA turn: the FG
score rows of the loadouts the GA selected, keyed by their pre-gem totals (equal totals score alike; score_payload_fg).
After it (finish_fg, host only): the stored surface, i.e. the best LOADOUTS_PER_SONG_LIMIT selected loadouts by the GA's
Base score, one per effective loadout, with their validated FG results, as the song's SongSolve.
"""

from __future__ import annotations

import logging
from heapq import heapify, heappop, heappush
from typing import Any

import numpy as np

from gear_optimizer.core.team_buff import OPTIMIZER_BASELINE_TEAM_BUFF
from gear_optimizer.data.loadout_equivalence import effective_mini_signature_for_name
from gear_optimizer.data.loadout_hashing import loadout_hash_from_sig_strings
from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
from gear_optimizer.pipeline.results import SolvedLoadout, SongSolve, solved_fg
from gear_optimizer.pipeline.song import NativeSong
from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload
from gear_optimizer.solver.base_stats import build_stats_dict, loadout_totals
from gear_optimizer.solver.exact_bnb import DualState, VoronoiScanner, solve_fg_exact
from gear_optimizer.solver.ga_selection import GaSelection
from gear_optimizer.solver.gem_search import GemMemo
from gear_optimizer.trace.materialize import (
    FgTraceMaterializationCache,
    materialize_force_payload_from_response_frontier,
)
from gear_optimizer.solver.scoring.fever_solver import solve_best_fever_combination_batch
from gear_optimizer.trace.reconstruct import UnplayableTrace
from gear_optimizer.frontier.fg_cache import load_response_frontier_scoring_bundle, release_fg_response_song_memory
from gear_optimizer.solver.fg_scoring import bundle_without_surface, fg_solve_result, score_fg_base_components
from gear_optimizer.stats import GEM_KINDS, apply_gems, gems

logger = logging.getLogger(__name__)
# A loadout's FG plans tried before it goes without a result: a surface with no frames is rare, and its neighbours may be too.
FG_PLAN_TRIES = 8


def prepare_fg_static(song: NativeSong) -> None:
    """The song's FG scoring bundle, loaded while nothing waits on it."""
    prefetch = song.runtime.fg.fg_prefetch_future
    if prefetch is not None:
        song.runtime.fg.fg_prefetch_future = None
        prefetch.result()
    gpu_inputs = song.gpu_inputs
    song.runtime.fg.fg_response_scoring_bundle = load_response_frontier_scoring_bundle(
        gpu_inputs.timed_song, gpu_inputs.curves, bundle_key=song.runtime.fg.fg_bundle_key
    )


def fg_turn(
    song: NativeSong,
    selection: GaSelection,
    *,
    dual: DualState | None = None,
    payload: Any | None = None,
    voronoi_scan: VoronoiScanner,
) -> tuple[GaSelection, dict]:
    """Exact Force Greats search reusing Base's dual state: scores Base's selected loadouts on FG, certifies exact
    >0-Great FG contenders via Voronoi Multi-Vertex BnB, and merges the best LOADOUTS_PER_SONG_LIMIT outside loadouts
    whose FG score strictly beats their own Base score."""
    inputs = song.gpu_inputs
    timed, curves, selected_color = inputs.timed_song, inputs.curves, inputs.meta_primary_color
    fg_scoring_bundle = song.runtime.fg.fg_response_scoring_bundle
    memo = GemMemo()

    fg_rows = (
        score_fg_base_components(
            base_components=selection.base_stats, song=timed, curves=curves,
            selected_color=selected_color, scoring_bundle=fg_scoring_bundle, memo=memo,
        )
        if selection.scores.shape[0]
        else {}
    )
    if not fg_rows:
        return selection, fg_rows
    tl_payload = payload if payload is not None else build_or_load_timeline_frontier_payload(timed, curves).payload
    fg_exact = solve_fg_exact(
        inputs,
        selection,
        fg_rows,
        (fg_scoring_bundle, tl_payload),
        selected_color=selected_color,
        memo=memo,
        limit=LOADOUTS_PER_SONG_LIMIT,
        context=(dual, voronoi_scan),
    )
    outside = sorted(fg_exact.outside_genomes, key=lambda pair: -fg_exact.fg_rows[pair[0]].inner_row[0])
    if not outside:
        return selection, fg_exact.fg_rows
    stats, fixed = inputs.item_stats.astype(np.int64), inputs.base_fixed_stats_arr.astype(np.int64)
    added = []
    for off in range(0, len(outside), 64):
        chunk = outside[off : off + 64]
        bases = solve_best_fever_combination_batch(
            [build_stats_dict(fixed + stats[list(genome)].sum(axis=0)) for _key, genome in chunk], timed, curves,
            selected_color=selected_color,
        )
        for (key, genome), base in zip(chunk, bases, strict=True):
            if fg_exact.fg_rows[key].inner_row[0] > base.score:
                gem = dict(zip(GEM_KINDS, base.gems, strict=True))
                added.append((base.score, genome, (base.score, gem["Fever Time"], gem["Fever Fill Rate"], gem["Perfect Points"],
                                                   gem["Combo Multiplier"], gem["Fever Multiplier"], gem["Element"]), key))
                if len(added) >= LOADOUTS_PER_SONG_LIMIT:
                    break
        if len(added) >= LOADOUTS_PER_SONG_LIMIT:
            break
    if not added:
        return selection, fg_exact.fg_rows
    scores, new_genomes, results, keys = (np.asarray(column, dtype=np.int32) for column in zip(*added))
    top = int(np.argmax(scores))
    merged = GaSelection(
        selection.best_score, selection.best_genome, selection.best_results,
        np.concatenate([selection.scores, scores]), np.concatenate([selection.genomes, new_genomes]),
        np.concatenate([selection.results, results]), np.concatenate([selection.base_stats, keys]),
    )
    if scores[top] > selection.best_score:
        merged = merged._replace(best_score=int(scores[top]), best_genome=new_genomes[top], best_results=results[top])
    return merged, fg_exact.fg_rows


def _selected_surface(song: NativeSong, selection: GaSelection, fg_rows: dict) -> list[tuple]:
    """The selection's loadouts (its best, then its rows), one per effective loadout (the higher GA Base score, then the
    earlier row), as (genome ids with the minis sorted, GA Base score, Base results, item names, pre-gem stats): the Meta
    board's candidates (the best LOADOUTS_PER_SONG_LIMIT by Base score), then the FG board's not among them (the best by
    FG score of those whose FG score beats their Base score), each ordered by score, then loadout hash, descending."""
    gpu_inputs = song.gpu_inputs
    song_inputs = gpu_inputs.timed_song.fg_inputs
    primary, secondary = gpu_inputs.meta_primary_color, gpu_inputs.meta_secondary_color
    pool = [(selection.best_genome, selection.best_score, selection.best_results)]
    pool += zip(selection.genomes, selection.scores.tolist(), selection.results)
    best: dict[str, tuple] = {}
    mini_sig_str: dict[str, str] = {}
    decode_names = gpu_inputs.registry.decode_names
    item_stats = gpu_inputs.item_stats
    fixed_stats = gpu_inputs.base_fixed_stats_arr
    for ids, score, results in pool:
        genome = (
            int(ids[0]), int(ids[1]), int(ids[2]), int(ids[3]), int(ids[4]), int(ids[5]),
            *sorted((int(ids[6]), int(ids[7]), int(ids[8]))),
        )
        names = decode_names(genome)
        sig_strs = []
        for n in names[6:]:
            s = mini_sig_str.get(n)
            if s is None:
                sig = effective_mini_signature_for_name(n, gpu_inputs.minis_by_name, primary, secondary, primary)
                s = mini_sig_str[n] = "|".join(str(x) for x in sig)
            sig_strs.append(s)
        key = loadout_hash_from_sig_strings(names[:6], sig_strs)
        if key not in best or score > best[key][1]:
            pre_gem = build_stats_dict(fixed_stats + item_stats[list(genome)].sum(axis=0))
            best[key] = (genome, score, results, names, pre_gem)

    def fg_score(loadout: tuple) -> int:
        row = fg_rows.get(loadout_totals(loadout[4], song_inputs.primary_color, song_inputs.secondary_color))
        return -1 if row is None else row.inner_row[0]

    meta = sorted(best.items(), key=lambda item: (item[1][1], item[0]), reverse=True)[:LOADOUTS_PER_SONG_LIMIT]
    taken = {key for key, _loadout in meta}
    fg_board = sorted(((key, loadout) for key, loadout in best.items()
                       if key not in taken and fg_score(loadout) > loadout[1]),
                      key=lambda item: (fg_score(item[1]), item[0]), reverse=True)[:LOADOUTS_PER_SONG_LIMIT]
    return [loadout for _key, loadout in meta + fg_board]


def best_fg_results(jobs, materialize, next_best, song_name: str) -> list[tuple[int, Any]]:
    """The FG results of jobs ((loadout index, FG solve result)), materialized best solve score first, at most
    LOADOUTS_PER_SONG_LIMIT, best exact FG score first. A loadout whose FG plan no legal hit timing plays (materialize
    raises UnplayableTrace) goes back in line with its next best surface (next_best), FG_PLAN_TRIES plans at the most; then
    it keeps no FG result (owner 09-30)."""
    results = []
    line = [(-result.best_score, order, index, result, 1) for order, (index, result) in enumerate(jobs)]
    heapify(line)
    while line and len(results) < LOADOUTS_PER_SONG_LIMIT:
        _score, order, index, result, tries = heappop(line)
        try:
            results.append((index, materialize(index, result)))
        except UnplayableTrace as exc:
            logger.warning("%s: FG plan %d of loadout %d is unplayable: %s", song_name, tries, index, exc)
            if tries < FG_PLAN_TRIES:
                lower = next_best(index, result)
                heappush(line, (-lower.best_score, order, index, lower, tries + 1))
    return sorted(results, key=lambda item: item[1].score, reverse=True)


def finish_fg(song: NativeSong, ga_result: tuple[GaSelection, dict]) -> SongSolve:
    """The song's SongSolve from its GA result (fg_turn's): the selected surface, each loadout's FG solve (loadouts with
    equal pre-gem stats share one) and the FG results best_fg_results keeps."""
    gpu_inputs, fg = song.gpu_inputs, song.runtime.fg
    timed, curves, selected = gpu_inputs.timed_song, gpu_inputs.curves, gpu_inputs.meta_primary_color
    selection, fg_rows = ga_result
    try:
        loadouts, base_stats, perfect_times = [], [], []
        items = gpu_inputs.registry.id_to_item
        for genome, score, (_s, ft, ff, pp, cm, fm, ov), names, pre_gem in _selected_surface(song, selection, fg_rows):
            allocation = gems(pp=pp, cm=cm, fm=fm, ft=ft, ff=ff, element=ov)
            loadouts.append(SolvedLoadout(tuple(names[:6]), tuple(names[6:]), tuple(allocation[k] for k in GEM_KINDS),
                                          apply_gems(pre_gem, allocation, selected), int(score)))
            base_stats.append(pre_gem)
            perfect_times.append(sum(items[item_id].perfect_time for item_id in genome[:6]))
        song_inputs = timed.fg_inputs
        solves: dict[tuple, Any] = {}
        jobs = []
        for index, stats in enumerate(base_stats):
            key = tuple(sorted(stats.items()))
            if key not in solves:
                totals = loadout_totals(stats, song_inputs.primary_color, song_inputs.secondary_color)
                solves[key] = fg_solve_result(score_row=fg_rows[totals], base_stats=stats, selected_color=selected,
                                              scoring_bundle=fg.fg_response_scoring_bundle)
            jobs.append((index, solves[key]))
        trace_cache = FgTraceMaterializationCache()

        def materialize(index: int, result: Any) -> Any:
            payload_fg = materialize_force_payload_from_response_frontier(
                base_stats=base_stats[index], paired_base_score=loadouts[index].score, selected_element=selected,
                result=result, song=timed, curves=curves, trace_cache=trace_cache,
                perfect_time=perfect_times[index],
            )
            return solved_fg(payload_fg, default_element=selected)

        without: dict[int, Any] = {}

        def next_best(index: int, result: Any) -> Any:
            stats = base_stats[index]
            bundle = without[index] = bundle_without_surface(without.get(index, fg.fg_response_scoring_bundle), result.surface)
            totals = loadout_totals(stats, song_inputs.primary_color, song_inputs.secondary_color)
            rows = score_fg_base_components(base_components=np.asarray([totals], dtype=np.int32), song=timed, curves=curves,
                                            selected_color=selected, scoring_bundle=bundle)
            return fg_solve_result(score_row=rows[totals], base_stats=stats, selected_color=selected, scoring_bundle=bundle)

        results = best_fg_results(jobs, materialize, next_best, timed.chart.name)
    finally:
        # The surfaces (~0.5-1.5 GB) are not read again; a later access rebuilds them from the on-disk bundle.
        release_fg_response_song_memory(fg.fg_response_scoring_bundle.cache_key)
        fg.fg_response_scoring_bundle = None
    return SongSolve(song=str(song.config.db_key), tier=OPTIMIZER_BASELINE_TEAM_BUFF, timed=timed, curves=curves,
                     loadouts=tuple(loadouts), fg=tuple(results))
