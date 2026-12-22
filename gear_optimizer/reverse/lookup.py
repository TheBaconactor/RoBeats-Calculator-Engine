"""Score verdicts, plausibility and shared-line queries."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import ceil

import numpy as np

from gear_optimizer.gamedata import perfect_time_of
from gear_optimizer.gpu.reverse_lines import MAX_CLASSES, LineQuery
from gear_optimizer.rules import GEM_BUDGET

from . import loadouts
from .fever_reach import event_times, fever_span
from .greats import casual_classes
from .invert import score_ceiling
from .replay import play_offsets
from .sets import _LINE_BASES, FoundSet, StatLine, _sets_of, _stat_lines, stat_keys
from .song_prep import _AXIS, _TIME_GEM_COUNTS, _WIDEST_PERFECT_TIME, ReverseSong
from .timelines import (
    _GREATS_SEARCHED,
    _NO_CLASSES,
    PlayInfo,
    _casual_cell,
    _casual_timelines,
    _casual_window,
    _classes_of,
    _timelines_of,
    lost_quarters,
)

_SHARED_BASES = 100_000_000
_TIME_PER_GEM = 2
# An Okay costs three quarters, so losses of up to two can only be Greats.
_ONLY_GREATS = 2
# Allow 2.5 times the largest observed shift in fever notes (26 across 3,005 stored developer rows).
_FEVER_NOTES_PER_NOTE = 64
_PLAUSIBLE_SHARE = 0.25


@dataclass(frozen=True, slots=True)
class UnreleasedItem:
    """What a set would need beyond the released items: the slot, the item it would beat, the extra primary points."""

    slot: str
    beats: str
    extra_primary: int
    plausible: bool


@dataclass(frozen=True, slots=True)
class Reverse:
    verdict: str  # sets, lines (stats fit, no set reaches or guess fits them), unresolved, unreleased or exploited
    sets: tuple[FoundSet, ...]
    lines: int  # the exact stat lines under the ceiling that the lookup kept
    finished: bool  # every line was kept and searched to its end
    ceiling: float | None = None  # past the score: the first line found that reaches it
    unreleased: UnreleasedItem | None = None
    evidence: tuple[str, ...] = ()
    stat_lines: tuple[StatLine, ...] = ()  # the likeliest lines, likeliest first


def _honest_time(play: PlayInfo, song: ReverseSong) -> int:
    """The most Perfect Time a build can wear that reaches this score: the strongest gear of each slot, and the gems the
    ceiling leaves room for. A gem spent on it gives up a color gem, so near a song's top there is none."""
    gems = next((count - 1 for count, top in zip(_TIME_GEM_COUNTS, song.widest[2]) if play.score > top), GEM_BUDGET)
    strongest: dict[str, int] = {}
    for gear in song.gears.values():
        strongest[gear.slot] = max(strongest.get(gear.slot, 0), gear.perfect_time)
    return min(sum(strongest.values()) + _TIME_PER_GEM * gems, _WIDEST_PERFECT_TIME)


def _casual_highest(song: ReverseSong, quarters: int) -> float:
    """The most a play at this accuracy can score in Casual, at the widest Perfect window: Greats cost the least accuracy
    per note of fever they move, and they move it past what the ceiling of clean plays holds."""
    naked = song.naked
    threshold, duration = _casual_cell(song)
    times = event_times(song.chart, _WIDEST_PERFECT_TIME, quarters)
    most = fever_span(times, (ceil(threshold), ceil(threshold + quarters / 2.0)), duration)[1]
    normal, full = naked.base * naked.combo, naked.base * naked.combo * naked.fever
    return song.chart.total_notes * normal + most * (full - normal)


