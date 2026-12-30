from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.timing_modes import frame_margin_ms

__all__ = [
    "FGSongInputs",
]


@dataclass(frozen=True, slots=True)
class FGSongInputs:
    timestamps: Any
    perfect_candidates: Any
    great_candidates: Any
    perfect_floor: Any
    great_floor: Any
    late_great_floor: Any
    exit_ceiling: Any
    lanes: Any
    use_forced_great_timing: bool
    total_notes: int
    long_notes: int
    last_note_time: float
    primary_color: str
    secondary_color: str
    margin_seconds: float = 0.0
    note_types: Any = None


def fg_song_inputs(song) -> FGSongInputs:
    """The FG solver's view of a TimedSong.

    Precise carries the Perfect/Great candidate and floor envelopes (carry-aware FG); Non-Precise
    scores every activation and boundary at the hit timeline and has no forced-Great carry.
    """
    chart = song.chart
    hits = song.hit_timestamps
    enveloped = song.mode != "non-precise"
    return FGSongInputs(
        timestamps=hits,
        perfect_candidates=song.perfect_candidates if enveloped else hits,
        great_candidates=song.great_candidates if enveloped else hits,
        perfect_floor=song.perfect_floor if enveloped else hits,
        great_floor=song.great_floor if enveloped else hits,
        late_great_floor=song.late_great_floor if enveloped else None,
        exit_ceiling=song.exit_ceiling if enveloped else None,
        lanes=chart.lanes,
        use_forced_great_timing=enveloped,
        total_notes=chart.total_notes,
        long_notes=chart.long_notes,
        last_note_time=chart.last_note_time,
        primary_color=chart.primary,
        secondary_color=chart.secondary,
        margin_seconds=frame_margin_ms(song.mode) / 1000.0,
        note_types=chart.note_types,
    )
