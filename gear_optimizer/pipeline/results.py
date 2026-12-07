"""A solved song: what the in-flight pipeline hands to canonicalization and the store.

The song as timed for the solve, the stat curves, the GA's selected surface (the best effective loadouts, best
first) and the Force Greats results the FG stage (pipeline.fg.finish_fg) published for some of them, in its order.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..core.gem_defs import element_gem_count
from ..core.utils import get_selected_element
from ..frontier.fg_cache_types import require_response_surface
from ..gamedata import ELEMENTS, STATS, StatCurves, Stats
from ..solver.timing_envelope import TimedSong
from ..stats import GEM_KINDS, gems


@dataclass(frozen=True, slots=True)
class SolvedFg:
    """A Force Greats result as the FG stage solved it."""

    element: str
    gems: tuple[int, ...]  # per stats.GEM_KINDS
    stats: tuple[int, ...]  # per gamedata.STATS, gems applied: the stats its score was computed from
    surface: tuple[int, ...]  # the response surface the score replays from
    trace: dict[str, Any]  # the replay witness (ForceGreats without its score)
    score: int
    paired: int  # the base score it was solved against (the FG stage's own gate: a winner beats it)


@dataclass(frozen=True, slots=True)
class SolvedLoadout:
    """A selected loadout and the GA's Base result for it."""

    gear: tuple[str, ...]  # 6 names, slot order
    minis: tuple[str, ...]  # 3 names
    gems: tuple[int, ...]  # per stats.GEM_KINDS
    stats: Stats  # gems applied
    score: int


@dataclass(frozen=True, slots=True)
class ExactCertification:
    """Exactness certification flags from the Voronoi Multi-Vertex Branch-and-Bound solver."""

    base_top1: bool = False
    base_top_k: bool = False
    fg_top1: bool = False
    fg_top_k: bool = False


@dataclass(frozen=True, slots=True)
class SongSolve:
    song: str  # the results key (the chart's song name)
    tier: str
    timed: TimedSong
    curves: StatCurves
    loadouts: tuple[SolvedLoadout, ...]  # the selected GA surface, best first
    fg: tuple[tuple[int, SolvedFg], ...]  # (index into loadouts, its FG result) in the FG stage's order (FG score)
    certification: ExactCertification = ExactCertification()


def solved_fg(payload: Mapping[str, Any], *, default_element: str) -> SolvedFg:
    """An FG payload (Score, GemCounts, FT, FF, Selected Element, Stats, response_surface, ForceGreats)."""
    element = get_selected_element(payload, "") or default_element
    trace = {k: v for k, v in payload["ForceGreats"].items() if k != "final_score"}
    return SolvedFg(
        element=element,
        gems=gem_allocation(payload, element),
        stats=stats_tuple(payload["Stats"]),
        surface=tuple(require_response_surface(payload)),
        trace=trace,
        score=int(payload["Score"]),
        paired=int(payload["BaseScore"]),
    )


def gem_allocation(result: Mapping[str, Any], element: str) -> tuple[int, ...]:
    """The GEM_KINDS counts of a gem result (GemCounts + FT + FF); element gems count only for an element."""
    counts = result.get("GemCounts") or {}
    allocation = gems(
        pp=counts.get("Perfect Points", 0) or 0,
        cm=counts.get("Combo Multiplier", 0) or 0,
        fm=counts.get("Fever Multiplier", 0) or 0,
        ft=int(result.get("FT", 0) or 0),
        ff=int(result.get("FF", 0) or 0),
        element=element_gem_count(counts) if element in ELEMENTS else 0,
    )
    return tuple(allocation[k] for k in GEM_KINDS)


def stats_tuple(stats: Mapping[str, Any]) -> tuple[int, ...]:
    return tuple(int(stats[s]) for s in STATS)