def _casual_evidence(play: PlayInfo, song: ReverseSong, lost: tuple[int, int]) -> str | None:
    """Why the Casual score cannot come from an honest Compete play, if it cannot. The server fills the bar from each
    event's time offset and scores the result the event states (push_note_sequence), so a Perfect stated on a Great's
    offset keeps a Perfect's points and a Great's fill; that moves the casual fever too, and base stats hide nothing.
    Casual matches are out: their client zeroes Perfect Time and their server does not. Below 100% only a score over what
    the accuracy leaves is proof: Okays and Misses take a Casual score down in ways this span does not hold."""
    window = _casual_window(play)
    if window is None or play.accuracy is None or play.match_mode != "Compete":
        return None
    low, high = window
    if lost[1] == 0:
        # Every Casual score of a clean play: base stats, any timing inside the widest Perfect window a build at this score wears.
        timelines = _casual_timelines(song, 0, _honest_time(play, song))
        if timelines is None:
            raise ValueError("fever walk: the casual cell outgrew its tables")
        values = {score for score, _losses in timelines}
        if any(low <= value <= high for value in values):
            return None
        return f"Casual score {low:.0f}..{high:.0f} is none of the {len(values)} a clean play reaches: {sorted(values)[:6]}"
    highest = _casual_highest(song, lost[1])
    if low <= highest:
        return None
    return f"Casual score {low:.0f}..{high:.0f} is over {highest:.0f}, the most a play at this accuracy reaches"


def _no_clean_line(play: PlayInfo, song: ReverseSong) -> str | None:
    """Why no honest clean play gives this score, if none does: no stats under the ceiling reach it on any timeline of the
    widest Perfect window a build at this score wears, at its Gear Power. This holds for any level of gear: it asks for
    stat lines, not sets."""
    if play.gear_power is None or play.accuracy is None or play.match_mode != "Compete":
        return None
    perfect_time = _honest_time(play, song)
    query = LineQuery(int(play.score), play.gear_power, 0, _NO_CLASSES, _LINE_BASES)
    lines = _stat_lines(song, _timelines_of(song, 0, False, perfect_time), query)
    if lines.targets.shape[0] or not lines.complete:
        return None
    return f"no stats at Gear Power {play.gear_power} give {play.score} on any clean timeline up to Perfect Time {perfect_time}"


def _no_great_place(play: PlayInfo, song: ReverseSong, greats: int) -> str | None:
    """Why no honest play with this many Greats gives this Casual score, if none does; only Greats cost so few quarters."""
    window = _casual_window(play)
    if window is None or play.match_mode != "Compete":
        return None
    timelines = _casual_timelines(song, greats, _honest_time(play, song))
    if timelines is None or casual_classes(window, timelines, greats, 0).shape[0]:
        return None
    return f"Casual score {window[0]:.0f}..{window[1]:.0f} is no placement of {greats} Greats on any honest timeline"


def _honest_ceiling(play: PlayInfo, song: ReverseSong, lost: tuple[int, int]) -> tuple[float, float]:
    """The most an honest play scores with any released loadout at any Perfect window, never under a real score, or the
    first line past the play's score; and the base value there."""
    arrays, relief, _tops = song.widest
    spare = float(_FEVER_NOTES_PER_NOTE * lost[1])
    best, line = score_ceiling(arrays, song.multipliers[::2], song.notes, (song.vertex_values, song.vertex_prices, relief), spare, float(play.score))
    return best, line[3]


def _unreleased_item(play: PlayInfo, song: ReverseSong, ceiling: float, base: float) -> UnreleasedItem:
    """The item that would close the gap to the ceiling, in the slot where it stands least over the slot's strongest."""
    space = song.space
    per_point = float(2 * space.gems[5, 5] + space.gems[5, 6]) / float(space.gems[5, 5])
    extra = ceil((float(play.score) / ceiling - 1.0) * base / per_point)
    choices = []
    for slot, name in enumerate((*loadouts.GEAR_SLOTS, "Mini")):
        weights = space.items[space.starts[slot] : space.starts[slot + 1], 1:].sum(axis=1)
        strongest = int(np.argmax(weights))
        choices.append((extra / max(float(weights[strongest]), 1.0), name, space.names[int(space.starts[slot]) + strongest]))
    share, slot, item = min(choices)
    return UnreleasedItem(slot, item, extra, share <= _PLAUSIBLE_SHARE)


