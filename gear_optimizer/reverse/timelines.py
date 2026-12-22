"""Walk Great-count and Casual score constraints."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import ceil, floor

import numpy as np

from gear_optimizer.domain.frontier_types import FgResponseSurface
from gear_optimizer.domain.timing_envelope import fever_axes
from gear_optimizer.gpu.reverse_lines import surface_tables
from gear_optimizer.score import Factors, fg_surface_score

from .fever_reach import (
    FeverSurfaces,
    event_times,
    great_times,
    pattern_words,
    walk_cell,
    walk_scratch,
)
from .greats import (
    CLASS_COLUMNS,
    HEAD_LISTED,
    band_surfaces,
    casual_classes,
    cell_sums,
)
from .song_prep import _AXIS, ReverseSong, Timelines, _cell_relief, _walked

# Beyond the walk limit, search a band around the last walked timelines.
_GREATS_SEARCHED = 16
_GREATS_WALKED = 8
_BAND_NOTES = 8
_NEAR_NOTES = 2
_SCRATCH_ROWS = 1 << 15
_MULTIPLIER_ROUNDING = 0.005
# Accuracy is saved to five decimals and displayed to two (PlayerSongPlay.lua and SongDisplayElement.lua).
_ACCURACY_ROUNDING = 0.0055
_NO_CLASSES = np.empty((0, CLASS_COLUMNS), dtype=np.int64)


def _near_chart_time(song: ReverseSong, surfaces: FeverSurfaces, same_head: bool) -> FeverSurfaces:
    """The surfaces with only the cells whose chart-time timeline they lie within _NEAR_NOTES of; same_head: and share its head."""
    owner = np.repeat(np.arange(surfaces.cell_start.shape[0] - 1), np.diff(surfaces.cell_start))
    near = np.abs(surfaces.body_fever[owner] - song.chart_fever[surfaces.cells]) <= _NEAR_NOTES
    if same_head:
        near &= (surfaces.words[surfaces.pattern[owner], :4] == song.chart_head[surfaces.cells]).all(axis=1)
    alive = np.bincount(owner[near], minlength=surfaces.body_fever.shape[0])
    kept = alive > 0
    return replace(surfaces, pattern=surfaces.pattern[kept], body_fever=surfaces.body_fever[kept], cell_start=np.concatenate(([0], np.cumsum(alive[kept]))), cells=surfaces.cells[near])


def _timelines_of(song: ReverseSong, greats: int, near: bool, perfect_time: int = 0) -> Timelines:
    """The timelines of a play with this many Greats at this Perfect Time, built the first time a lookup needs them: walked for
    few Greats, past _GREATS_WALKED the band around those walked for that many; near: only those near a cell's chart-time
    timeline, up to _GREATS_WALKED Greats with its head."""
    walked_for, past = min(greats, _GREATS_WALKED), greats > _GREATS_WALKED
    key = perfect_time, walked_for, past, near
    if key not in song.timelines:
        surfaces = _walked(song, perfect_time, walked_for)
        if near:
            surfaces = _near_chart_time(song, surfaces, not past)
        relief = _cell_relief(surfaces.cell_start, surfaces.cells, song.vertex_prices).astype(np.float32)
        sums = cell_sums(surfaces.cell_start, surfaces.cells)
        walk = surfaces.pattern, surfaces.body_fever, surfaces.cell_start, surfaces.cells, song.chart_fever
        pattern, body, wide_relief, wide_sums, bands, off = band_surfaces(walk, relief, sums, _BAND_NOTES if past and not near else 0, song.notes[1])
        first = np.argsort(off, kind="stable")
        tables = surface_tables((surfaces.words, surfaces.coeffs), (pattern[first], body[first]), wide_sums[first], wide_relief[first], song.notes[1])
        owner = np.repeat(np.arange(surfaces.cell_start.shape[0] - 1), np.diff(surfaces.cell_start))
        by_sum = np.lexsort((surfaces.cells // _AXIS + surfaces.cells % _AXIS, owner))
        song.timelines[key] = Timelines(tables, bands[first], surfaces.cell_start, surfaces.cells[by_sum])
    return song.timelines[key]


def warm_song(song: ReverseSong, accuracy: float | None) -> None:
    """Ahead of a lookup, the walks it may need at this accuracy: the widest Perfect window's, which its verdict reads, and
    each Great count's timelines near chart time and on every timeline (_sets_of), so the lookup itself only searches. It
    changes no answer: lookups walk the same timelines, once per song."""
    song.widest  # cached: built here, the first time
    lost = lost_quarters(PlayInfo(1, accuracy), song.chart.total_notes)
    for greats in range(lost[0], min(lost[1], _GREATS_SEARCHED) + 1):
        for near in (True, False) if greats else (False,):
            _timelines_of(song, greats, near)


# --- a play, and what its Casual score tells of its Greats -------------------------


@dataclass(frozen=True, slots=True)
class PlayInfo:
    """A play as the Top Scores menu shows it, the tool's whole input: a row's accuracy (percent), score, mode and Gear
    Multiplier (score / Casual score, two decimals), and what its View button adds: the Casual Mode Score and Gear Power."""

    score: int
    accuracy: float | None = None
    casual_score: int | None = None
    gear_multiplier: float | None = None
    gear_power: int | None = None
    match_mode: str = "Compete"


def lost_quarters(play: PlayInfo, notes: int) -> tuple[int, int]:
    """The lowest and highest quarters of a note a play's accuracy can have lost: a Great costs one, an Okay three, a Miss
    four, and the two decimals leave a range. A bare score is taken as a clean play."""
    if play.accuracy is None:
        return 0, 0
    middle = (100.0 - play.accuracy) / 100.0 * notes * 4.0
    spread = _ACCURACY_ROUNDING / 100.0 * notes * 4.0
    return max(0, ceil(middle - spread)), max(0, floor(middle + spread))


def _casual_window(play: PlayInfo) -> tuple[float, float] | None:
    """The Casual score a play shows: exactly, or within the rounding of its Gear Multiplier."""
    if play.casual_score is not None:
        return float(play.casual_score), float(play.casual_score)
    if play.gear_multiplier is None:
        return None
    low = play.score / (play.gear_multiplier + _MULTIPLIER_ROUNDING)
    if play.gear_multiplier <= _MULTIPLIER_ROUNDING:
        return low, np.inf
    return low, play.score / (play.gear_multiplier - _MULTIPLIER_ROUNDING)


def _casual_cell(song: ReverseSong) -> tuple[float, float]:
    """Cell (0, 0), where a play's Casual score is played: its Perfect-only fill and its fever ms."""
    durations, thresholds = fever_axes(song.chart.total_notes, song.chart.long_notes, song.chart.last_note_time, song.curves)
    return float(thresholds[0]), float(durations[0]) * 1000.0


