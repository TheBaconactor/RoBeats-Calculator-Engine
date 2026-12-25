"""A song's Force Greats stage, paired with the exact Base solver.

The song's FG scoring bundle loads during Base seeding (prepare_fg_static). In fg_turn: score Base's selected loadouts
on FG, then run the exact GPU Pincer Branch-and-Cut search for provably optimal `FG > Base` contenders. In finish_fg
(host only): build the stored surface (top LOADOUTS_PER_SONG_LIMIT Base loadouts + eligible FG winners) as SongSolve.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from heapq import heapify, heappop, heappush
from typing import Any, NamedTuple
from gear_optimizer.gamedata import Gear

import numpy as np

from gear_optimizer.core.team_buff import OPTIMIZER_BASELINE_TEAM_BUFF
from gear_optimizer.data.loadout_equivalence import effective_mini_signature_for_name
from gear_optimizer.data.loadout_hashing import loadout_hash_from_sig_strings
from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
from gear_optimizer.pipeline.results import SolvedLoadout, SongSolve, solved_fg
from gear_optimizer.pipeline.song import NativeSong
from gear_optimizer.solver.base_stats import build_stats_dict, loadout_totals
from gear_optimizer.solver.exact_bnb import (
    ExactBaseSolve,
    ExactFgSolve,
    SearchBackend,
)
from gear_optimizer.solver.exact_fg import solve_fg_exact
from gear_optimizer.solver.exact_fg_scoring import FgSearchState
from gear_optimizer.solver.gem_search import GemMemo
from gear_optimizer.solver.loadout_selection import LoadoutSelection
from gear_optimizer.trace.materialize import (
    FgTraceMaterializationCache,
    materialize_force_payload_from_response_frontier,
)
from gear_optimizer.trace.reconstruct import UnplayableTrace
from gear_optimizer.frontier.fg_cache import load_response_frontier_scoring_bundle
from gear_optimizer.frontier.fg_cache_keys import response_axes
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.solver.fg_scoring import ReplayAxes, bundle_without_surface, fg_solve_result, score_fg_base_components
from gear_optimizer.stats import GEM_KINDS, apply_gems, gems

logger = logging.getLogger(__name__)
# A loadout's FG plans tried before it goes without a result: a surface with no frames is rare, and its neighbours may be too.
FG_PLAN_TRIES = 8


def prepare_fg_static(song: NativeSong) -> FgResponseFrontierScoringBundle:
    """Load once per song, during search or at the first replay that needs another surface."""
    fg = song.runtime.fg
    if fg.fg_response_scoring_bundle is None:
        if fg.fg_prefetch_future is not None:
            fg.fg_prefetch_future.result()
            fg.fg_prefetch_future = None
        inputs = song.gpu_inputs
        fg.fg_response_scoring_bundle = load_response_frontier_scoring_bundle(
            inputs.timed_song, inputs.curves, bundle_key=fg.fg_bundle_key
        )
    return fg.fg_response_scoring_bundle


@dataclass(slots=True)
class FgReplayCache:
    """Song-scoped cache of surface-filtered bundles, CPU gem memos, and retry rows shared across replay & refills."""

    bundles: dict[frozenset[Any], Any] = field(default_factory=dict)
    memos: dict[frozenset[Any], GemMemo] = field(default_factory=dict)
    rows: dict[tuple[tuple[int, ...], frozenset[Any]], Any] = field(default_factory=dict)


class FgCandidates(NamedTuple):
    selection: LoadoutSelection
    rows: dict
    unsearched_score: int
    refill: Callable[[], FgCandidates] | None = None
    search_state: FgSearchState | None = None


def fg_turn(
    song: NativeSong,
    base: ExactBaseSolve,
    *,
    payload: Any,
    backend: SearchBackend,
    limit: int,
    prior_state: FgSearchState | None = None,
) -> FgCandidates:
    """Search FG against the selection and priced space from the same Base solve."""
    selection = base.selection
    if selection.scores.shape[0] == 0:
        return FgCandidates(selection, {}, 0)
    bundle = song.runtime.fg.fg_response_scoring_bundle
    assert bundle is not None, "FG search requires the prepared bundle"
    fg_exact = solve_fg_exact(
        song.gpu_inputs, selection, (bundle, payload),
        limit=limit,
        context=backend.fg_context(base.dual),
        prior_state=prior_state,
    )
    return _merge_fg(selection, fg_exact)


def _merge_fg(selection: LoadoutSelection, fg_exact: ExactFgSolve) -> FgCandidates:
    new_genomes, results, keys = fg_exact.outside_loadouts
    if new_genomes.shape[0] == 0:
        return FgCandidates(selection, fg_exact.fg_rows, fg_exact.unsearched_score, search_state=fg_exact.search_state)
    scores = np.ascontiguousarray(results[:, 0], dtype=np.int32)
    top = int(np.argmax(scores))
    merged = LoadoutSelection(
        selection.best_score, selection.best_genome, selection.best_results,
        np.concatenate([selection.scores, scores]), np.concatenate([selection.genomes, new_genomes]),
        np.concatenate([selection.results, results]), np.concatenate([selection.base_stats, keys]),
    )
    if scores[top] > selection.best_score:
        merged = merged._replace(best_score=int(scores[top]), best_genome=new_genomes[top], best_results=results[top])
    refill = fg_exact.refill
    return FgCandidates(
        merged, fg_exact.fg_rows, fg_exact.unsearched_score,
        (lambda: _merge_fg(selection, refill())) if refill else None,
        fg_exact.search_state,
    )


def _selected_surface(song: NativeSong, selection: LoadoutSelection, fg_rows: dict) -> list[tuple]:
    """The selection's loadouts (its best, then its rows), one per effective loadout (the higher Base score, then the
    earlier row), as (genome ids with the minis sorted, Base score, Base results, item names, pre-gem stats): the Meta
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
                      key=lambda item: (fg_score(item[1]), item[0]), reverse=True)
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
                if lower is not None:
                    heappush(line, (-lower.best_score, order, index, lower, tries + 1))
    return sorted(results, key=lambda item: item[1].score, reverse=True)