def reverse_score(play: PlayInfo, song: ReverseSong, *, limit: int = 8) -> Reverse:
    """The sets behind a play, ranked, each with its play's hit offsets; or what it would take; or the verdict that no honest
    play gives it."""
    lost = lost_quarters(play, song.chart.total_notes)
    found, listed, count, finished = [], [], 0, True
    for greats in range(lost[0], min(lost[1], _GREATS_SEARCHED) + 1):
        more, stat_lines, lines, done = _sets_of(play, song, greats, limit)
        found, listed, count, finished = found + more, listed + stat_lines, count + lines, finished and done
    found.sort(key=lambda row: row.cost)
    plays: dict[tuple, dict[int, float] | None] = {}  # sets of one line share their play
    for at, row in enumerate(found):
        play_key = row.surface, row.stats["Fever Time"], row.stats["Fever Fill Rate"], perfect_time_of(row.gear, song.gears)
        if play_key not in plays:
            plays[play_key] = play_offsets(song.chart, song.curves, *play_key)
        found[at] = replace(row, hits=plays[play_key])
    listed = sorted(listed, key=lambda line: line.cost)[:limit]
    evidence = _casual_evidence(play, song, lost)
    if evidence is None and not found and lost[1] == 0 and count == 0 and finished:
        evidence = _no_clean_line(play, song)
    if evidence is None and 0 < lost[0] == lost[1] <= _ONLY_GREATS:
        evidence = _no_great_place(play, song, lost[0])
    if evidence is not None:
        return Reverse("exploited", tuple(found), count, finished, evidence=(evidence,), stat_lines=tuple(listed))
    if found:
        return Reverse("sets", tuple(found), count, finished, stat_lines=tuple(listed))
    ceiling, base = _honest_ceiling(play, song, lost)
    if listed:
        return Reverse("lines", (), count, finished, ceiling, stat_lines=tuple(listed))
    if play.score <= ceiling:
        return Reverse("unresolved", (), count, finished, ceiling)
    item = _unreleased_item(play, song, ceiling, base)
    return Reverse("unreleased" if item.plausible else "exploited", (), count, finished, ceiling, item)


# --- one player's rows on several songs ------------------------------------------------


def _row_keys(play: PlayInfo, song: ReverseSong) -> tuple[np.ndarray, bool]:
    """Every (CM, FM, FT, FF, Perfect Points) that gives a row at its Gear Power, under the ceiling, as one number each, and whether
    they are all."""
    if play.gear_power is None:
        raise ValueError("Shared stat lines require Gear Power for every play")
    lost = lost_quarters(play, song.chart.total_notes)
    keys = []
    every_line = lost[1] <= _GREATS_SEARCHED
    for greats in range(lost[0], min(lost[1], _GREATS_SEARCHED) + 1):
        classes = _classes_of(play, song, greats)
        if classes is None or classes.shape[0] > MAX_CLASSES:
            every_line = False
        elif greats == 0 or classes.shape[0]:
            lines = _stat_lines(song, _timelines_of(song, greats, False), LineQuery(int(play.score), play.gear_power, greats, classes, _SHARED_BASES))
            every_line = every_line and lines.complete
            keys.append(stat_keys(lines.targets))
    return (np.unique(np.concatenate(keys)) if keys else np.empty(0, dtype=np.int64)), every_line


def shared_lines(rows: list[tuple[PlayInfo, ReverseSong]]) -> np.ndarray:
    """The stats one player's rows on several songs can share: (CM, FM, FT, FF, Perfect Points) rows. One row leaves thousands far
    below a song's top, and each more leaves a sliver of them, so this names arbitrary gear where a row cannot, if the player wore
    one set for all of them. Every row needs its Gear Power. A row whose lines are not all known cannot rule any out: it counts
    for nothing."""
    shared = None
    for play, song in rows:
        keys, every_line = _row_keys(play, song)
        if every_line:
            shared = keys if shared is None else np.intersect1d(shared, keys)
    shared = np.empty(0, dtype=np.int64) if shared is None else shared
    return np.column_stack(((shared // _AXIS**4), (shared // _AXIS**3) % _AXIS, (shared // _AXIS**2) % _AXIS, (shared // _AXIS) % _AXIS, shared % _AXIS))
