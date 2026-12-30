"""TeamBuff tier replays: a song's stored leaderboard re-solved at other TeamBuff tiers and team colors.

The stored entries supply only the loadout set (gear + minis). Each (tier, team color) re-solves the gems on both
surfaces, because a tier or a team color shifts the stat vector and with it the optimal gem split:
- meta: the gem budget re-allocated from the tier-shifted song fixed stats + the loadout's items by the exact gem search
  (the per-tier optimum, never the stored T5 gems);
- FG: re-allocated through the canonical FG response frontier, scored exactly. The one carry: at precise timing, the
  baseline tier and no team-color shift, nothing differs from the solve that produced the entry, so its stored force
  payload is that optimum and is served verbatim.
The song's timing mode (song.mode) is the timing the replay answers: non-precise puts every hit at its chart time.

Cost per (song, team color): T tiers x L loadouts of gem search, one scoring bundle read, and one trace rebuild per
distinct surface: the traces are shared by the tiers, whose loadouts mostly reach the same surfaces (COMPLEXITY.md
section 11).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from heapq import nsmallest
from typing import Any, Mapping

from gear_optimizer.chart import Chart
from gear_optimizer.core.gem_defs import build_gem_counts
from gear_optimizer.core.team_buff import (
    DEFAULT_TEAM_BUFF_REPLAY_TIERS,
    OPTIMIZER_BASELINE_TEAM_BUFF,
    normalize_team_buff_sequence,
    team_buff_effect,
)
from gear_optimizer.data.game_export import Catalog, load_catalog
from gear_optimizer.data.loadout_equivalence import representative_mini_names
from gear_optimizer.domain.timing_envelope import TimedSong
from gear_optimizer.frontier.fg_cache import release_fg_response_song_memory
from gear_optimizer.frontier.fg_cache_keys import fg_response_frontier_bundle_cache_key
from gear_optimizer.gamedata import STATS, Gear, SongMini, StatCurves, empty_stats, song_minis
from gear_optimizer.settings import paths
from gear_optimizer.solver.scoring.fever_solver import solve_best_fever_combination_batch
from gear_optimizer.solver.song_config import baseline_fixed_stats
from gear_optimizer.stats import GEM_KINDS, total
from gear_optimizer.store.records import Loadout, Traces
from gear_optimizer.trace.fixed_timing import build_fixed_timing_fg_replays
from gear_optimizer.trace.materialize import FgTraceMaterializationCache
from gear_optimizer.trace.reconstruct import UnplayableTrace
from gear_optimizer.trace.timeline import score_stats_exact_with_timeline_trace

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ReplayEntry:
    """A stored entry the tiers re-solve, parsed once."""

    entry: Loadout
    witness: Traces | None
    loadout_hash: str
    gear: list[str]
    minis: list[str]
    item_totals: dict[str, Any]
    source_score: int
    source_fg_base_score: int
    source_fg_score: int
    has_fg: bool  # it carries a valid FG payload (a response surface) and FG is replayed
    perfect_time: int  # its gear's Perfect Time: the hit windows its plans are played at


@dataclass(frozen=True, slots=True)
class _TierResult:
    """One tier's re-solve of the entries, aligned with them: the base witness (Stats, GemCounts, FT, FF) and score, and
    the FG force payload (None: no FG result) and score (0: ranks nowhere on the FG board)."""

    bases: list[dict]
    base_scores: list[int]
    forces: list[dict | None]
    fg_scores: list[int]


def _team_colors(chart: Chart, base_override: Any, target_override: Any) -> tuple[str, str]:
    """(the stored rows' team color: the song's primary unless overridden, the team color the tiers answer for)."""
    base = str(chart.primary if base_override is None else base_override or "").strip()
    return base, base if target_override is None else str(target_override or "").strip()


def _tier_fixed_stats(song_stats: dict, tier: str, base_color: str, target_color: str) -> dict:
    """The song's baseline fixed stats moved from the baseline TeamBuff on the stored color to `tier` on the target's."""
    base = team_buff_effect(OPTIMIZER_BASELINE_TEAM_BUFF, base_color)
    target = team_buff_effect(tier, target_color)
    return song_stats | {stat: song_stats[stat] + target.get(stat, 0) - base.get(stat, 0) for stat in base | target}


def _entry_loadout_items(entry: Loadout, chart: Chart, catalog: Catalog) -> list[Gear | SongMini]:
    """Resolve the six slots and three representatives against the actual job catalog."""
    names = representative_mini_names([list(group) for group in entry.minis])
    gear = [catalog.gears[name] for name in entry.gear if name in catalog.gears]
    minis = [catalog.minis[name] for name in names if name in catalog.minis]
    if len(gear) != 6 or len(minis) != 3:
        raise ValueError(f"tier re-solve needs 6 gear + 3 minis for loadout {entry.loadout_hash!r}")
    return [*gear, *song_minis(minis, chart.name, chart.primary, chart.secondary)]


def _replay_entries(entries: list[Loadout], song: TimedSong, *, replay_fg: bool, catalog: Catalog,
                    traces: Mapping[str, Traces] | None) -> list[_ReplayEntry]:
    chart = song.chart
    rows = []
    for entry in entries:
        if song.mode == "non-precise" and chart.secondary:
            for result in (entry.meta if entry.on_meta else None, entry.fg if entry.on_fg else None):
                if result is not None and result.element != chart.primary:
                    raise ValueError(f"non-precise re-solve invariant violated for {entry.loadout_hash!r}: "
                                     f"stored element {result.element!r} differs from primary {chart.primary!r}")
        items = _entry_loadout_items(entry, chart, catalog)
        item_totals = total(empty_stats(), *(item.stats for item in items))
        witness = traces.get(entry.loadout_hash) if traces is not None else None
        rows.append(_ReplayEntry(entry, witness, entry.loadout_hash, list(entry.gear), [m.name for m in items[6:]],
                                 item_totals, entry.score, entry.score, entry.fg_score or 0,
                                 replay_fg and entry.on_fg, sum(item.perfect_time for item in items if isinstance(item, Gear))))
    return rows


def _carried_force(row: _ReplayEntry) -> dict:
    """Reuse the native T5 result only when its replay witness is present."""
    fg = row.entry.fg
    if fg is None or row.witness is None or row.witness.fg is None:
        raise ValueError(f"missing stored FG witness for {row.loadout_hash!r}")
    gems = dict(zip(GEM_KINDS, fg.gems, strict=True))
    stats = dict(zip(STATS, fg.stats, strict=True))
    return {"Score": row.source_fg_score, "BaseScore": row.source_score,
            "Selected Element": fg.element, "Stats": stats, "BaseStats": stats,
            "FT": gems.pop("Fever Time"), "FF": gems.pop("Fever Fill Rate"), "GemCounts": gems,
            "response_surface": list(fg.surface),
            "ForceGreats": {"final_score": row.source_fg_score, **row.witness.fg}}


def _resolve_tiers(
    rows: list[_ReplayEntry],
    tier_specs: list[tuple[str, dict, bool]],
    song: TimedSong,
    curves: StatCurves,
    trace_cache: FgTraceMaterializationCache,
) -> list[_TierResult]:
    """Re-solve the entries' gems across all requested tiers in one Base batch and one FG batch so tiers share bound
    tables, bundle coverage and deduplicated 7-vectors; tiers with `carry_fg` serve the stored FG payloads instead."""
    primary = song.chart.primary
    row_count = len(rows)
    tier_count = len(tier_specs)
    all_pre_gem = [total(fixed_stats, row.item_totals) for _tier, fixed_stats, _carry in tier_specs for row in rows]
    all_solves = solve_best_fever_combination_batch(all_pre_gem, song, curves, selected_color=primary)

    fg_rows = [i for i, row in enumerate(rows) if row.has_fg]
    fg_batch_pre_gem: list[Mapping[str, Any]] = []
    fg_batch_pt: list[int] = []
    fg_batch_targets: list[tuple[int, int]] = []
    tier_forces: list[list[dict | None]] = [[None] * row_count for _ in range(tier_count)]
    tier_fg_scores: list[list[int]] = [[0] * row_count for _ in range(tier_count)]
    for t_idx, (_tier, _fixed, carry_fg) in enumerate(tier_specs):
        if carry_fg:
            for i in fg_rows:
                tier_forces[t_idx][i] = _carried_force(rows[i])
                tier_fg_scores[t_idx][i] = rows[i].source_fg_score
        else:
            offset = t_idx * row_count
            for i in fg_rows:
                fg_batch_pre_gem.append(all_pre_gem[offset + i])
                fg_batch_pt.append(rows[i].perfect_time)
                fg_batch_targets.append((t_idx, i))
    if fg_batch_pre_gem:
        replays = build_fixed_timing_fg_replays(fg_batch_pre_gem, song, curves, primary, trace_cache, fg_batch_pt)
        for (t_idx, i), force in zip(fg_batch_targets, replays, strict=True):
            # A loadout without an FG result (its plan is unplayable at this timing) ranks nowhere on the FG board.
            tier_forces[t_idx][i] = force
            tier_fg_scores[t_idx][i] = (force or {}).get("Score", 0)

    results: list[_TierResult] = []
    for t_idx in range(tier_count):
        offset = t_idx * row_count
        bases, base_scores = [], []
        for solve in all_solves[offset : offset + row_count]:
            pp, cm, fm, ft, ff, element = solve.gems
            bases.append({"Stats": dict(solve.stats), "GemCounts": build_gem_counts(pp, cm, fm, element), "FT": ft, "FF": ff})
            base_scores.append(solve.score)
        results.append(_TierResult(bases, base_scores, tier_forces[t_idx], tier_fg_scores[t_idx]))
    return results


def _tier_details(
    base: dict,
    song: TimedSong,
    curves: StatCurves,
    perfect_time: int,
    base_trace_memo: dict[tuple, dict[str, Any]],
) -> dict:
    """Only the freshly solved allocation and its own witness belong to a tier."""
    details = {**base, "SelectedElement": song.chart.primary,
               "PrimaryColor": song.chart.primary, "SecondaryColor": song.chart.secondary}
    if song.mode != "non-precise":
        replay = score_stats_exact_with_timeline_trace(
            details["Stats"], song, curves, perfect_time, memo=base_trace_memo
        )
        frontier = replay["TimelineFrontier"]
        if frontier.get("frontier_trace"):
            details["TimelineFrontier"] = frontier
    return details


def _served_rows(
    rows: list[_ReplayEntry],
    result: _TierResult,
    n: int,
    replay_fg: bool,
    song: TimedSong,
    curves: StatCurves,
    base_trace_memo: dict[tuple, dict[str, Any]],
) -> list[dict]:
    """A tier's DB-ready rows: its top `n` by base score (ties by loadout hash) and, with `replay_fg`, the top `n` by FG
    score among rows with one, those not already in. An FG row's paired base is the same loadout's re-solved base."""
    indices = range(len(rows))
    meta_top = nsmallest(n, indices, key=lambda i: (-result.base_scores[i], rows[i].loadout_hash))
    fg_top = nsmallest(n, (i for i in indices if rows[i].has_fg and result.fg_scores[i] > 0),
                       key=lambda i: (-result.fg_scores[i], rows[i].loadout_hash))
    in_meta, in_fg = set(meta_top), set(fg_top)
    served = []
    for i in meta_top + [i for i in fg_top if i not in in_meta]:
        row = rows[i]
        try:
            details = _tier_details(result.bases[i], song, curves, row.perfect_time, base_trace_memo)
        except UnplayableTrace as exc:
            logger.warning("%s: no tier row for loadout %s, its Base play is unplayable: %s", song.chart.name,
                           row.loadout_hash, exc)
            continue
        out = {
            "loadout_hash": row.loadout_hash,
            "gear": row.gear,
            "minis": row.minis,
            "score": result.base_scores[i] if i in in_meta else 0,
            "details": details,
            "source_score": row.source_score,
        }
        if replay_fg:
            force = result.forces[i]
            out |= {
                "fg_score": result.fg_scores[i] if i in in_fg else 0,
                "fg_base_score": result.base_scores[i] if i in in_fg else 0,
                "force": None if force is None else dict(force),
                "source_fg_base_score": row.source_fg_base_score if i in in_fg else 0,
                "source_fg_score": row.source_fg_score if i in in_fg else 0,
            }
        served.append(out)
    return served


def build_team_buff_tier_db_batches(
    *,
    entries: list[Loadout],
    traces: Mapping[str, Traces] | None = None,
    catalog: Catalog | None = None,
    song: TimedSong,
    curves: StatCurves,
    limit: int = 51,
    tiers: tuple[str, ...] = DEFAULT_TEAM_BUFF_REPLAY_TIERS,
    base_team_color_override: object = None,
    target_team_color_override: object = None,
    replay_surface: str = "both",
) -> dict[str, list[dict]]:
    """DB-ready entry batches per tier: {"T5": [{loadout_hash, gear, minis, score, details, fg_score, fg_base_score,
    force, source_*}, ...], ...}, the fields per `replay_surface`:
    - "meta": the top-N by re-solved base score (no FG fields);
    - "both" (any other value): the top-N by re-solved base score, then the FG-only rows of the top-N by FG score. A row
      outside the FG top-N reports FG score 0, one outside the base top-N base score 0; `force` is the tier's witness
      either way, and a row's `details` the re-solved base, see _tier_details.
    non-precise (song.mode) answers at fixed chart timing: its rankings come from the chart-only response frontier, base
    rows carry no TimelineFrontier and FG rows the re-solved force with its chart-fixed trace; a derived view, never
    persisted to the canonical leaderboards.
    """
    n = max(0, int(limit))
    if not entries or n <= 0:
        return {}
    replay_fg = str(replay_surface or "both").strip().lower() != "meta"
    rows = _replay_entries(entries, song, replay_fg=replay_fg, traces=traces,
                           catalog=catalog or load_catalog(paths().game_export))
    base_color, target_color = _team_colors(song.chart, base_team_color_override, target_team_color_override)
    song_stats = baseline_fixed_stats(song.chart)
    trace_cache = FgTraceMaterializationCache()
    base_trace_memo: dict[tuple, dict[str, Any]] = {}
    batches: dict[str, list[dict]] = {}
    try:
        tier_specs = [
            (
                tier,
                _tier_fixed_stats(song_stats, tier, base_color, target_color),
                song.mode != "non-precise" and tier == OPTIMIZER_BASELINE_TEAM_BUFF and base_color == target_color,
            )
            for tier in normalize_team_buff_sequence(tiers, default=DEFAULT_TEAM_BUFF_REPLAY_TIERS)
        ]
        results = _resolve_tiers(rows, tier_specs, song, curves, trace_cache)
        for (tier, _fixed, _carry), result in zip(tier_specs, results, strict=True):
            batches[tier] = _served_rows(rows, result, n, replay_fg, song, curves, base_trace_memo)
    finally:
        if replay_fg:
            release_fg_response_song_memory(fg_response_frontier_bundle_cache_key(song, curves))
    return batches
