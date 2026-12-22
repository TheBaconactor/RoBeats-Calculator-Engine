"""Canonicalization: a solved song's results as the store's rows, every value computed once.

Per loadout of the GA surface:
- identity: the effective loadout hash (gear names + each mini's signature as the song sees it) and the minis as
  their equivalence groups in display rotation;
- meta result: the GA's gem allocation (song fixed stats: the baseline TeamBuff), scored by exact replay (precise:
  score + TimelineFrontier witness, physically validated; non-precise: fixed chart timing, no witness), which must
  give the GA's score; a loadout whose Base play no legal hit timing plays keeps no row;
- Force Greats result, for every loadout the FG stage solved: its result (solved at the song's timing), scored by an
  exact surface replay of a physically validated trace (the FG materializer's); it stays attached whether or not it
  beats the meta score (the store ranks the FG board);
- stored stats: recomputed from the item names and gems, and they must give the scores' stats back.
The rows come in the order the store numbers new loadouts (exact score ties rank by it): the run's best, the
loadouts whose FG result beat the base score it was solved against (FG stage order), then the rest of the surface.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..core.team_buff import team_buff_effect
from ..data.loadout_equivalence import (
    rotate_mini_groups_for_slot_display,
    song_mini_identity_table,
)
from ..gamedata import MINI_ASCENSION_VERSION, STATS, Gear, Mini, SongMini, StatCurves, song_minis
from gear_optimizer.data.loadout_hashing import loadout_hash_from_sig_strings
from gear_optimizer.trace.timeline import score_stats_exact_with_timeline_trace
from ..solver.scoring.exact_rescore import (
    score_stats_fixed_timing_exact_batch,
)
from gear_optimizer.trace.reconstruct import UnplayableTrace
from ..domain.timing_envelope import TimedSong
from ..rules import ELEMENT_GEM_GAIN, STAT_GEM_ELEMENT_GAIN, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL
from ..stats import GEM_KINDS, apply_gems, total
from ..store.boards import Row
from ..store.records import FgResult, Loadout, MetaResult, encode_trace
from .results import SolvedFg, SolvedLoadout, SongSolve

logger = logging.getLogger(__name__)

# The stats a score reads, besides the song's and the selected element.
_SCORE_STATS = ("Perfect Points", "Combo Multiplier", "Fever Multiplier", "Fever Fill Rate", "Fever Time")
_STAT_IDX = {name: i for i, name in enumerate(STATS)}
# (gem_slot_idx -> (stat_idx, stat_gain, elem_idx)) matching stats.GEM_KINDS order.
_GEM_SPEC = (
    (_STAT_IDX["Perfect Points"], STAT_GEM_GAIN_NORMAL, _STAT_IDX["Chill"]),
    (_STAT_IDX["Combo Multiplier"], STAT_GEM_GAIN_NORMAL, _STAT_IDX["Flow"]),
    (_STAT_IDX["Fever Multiplier"], STAT_GEM_GAIN_FEVER, _STAT_IDX["Rush"]),
    (_STAT_IDX["Fever Time"], STAT_GEM_GAIN_FEVER, _STAT_IDX["Beat"]),
    (_STAT_IDX["Fever Fill Rate"], STAT_GEM_GAIN_FEVER, _STAT_IDX["Vibe"]),
)


@dataclass(frozen=True, slots=True)
class Identity:
    """A loadout as the store keys it: the effective hash and the minis as their equivalence groups (display
    rotation); `reps` are the groups' representative names, which the stored stats are computed from."""

    loadout_hash: str
    gear: tuple[str, ...]
    groups: tuple[tuple[str, ...], ...]
    reps: tuple[str, ...]


MetaScorer = Callable[[Mapping[str, int], TimedSong, StatCurves, int], tuple[int, dict[str, Any] | None]]


