"""Validated timeline witnesses and bounded replay memoization."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from gear_optimizer.domain.timing_envelope import TimedSong, fever_axes, fever_fill_denominators
from gear_optimizer.frontier.cache_scope import frontier_cache_is_ephemeral
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import MAX_STAT
from gear_optimizer.solver.scoring.exact_rescore import _best_timeline_score

# Base timeline-trace memo: the validated trace is a pure function of
# (frontier payload cache_key, FT cell, FF cell, winning pool row, Perfect Time) -- stats enter only
# through those. The cache_key is content-addressed (song + ref axes + cache version),
# so entries can never alias across songs or ref tables. Memoized values are kept
# pristine; every hand-out is a fresh copy because callers graft the per-note dicts
# into mutable details payloads.
# Reuse is intra-song only (the key carries the song cache_key). The cap must exceed one
# pass's distinct keys -- an on-demand tier build inserts at most 7 tiers x 51 rows, and the
# persistence authority pass re-requests the canonicalize pass's keys (<= a few x
# LOADOUTS_PER_SONG_LIMIT entries) -- or FIFO eviction turns every second-pass lookup into a miss.
_TIMELINE_TRACE_MEMO: dict[tuple, dict[str, Any]] = {}
_TIMELINE_RAW_TRACE_MEMO: dict[tuple, tuple[dict[str, Any], ...]] = {}
_TIMELINE_TRACE_MEMO_MAX = 1024
_TIMELINE_TRACE_MEMO_LOCK = threading.Lock()


def _copy_timeline_trace_meta(meta: dict[str, Any]) -> dict[str, Any]:
    out = dict(meta)
    out["frontier_trace"] = [dict(source) for source in meta["frontier_trace"]]
    out["response_surface"] = list(meta["response_surface"])
    return out


def score_stats_exact_with_timeline_trace(
    stats: Mapping[str, Any],
    song: TimedSong,
    curves: StatCurves,
    perfect_time: int,
    *,
    copy: bool = True,
    memo: dict[tuple, dict[str, Any]] | None = None,
    frontier: Any = None,
) -> dict[str, Any]:
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload

    total_notes = song.chart.total_notes
    frontier_result = build_or_load_timeline_frontier_payload(song, curves) if frontier is None else frontier
    payload = frontier_result.payload
    primary, secondary = song.chart.primary, song.chart.secondary
    best_score, pool_idx = _best_timeline_score(payload, curves, primary, secondary, stats, total_notes)
    ft_i = max(0, min(int(stats.get("Fever Time") or 0), MAX_STAT))
    ff_i = max(0, min(int(stats.get("Fever Fill Rate") or 0), MAX_STAT))
    memo_key = (frontier_result.cache_key, ft_i, ff_i, int(pool_idx), perfect_time)
    ephemeral = frontier_cache_is_ephemeral()
    frontier_meta = None if memo is None else memo.get(memo_key)
    if frontier_meta is None and not ephemeral:
        with _TIMELINE_TRACE_MEMO_LOCK:
            frontier_meta = _TIMELINE_TRACE_MEMO.get(memo_key)
        if frontier_meta is not None and memo is not None:
            memo[memo_key] = frontier_meta
    if frontier_meta is None:
        frontier_meta = _timeline_trace_for_payload_surface(
            payload=payload,
            pool_idx=int(pool_idx),
            ft_idx=ft_i,
            ff_idx=ff_i,
            song=song,
            curves=curves,
            perfect_time=perfect_time,
            raw_key=None if ephemeral else (frontier_result.cache_key, ft_i, ff_i, int(pool_idx)),
        )
        if not ephemeral:
            with _TIMELINE_TRACE_MEMO_LOCK:
                while len(_TIMELINE_TRACE_MEMO) >= _TIMELINE_TRACE_MEMO_MAX:
                    _TIMELINE_TRACE_MEMO.pop(next(iter(_TIMELINE_TRACE_MEMO)))
                _TIMELINE_TRACE_MEMO[memo_key] = frontier_meta
        if memo is not None:
            memo[memo_key] = frontier_meta
    return {
        "score": int(best_score),
        "TimelineFrontier": _copy_timeline_trace_meta(frontier_meta) if copy else frontier_meta,
    }


def _timeline_trace_for_payload_surface(
    *,
    payload: Any,
    pool_idx: int,
    ft_idx: int,
    ff_idx: int,
    song: TimedSong,
    curves: StatCurves,
    perfect_time: int,
    raw_key: tuple | None = None,
) -> dict[str, Any]:
    from gear_optimizer.trace.physical_replay import validate_base_physical_replay
    from gear_optimizer.trace.reconstruct import reconstruct_base_trace

    pool_idx_i = int(pool_idx)
    if pool_idx_i < 0 or pool_idx_i >= int(payload.frontier_pool_used):
        raise ValueError("Timeline frontier winner points outside the cached surface pool")

    body_fever = int(payload.grid_frontier_body_fever_pool[0, pool_idx_i])
    body_normal = int(payload.grid_frontier_body_normal_pool[0, pool_idx_i])
    words = tuple(int(payload.grid_frontier_masks_bits_pool[0, pool_idx_i, word]) for word in range(4))
    song_inputs = song.fg_inputs
    durations, thresholds = fever_axes(song_inputs.total_notes, song_inputs.long_notes, song_inputs.last_note_time, curves)
    raw_fever_fill = float(thresholds[ff_idx])
    fever_fill_denominator = float(
        fever_fill_denominators(song_inputs.total_notes - song_inputs.long_notes, curves.f64["Fever Fill Rate"])[ff_idx]
    )
    real_fever_time = float(durations[ft_idx])

    trace = None
    if raw_key is not None:
        with _TIMELINE_TRACE_MEMO_LOCK:
            trace = _TIMELINE_RAW_TRACE_MEMO.get(raw_key)
    if trace is None:
        trace = reconstruct_base_trace(
            song_inputs,
            head_words=(words[0], words[1], words[2], words[3]),
            body_fever=int(body_fever),
            raw_fever_fill=float(raw_fever_fill),
            real_fever_time=float(real_fever_time),
        )
        if raw_key is not None:
            with _TIMELINE_TRACE_MEMO_LOCK:
                while len(_TIMELINE_RAW_TRACE_MEMO) >= _TIMELINE_TRACE_MEMO_MAX:
                    _TIMELINE_RAW_TRACE_MEMO.pop(next(iter(_TIMELINE_RAW_TRACE_MEMO)))
                _TIMELINE_RAW_TRACE_MEMO[raw_key] = trace
    response_surface = [
        int(words[0]),
        int(words[1]),
        int(words[2]),
        int(words[3]),
        int(body_fever),
        int(body_normal),
    ]
    validate_base_physical_replay(
        frontier_trace=trace,
        response_surface=response_surface,
        timestamps=song.chart.timestamps,
        note_types=song.chart.note_types,
        lanes=song.chart.lanes,
        fever_fill_denominator=fever_fill_denominator,
        fever_duration_ms=float(real_fever_time) * 1000.0,
        timing_mode=song.mode,
        perfect_time=perfect_time,
    )
    return {
        "frontier_trace": [dict(section) for section in trace],
        "response_surface": response_surface,
        "frontier_pool_index": int(pool_idx_i),
        "activation_judgment": "perfect",
        "raw_fever_fill": fever_fill_denominator,
        "fever_duration_ms": float(real_fever_time) * 1000.0,
    }
