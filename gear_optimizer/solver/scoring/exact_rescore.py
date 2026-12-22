"""Exact float64 scoring of timed songs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from gear_optimizer.domain.fever_timeline import fixed_timeline_cell
from gear_optimizer.domain.timing_envelope import TimedSong, fever_axes
from gear_optimizer.rules import MAX_STAT

from ... import score as core_score
from ...gamedata import StatCurves


def _best_timeline_score(payload, curves, primary, secondary, stats, total_notes) -> tuple[int, int]:
    """Best score over the stats' timing frontier cell and the winning surface's pool index."""
    f = core_score.factors(stats, curves, primary, secondary)
    cell, offset = core_score.timeline_cell(payload, f.fever_time_row, f.fever_fill_row, MAX_STAT)
    best, index = core_score.best_timeline_score(f, cell, total_notes)
    return best, offset + index


def score_stats_exact(
    stats: Mapping[str, Any],
    song: TimedSong,
    curves: StatCurves,
) -> int:
    return int(score_stats_exact_batch([stats], song, curves)[0])


def score_stats_exact_batch(
    stats_rows: Sequence[Mapping[str, Any]],
    song: TimedSong,
    curves: StatCurves,
) -> list[int]:
    """Exact Perfect-window base scores: the best surface of each row's timing frontier cell."""
    if not stats_rows:
        return []
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload

    total_notes = song.chart.total_notes
    payload = build_or_load_timeline_frontier_payload(song, curves).payload
    primary, secondary = song.chart.primary, song.chart.secondary
    return [
        _best_timeline_score(payload, curves, primary, secondary, stats, total_notes)[0]
        for stats in stats_rows
    ]


def score_base_exact_batch(
    stats_rows: Sequence[Mapping[str, Any]],
    song: TimedSong,
    curves: StatCurves,
) -> list[int]:
    """Exact base scores at the song's timing: non-precise on its hit timeline, precise on the Perfect-window
    timing frontier."""
    if song.mode == "non-precise":
        return score_stats_fixed_timing_exact_batch(stats_rows, song, curves)
    return score_stats_exact_batch(stats_rows, song, curves)


def score_stats_fixed_timing_exact(
    stats: Mapping[str, Any],
    song: TimedSong,
    curves: StatCurves,
) -> int:
    """Exact f64 base replay under fixed 0ms timing (see ``*_batch``)."""
    return int(score_stats_fixed_timing_exact_batch([stats], song, curves)[0])


def score_stats_fixed_timing_exact_batch(
    stats_rows: Sequence[Mapping[str, Any]],
    song: TimedSong,
    curves: StatCurves,
) -> list[int]:
    """
    Exact f64 base replay at the song's hit timeline (fixed timing).

    Scores ``song.hit_timestamps``: the chart itself, or ``chart + T`` for a custom non-precise offset.
    This is the deterministic hit-time fever timeline -- NOT the Perfect-window frontier used by
    ``score_stats_exact_batch`` -- and independent of any frontier payload.
    """
    return score_stats_timing_exact_batch(stats_rows, song, curves, song.hit_timestamps)


def score_stats_timing_exact_batch(
    stats_rows: Sequence[Mapping[str, Any]],
    song: TimedSong,
    curves: StatCurves,
    hit_timestamps: Any,
) -> list[int]:
    """
    Exact f64 base replay under an EXPLICIT per-note hit-time timeline (chart time + a per-note offset).

    Only the fever-window boundaries depend on the hit times; Long Notes and Last Note Time are the
    chart's. ``hit_timestamps`` must give every note a time, in note order.
    """
    if not stats_rows:
        return []
    chart = song.chart.timestamps
    hits = np.asarray(hit_timestamps, dtype=np.float32)
    if hits.shape != chart.shape:
        raise ValueError(
            f"score_stats_timing_exact_batch: hit_timestamps length {hits.shape[0]} != song note count {chart.shape[0]}"
        )
    if hits.shape[0] > 1 and bool(np.any(np.diff(hits) < 0)):
        raise ValueError(
            "score_stats_timing_exact_batch: hit_timestamps must be non-decreasing "
            "(a per-note timing offset may not reorder notes)"
        )
    durations, thresholds = fever_axes(song.chart.total_notes, song.chart.long_notes, song.chart.last_note_time, curves)
    primary, secondary = song.chart.primary, song.chart.secondary
    cells: dict[tuple[int, int], core_score.TimelineCell] = {}
    scores: list[int] = []
    for stats in stats_rows:
        f = core_score.factors(stats, curves, primary, secondary)
        key = (max(0, min(f.fever_time_row, MAX_STAT)), max(0, min(f.fever_fill_row, MAX_STAT)))
        cell = cells.get(key)
        if cell is None:
            cell = cells[key] = fixed_timeline_cell(
                hits, fill_notes=int(np.ceil(thresholds[key[1]])), fever_duration=float(durations[key[0]])
            )
        scores.append(core_score.best_timeline_score(f, cell, int(chart.shape[0]))[0])
    return scores


def score_force_greats_response_surface_exact(
    stats: Mapping[str, Any],
    song: TimedSong,
    curves: StatCurves,
    surface: Any,
) -> int:
    """
    Exact f64 replay for a solved FG response surface.

    The response surface is the canonical representation for timeline-frontier
    FG because it can encode Fever+Great overlap; forced-count configs cannot.
    """
    if not stats:
        raise ValueError("FG response surface replay needs stats")
    total_notes = song.chart.total_notes
    primary, secondary = song.chart.primary, song.chart.secondary
    f = core_score.factors(stats, curves, primary, secondary)
    return core_score.fg_surface_score(f, surface, total_notes)