def canonical_rows(
    solve: SongSolve,
    gears: Mapping[str, Gear],
    minis: Mapping[str, Mini],
    *,
    meta_scorer: MetaScorer | None = None,
    witnesses: dict[bytes, dict[str, Any]] | None = None,
) -> list[Row]:
    """Build the store rows once. Service callers keep decoded witnesses for the response."""
    encoded_traces: dict[int, bytes | None] = {}
    trace_refs: list[Any] = []

    def encode(trace):
        if trace is None:
            return None
        tid = id(trace)
        blob = encoded_traces.get(tid)
        if blob is None:
            blob = encode_trace(trace)
            encoded_traces[tid] = blob
            trace_refs.append(trace)
        if witnesses is not None and blob is not None:
            witnesses.setdefault(blob, trace)
        return blob

    song, curves = solve.timed, solve.curves
    primary, secondary = song.chart.primary, song.chart.secondary
    minis_cache = getattr(minis, "_digest_cache", None)
    targeting_key = None
    song_key = solve.song.strip()
    if minis_cache is not None and song_key:
        targets_by_song = minis_cache.get("targets_by_song")
        if targets_by_song is None:
            targets_by_song = {}
            for m in minis.values():
                for s in m.song_targets:
                    targets_by_song.setdefault(s, []).append(m.name)
            minis_cache["targets_by_song"] = targets_by_song
        if song_key not in targets_by_song:
            targeting_key = ("canonical_mini_view", primary, secondary)
    cached_view = minis_cache.get(targeting_key) if (minis_cache is not None and targeting_key is not None) else None
    if cached_view is not None:
        song_view, mini_lookup = cached_view
    else:
        song_view = {m.name: m for m in song_minis(minis.values(), solve.song, primary, secondary)}
        mini_lookup = song_mini_identity_table(song_view, primary, secondary, primary)
        if minis_cache is not None and targeting_key is not None:
            minis_cache[targeting_key] = (song_view, mini_lookup)
    fg_by_index = dict(solve.fg)
    if len(fg_by_index) != len(solve.fg):
        raise ValueError(f"{solve.song}: two FG results for one loadout")
    fixed_tier = team_buff_effect(solve.tier, primary)
    fixed_scores = (
        score_stats_fixed_timing_exact_batch([loadout.stats for loadout in solve.loadouts], song, curves)
        if meta_scorer is None and song.mode == "non-precise"
        else None
    )
    timeline_frontier = None
    if meta_scorer is None and fixed_scores is None and solve.loadouts:
        from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload

        timeline_frontier = build_or_load_timeline_frontier_payload(song, curves)
    base_trace_memo: dict[tuple, dict[str, Any]] = {}
    mini_group_memo: dict[tuple[str, ...], tuple[list[str], tuple[tuple[str, ...], ...], tuple[str, ...]]] = {}
    gear_vec_cache: dict[str, tuple[int, ...]] = {}
    mini_vec_cache: dict[str, tuple[int, ...]] = {}
    fixed_vec = tuple(fixed_tier.get(s, 0) for s in STATS)
    check_keys_by_elem: dict[str, tuple[tuple[str, int], ...]] = {}

    def _stats_vec(mapping: Mapping[str, int]) -> tuple[int, ...]:
        return tuple(mapping.get(s, 0) for s in STATS)

    def _check_keys(element: str) -> tuple[tuple[str, int], ...]:
        ck = check_keys_by_elem.get(element)
        if ck is None:
            ck = tuple((k, _STAT_IDX[k]) for k in dict.fromkeys((*_SCORE_STATS, primary, secondary, element)))
            check_keys_by_elem[element] = ck
        return ck

    out: list[Row] = []
    seen: set[str] = set()
    for i in row_order(len(solve.loadouts), [i for i, fg in solve.fg if fg.score > fg.paired]):
        loadout = solve.loadouts[i]
        gear = tuple(n for n in loadout.gear if n)
        names = tuple(n for n in loadout.minis if n)
        mg = mini_group_memo.get(names)
        if mg is None:
            entries = sorted(
                (mini_lookup.get(n) or (f"name|{n}", (n,)) for n in names),
                key=lambda item: item[0],
            )
            groups = tuple(tuple(g) for g in rotate_mini_groups_for_slot_display([list(g) for _sig, g in entries if g]))
            mg = ([sig for sig, _g in entries], groups, tuple(g[0] for g in groups if g))
            mini_group_memo[names] = mg
        sigs, groups, reps = mg
        lhash = loadout_hash_from_sig_strings(gear, sigs)
        if lhash in seen:
            raise ValueError(f"{solve.song}: the GA surface holds loadout {lhash} twice")
        seen.add(lhash)

        pre_vec = list(fixed_vec)
        perfect_time = 0
        for n in gear:
            g_obj = gears.get(n)
            if g_obj is not None:
                perfect_time += g_obj.perfect_time
                gv = gear_vec_cache.get(n)
                if gv is None:
                    gv = gear_vec_cache[n] = _stats_vec(g_obj.stats)
                for idx_s in range(10):
                    pre_vec[idx_s] += gv[idx_s]
        for n in reps:
            m_obj = song_view.get(n)
            if m_obj is not None:
                mv = mini_vec_cache.get(n)
                if mv is None:
                    mv = mini_vec_cache[n] = _stats_vec(m_obj.stats)
                for idx_s in range(10):
                    pre_vec[idx_s] += mv[idx_s]

        def stats_of(element: str, allocation: tuple[int, ...], solved: Mapping[str, int] | tuple[int, ...]) -> tuple[int, ...]:
            vals = pre_vec.copy()
            for g_i, (s_idx, s_gain, e_idx) in enumerate(_GEM_SPEC):
                cnt = allocation[g_i]
                if cnt:
                    vals[s_idx] += cnt * s_gain
                    vals[e_idx] += cnt * STAT_GEM_ELEMENT_GAIN
            elem_gems = allocation[5]
            if elem_gems:
                e_idx = _STAT_IDX.get(element)
                if e_idx is None or e_idx < 5:
                    raise ValueError(f"{elem_gems} element gems need a selected element, got {element!r}")
                vals[e_idx] += elem_gems * ELEMENT_GEM_GAIN
            if isinstance(solved, tuple):
                changed = [k for k, idx_s in _check_keys(element) if vals[idx_s] != solved[idx_s]]
            else:
                changed = [k for k, idx_s in _check_keys(element) if vals[idx_s] != solved[k]]
            if changed:
                raise ValueError(f"the canonical minis of {lhash} change scoring stats {changed}")
            return tuple(vals)

        try:
            if meta_scorer is not None:
                score, meta_trace = meta_scorer(loadout.stats, song, curves, perfect_time)
            elif fixed_scores is not None:
                score, meta_trace = int(fixed_scores[i]), None
            else:
                replay = score_stats_exact_with_timeline_trace(
                    loadout.stats,
                    song,
                    curves,
                    perfect_time,
                    copy=False,
                    memo=base_trace_memo,
                    frontier=timeline_frontier,
                )
                score, meta_trace = int(replay["score"]), replay["TimelineFrontier"]
        except UnplayableTrace as exc:
            logger.warning(
                "%s: no row for loadout %s, its Base play is unplayable: %s", solve.song, lhash, exc
            )
            continue
        if score != loadout.score:
            raise ValueError(f"{solve.song}: loadout {lhash} replays to {score}, not the GA's {loadout.score}")
        meta = MetaResult(
            element=primary, gems=loadout.gems, stats=stats_of(primary, loadout.gems, loadout.stats), updated=0, seq=0
        )
        fg = fg_trace = fg_score = None
        solved = fg_by_index.get(i)
        if solved is not None:
            fg_score, fg_trace = solved.score, _fg_trace(solved, song)
            fg = FgResult(
                element=solved.element,
                gems=solved.gems,
                stats=stats_of(solved.element, solved.gems, solved.stats),
                surface=solved.surface,
                updated=0,
                seq=0,
            )
        record = Loadout(
            mode=solve.timed.mode,
            song=solve.song,
            tier=solve.tier,
            loadout_hash=lhash,
            gear=gear,
            minis=groups,
            primary=primary,
            secondary=secondary,
            mini_ascension=MINI_ASCENSION_VERSION,
            score=score,
            fg_score=fg_score,
            meta=meta,
            fg=fg,
        )
        out.append(Row(record, encode(meta_trace), encode(fg_trace)))
    return out