def finish_fg(
    song: NativeSong,
    candidates: FgCandidates,
    trace_cache: FgTraceMaterializationCache,
    replay_cache: FgReplayCache | None = None,
) -> SongSolve:
    """The song's SongSolve from its search result: the selected surface, each loadout's FG solve (loadouts with equal
    pre-gem stats share one) and the FG results best_fg_results keeps."""
    gpu_inputs, fg = song.gpu_inputs, song.runtime.fg
    timed, curves, selected = gpu_inputs.timed_song, gpu_inputs.curves, gpu_inputs.meta_primary_color
    # A remote winner already carries its surface. Decode the full bundle only for an unplayable plan.
    axes = fg.fg_response_scoring_bundle
    if axes is None:
        axes = ReplayAxes(*response_axes(timed, curves)[1:])
    selection, fg_rows = candidates.selection, candidates.rows
    loadouts, base_stats, perfect_times = [], [], []
    items = gpu_inputs.registry.id_to_item
    for genome, score, (_s, ft, ff, pp, cm, fm, ov), names, pre_gem in _selected_surface(song, selection, fg_rows):
        allocation = gems(pp=pp, cm=cm, fm=fm, ft=ft, ff=ff, element=ov)
        loadouts.append(SolvedLoadout(tuple(names[:6]), tuple(names[6:]), tuple(allocation[k] for k in GEM_KINDS),
                                      apply_gems(pre_gem, allocation, selected), int(score)))
        base_stats.append(pre_gem)
        perfect_time = 0
        for item_id in genome[:6]:
            if item_id > 0:
                gear = items[item_id]
                assert isinstance(gear, Gear)
                perfect_time += gear.perfect_time
        perfect_times.append(perfect_time)
    song_inputs = timed.fg_inputs
    solves: dict[tuple, Any] = {}
    jobs = []
    for index, stats in enumerate(base_stats):
        score_row = fg_rows.get(loadout_totals(stats, song_inputs.primary_color, song_inputs.secondary_color))
        if score_row is None:
            continue
        key = tuple(sorted(stats.items()))
        if key not in solves:
            solves[key] = fg_solve_result(
                score_row=score_row, base_stats=stats, selected_color=selected, scoring_bundle=axes,
            )
        if solves[key].best_score > loadouts[index].score:
            jobs.append((index, solves[key]))

    def materialize(index: int, result: Any) -> Any:
        payload_fg = materialize_force_payload_from_response_frontier(
            base_stats=base_stats[index], paired_base_score=loadouts[index].score, selected_element=selected,
            result=result, song=timed, curves=curves, trace_cache=trace_cache,
            perfect_time=perfect_times[index],
        )
        return solved_fg(payload_fg, default_element=selected)

    rcache = replay_cache if replay_cache is not None else FgReplayCache()
    excluded_by_index: dict[int, frozenset[Any]] = {}

    def next_best(index: int, result: Any) -> Any:
        stats = base_stats[index]
        prev_excl = excluded_by_index.get(index, frozenset())
        excl = excluded_by_index[index] = prev_excl | {result.surface}
        bundle = rcache.bundles.get(excl)
        if bundle is None:
            parent = rcache.bundles.get(prev_excl) if prev_excl else None
            if parent is None:
                parent = prepare_fg_static(song)
            bundle = rcache.bundles[excl] = bundle_without_surface(parent, result.surface)
        totals = loadout_totals(stats, song_inputs.primary_color, song_inputs.secondary_color)
        row_key = (totals, excl)
        if row_key in rcache.rows:
            score_row = rcache.rows[row_key]
        else:
            memo = rcache.memos.get(excl)
            if memo is None:
                memo = rcache.memos[excl] = GemMemo()
            rows = score_fg_base_components(
                base_components=np.asarray([totals], dtype=np.int32), song=timed, curves=curves,
                selected_color=selected, scoring_bundle=bundle, memo=memo,
            )
            score_row = rcache.rows[row_key] = rows.get(totals)
        if score_row is None or int(score_row.inner_row[0]) <= loadouts[index].score:
            return None
        return fg_solve_result(score_row=score_row, base_stats=stats, selected_color=selected, scoring_bundle=bundle)

    results = best_fg_results(jobs, materialize, next_best, timed.chart.name)
    kept = sorted(set(range(min(len(loadouts), LOADOUTS_PER_SONG_LIMIT))) | {index for index, _ in results})
    rank = {index: row for row, index in enumerate(kept)}
    return SongSolve(
        song=song.config.db_key, tier=OPTIMIZER_BASELINE_TEAM_BUFF, timed=timed, curves=curves,
        loadouts=tuple(loadouts[i] for i in kept), fg=tuple((rank[i], result) for i, result in results),
    )
