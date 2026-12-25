from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gear_optimizer.domain.timing_envelope import TimedSong, fever_fill_denominators
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import MAX_STAT
from gear_optimizer.solver.scoring.exact_rescore import score_force_greats_response_surface_exact
from gear_optimizer.domain.frontier_types import FgResponseFrontierSolveResult
from gear_optimizer.trace.reconstruct import (
    FgTraceEdgeOptionsCache,
    UnplayableTrace,
    reconstruct_force_greats_response_trace,
)


from .physical_replay import SongReplayGeometry, build_song_replay_geometry, validate_force_greats_physical_replay


@dataclass(slots=True)
class FgTraceMaterializationCache:
    """One song's validated traces, raw reconstructed traces (independent of Perfect Time), and section options."""

    traces: dict[Any, list[dict[str, Any]]] = field(default_factory=dict)
    raw_traces: dict[Any, list[dict[str, Any]]] = field(default_factory=dict)
    failed_raw: dict[Any, str] = field(default_factory=dict)
    failed_traces: dict[Any, str] = field(default_factory=dict)
    edge_options: FgTraceEdgeOptionsCache = field(default_factory=FgTraceEdgeOptionsCache)
    geometry: tuple[tuple[Any, Any, Any], SongReplayGeometry] | None = None


def materialize_force_payload_from_response_frontier(
    *,
    base_stats: dict[str, Any],
    paired_base_score: int,
    selected_element: str,
    result: FgResponseFrontierSolveResult,
    song: TimedSong,
    curves: StatCurves,
    trace_cache: FgTraceMaterializationCache,
    perfect_time: int,
) -> dict[str, Any]:
    if paired_base_score <= 0:
        raise ValueError("ForceGreats response frontier is missing paired source base score.")
    song_inputs = song.fg_inputs
    surface = result.surface
    # The frontier plans against the fill threshold (result.raw_fever_fill); the replay and the persisted trace use the
    # game's own fill denominator for the final Fever Fill stat, so the stored plan is checked against the game's
    # float64 bar.
    fever_fill_denominator = float(
        fever_fill_denominators(
            int(song_inputs.total_notes) - int(song_inputs.long_notes),
            curves.f64["Fever Fill Rate"][min(int(result.stats["Fever Fill Rate"]), MAX_STAT)],
        )
    )
    # Reconstruction depends only on the surface and frontier fever geometry (not Perfect Time or float64 fill
    # denominator), so loadouts with different Perfect Time share one raw trace while each distinct replay geometry
    # runs its own physical validation once before entering `traces`.
    raw_key = (
        result.non_fever_base,
        tuple(surface),
        result.raw_fever_fill,
        result.real_fever_time,
        bool(song_inputs.use_forced_great_timing),
    )
    trace_key = (raw_key, fever_fill_denominator, perfect_time)
    failed_msg = trace_cache.failed_traces.get(trace_key)
    if failed_msg is not None:
        raise UnplayableTrace(failed_msg)
    base_trace = trace_cache.traces.get(trace_key)
    if base_trace is None:
        raw_failed = trace_cache.failed_raw.get(raw_key)
        if raw_failed is not None:
            raise UnplayableTrace(raw_failed)
        raw_trace = trace_cache.raw_traces.get(raw_key)
        if raw_trace is None:
            try:
                raw_trace = list(
                    reconstruct_force_greats_response_trace(
                        inputs=song_inputs,
                        non_fever_base=result.non_fever_base,
                        target_surface=surface,
                        raw_fever_fill=result.raw_fever_fill,
                        real_fever_time=result.real_fever_time,
                        edge_options_cache=trace_cache.edge_options,
                    )
                )
            except UnplayableTrace as exc:
                trace_cache.failed_raw[raw_key] = str(exc)
                raise
            trace_cache.raw_traces[raw_key] = raw_trace
        geom_key = (song_inputs.timestamps, song.chart.note_types, song_inputs.lanes)
        if trace_cache.geometry is not None and all(a is b for a, b in zip(trace_cache.geometry[0], geom_key, strict=True)):
            geom = trace_cache.geometry[1]
        else:
            geom = build_song_replay_geometry(song_inputs.timestamps, song.chart.note_types, song_inputs.lanes)
            trace_cache.geometry = (geom_key, geom)
        try:
            validate_force_greats_physical_replay(
                frontier_trace=raw_trace,
                surface=surface,
                timestamps=song_inputs.timestamps,
                note_types=song.chart.note_types,
                lanes=song_inputs.lanes,
                fever_fill_denominator=fever_fill_denominator,
                real_fever_time=result.real_fever_time,
                timing_mode=song.mode,
                perfect_time=perfect_time,
                geometry=geom,
            )
        except UnplayableTrace as exc:
            trace_cache.failed_traces[trace_key] = str(exc)
            raise
        base_trace = raw_trace
        trace_cache.traces[trace_key] = base_trace
    final_score = int(score_force_greats_response_surface_exact(result.stats, song, curves, surface))
    return {
        "BaseStats": dict(base_stats),
        "Stats": dict(result.stats),
        "BaseScore": int(paired_base_score),
        "Score": final_score,
        "Selected Element": selected_element,
        "GemCounts": dict(result.gem_counts),
        "FT": int(result.ft),
        "FF": int(result.ff),
        "response_surface": list(surface),
        "ForceGreats": {
            "final_score": final_score,
            # Fever-window parameters of this surface (the server's feverFillDenom and the fever duration in seconds):
            # the legality audit re-derives the fill crossing and drain from them without re-solving, and the frontend
            # timing graph places the fever window.
            "raw_fever_fill": fever_fill_denominator,
            "real_fever_time": result.real_fever_time,
            "frontier_trace": base_trace,
            "non_fever_base": result.non_fever_base,
        },
    }