def row_order(count: int, fg_indices: Sequence[int]) -> list[int]:
    """Surface indices in store order: the best, the loadouts with a winning FG result (FG stage order), the rest."""
    order = list(dict.fromkeys([0, *fg_indices])) if count else []
    placed = set(order)
    return order + [i for i in range(count) if i not in placed]


def loadout_identity(
    loadout: SolvedLoadout,
    song_view: Mapping[str, SongMini],
    primary: str,
    secondary: str,
    *,
    mini_lookup: Mapping[str, tuple[str, tuple[str, ...]]] | None = None,
) -> Identity:
    """The store identity of a meta-selected (primary element) loadout."""
    gear = tuple(n for n in loadout.gear if n)
    names = tuple(n for n in loadout.minis if n)
    lookup = song_mini_identity_table(song_view, primary, secondary, primary) if mini_lookup is None else mini_lookup
    entries = sorted(
        (lookup.get(n) or (f"name|{n}", (n,)) for n in names),
        key=lambda item: item[0],
    )
    groups = rotate_mini_groups_for_slot_display([list(g) for _sig, g in entries if g])
    return Identity(
        loadout_hash=loadout_hash_from_sig_strings(gear, [sig for sig, _g in entries]),
        gear=gear,
        groups=tuple(tuple(g) for g in groups),
        reps=tuple(g[0] for g in groups if g),
    )


def _verified_stats(
    pre_gem: Mapping[str, int],
    loadout_hash: str,
    element: str,
    allocation: tuple[int, ...],
    solved: Mapping[str, int],
    colors: tuple[str, str],
) -> tuple[int, ...]:
    stats = apply_gems(pre_gem, dict(zip(GEM_KINDS, allocation)), element)
    changed = [k for k in dict.fromkeys((*_SCORE_STATS, *colors, element)) if stats[k] != solved[k]]
    if changed:
        raise ValueError(f"the canonical minis of {loadout_hash} change scoring stats {changed}")
    return tuple(int(stats[s]) for s in STATS)


def stored_stats(
    fixed: Mapping[str, int],
    ident: Identity,
    gears: Mapping[str, Gear],
    song_view: Mapping[str, SongMini],
    element: str,
    allocation: tuple[int, ...],
    solved: Mapping[str, int],
    colors: tuple[str, str],
) -> tuple[int, ...]:
    """A result's stored stats: its gems on the loadout's items with the minis' representatives. They may differ
    from the stats it was solved with only in stats no score reads, else the representatives are wrong."""
    pre_gem = total(
        fixed,
        *(gears[n].stats for n in ident.gear if n in gears),
        *(song_view[n].stats for n in ident.reps if n in song_view),
    )
    return _verified_stats(pre_gem, ident.loadout_hash, element, allocation, solved, colors)


def _fg_trace(solved: SolvedFg, song: TimedSong) -> dict[str, Any]:
    """An FG result's replay witness (validated by the FG materializer); precise results must carry one."""
    if song.mode != "non-precise" and not solved.trace.get("frontier_trace"):
        raise ValueError(f"{song.chart.name}: an FG result without a frontier trace")
    return solved.trace