def _great_losses(scored: Factors, head: int, fever: float = 1.0) -> np.ndarray:
    """What a Great costs a set at each head note, in fever at that multiplier."""
    ramp = scored.ramp[:head]
    return np.floor(scored.base * ramp * fever).astype(np.int64) - np.floor(float(scored.great_base) * ramp * fever).astype(np.int64)


def _casual_timelines(song: ReverseSong, greats: int, perfect_time: int = 0) -> list[tuple[int, np.ndarray]] | None:
    """Per Casual timeline of a play with this many Greats: its score with no Greats, what a Great costs at each head note.
    Past _GREATS_WALKED the band around the timelines walked for those, as in _timelines_of. None when the walk's tables
    cannot hold them. Worked out once per song, walk, band and Perfect Time."""
    key = min(greats, _GREATS_WALKED), _BAND_NOTES if greats > _GREATS_WALKED else 0, perfect_time
    if key not in song.casual:
        song.casual[key] = _casual_walk(song, *key)
    return song.casual[key]


def _casual_walk(song: ReverseSong, walked: int, band: int, perfect_time: int) -> list[tuple[int, np.ndarray]] | None:
    chart, naked = song.chart, song.naked
    head, body = song.notes
    out = np.empty((_SCRATCH_ROWS, 5), dtype=np.int64)
    ends = np.full((chart.total_notes, 6), -1, dtype=np.int64)
    threshold, duration = _casual_cell(song)
    scratch = walk_scratch(chart.total_notes, walked, _SCRATCH_ROWS)
    written = walk_cell(event_times(chart, perfect_time), great_times(chart, perfect_time), (threshold, walked), duration, scratch, out, ends)
    if written < 0:
        return None
    normal, inside = _great_losses(naked, head), _great_losses(naked, head, naked.fever)
    fever_gain = floor(naked.base * naked.combo * naked.fever) - floor(naked.base * naked.combo)  # of a body note in fever
    timelines = []
    for words, (lowest, highest, bits) in zip(pattern_words(out[:written, 0], out[:written, 1]).tolist(), out[:written, 2:5].tolist()):
        in_fever = np.unpackbits(np.asarray(words[:4], dtype="<u4").view(np.uint8), bitorder="little")[:head].astype(bool)
        losses = np.where(in_fever, inside, normal)
        clean = fg_surface_score(naked, FgResponseSurface._make((*words, 0, 0, 0)), chart.total_notes)
        for body_fever in range(max(lowest - band, 0), min(highest + band, body) + 1):
            if band or bits < 0 or (bits >> (body_fever - lowest)) & 1:
                timelines.append((clean + body_fever * fever_gain, losses))
    return timelines


def _classes_of(play: PlayInfo, song: ReverseSong, greats: int) -> np.ndarray | None:
    """Where a play's Greats can lie, empty for a clean play; None when the row cannot tell: Greats need the Casual score and Gear
    Power, what tells a line's Greats apart. Head Greats are listed note by note only where some timeline has head fever."""
    if greats == 0:
        return _NO_CLASSES
    window = _casual_window(play)
    if window is None or play.gear_power is None:
        return None
    casual = _casual_timelines(song, greats)
    if casual is None:
        return None
    head_fever = np.any(_walked(song, 0, min(greats, _GREATS_WALKED)).words[:, :4])
    return casual_classes(window, casual, greats, HEAD_LISTED if head_fever else 0)
