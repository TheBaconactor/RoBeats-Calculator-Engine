"""The FG response-frontier cache as the engine uses it: a song's bundle is built or extended on disk
(fg_cache_store), and read as a scoring bundle through a small memory tier."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import dataclasses
import threading
import time
from pathlib import Path

import numpy as np

from gear_optimizer.core.file_lock import exclusive_file_lock
from gear_optimizer.frontier.cache_scope import ephemeral_fg_store, frontier_cache_is_ephemeral
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import MAX_STAT
from gear_optimizer.domain.timing_envelope import TimedSong

from .cache import MemoryLru
from .fg_cache_keys import fg_response_frontier_bundle_cache_key, response_axes
from .fg_cache_patterns import (
    intern_surface_row_words,
    surface_head_coeffs,
    surface_head_greats,
    unpack_surface_patterns,
)
from .fg_cache_serde import pack_frontiers
from .fg_cache_store import (
    FG_RESPONSE_FRONTIER_CACHE,
    bundle_file_holds,
    load_payload,
    prefetch_compatible_bundle_bytes,
    read_compatible_bundle,
    save_payload,
)
from .fg_cache_types import (
    FgResponseFrontierCachePayload,
    FgResponseFrontierScoringBundle,
    all_response_stat_keys,
)
from .producer_batch import build_frontiers, song_arrays
from .producer_kernels import HEAD_DOM_B, HEAD_DOM_C, HEAD_DOM_F
from gear_optimizer.domain.frontier_types import SurfacePool


def _bundle_bytes(bundle: FgResponseFrontierScoringBundle) -> int:
    pool = bundle.pool
    return sum(array.nbytes for array in (
        bundle.frontier_idx_by_stat, bundle.raw_fill_by_ff, bundle.non_fever_base_by_ff, bundle.real_time_by_ft,
        pool.frontier_offsets, pool.frontier_lengths, pool.pattern_ids, pool.pattern_words, pool.counts,
        pool.head_coeffs, pool.head_greats,
    ))


_scoring_bundle_memory = MemoryLru[FgResponseFrontierScoringBundle](64 << 20, _bundle_bytes)
_response_bundle_build_slot = threading.Lock()
_fg_io_prefetch_pool: ThreadPoolExecutor | None = None
_fg_io_prefetch_lock = threading.Lock()


def _fg_prefetch_executor() -> ThreadPoolExecutor:
    global _fg_io_prefetch_pool
    with _fg_io_prefetch_lock:
        if _fg_io_prefetch_pool is None:
            _fg_io_prefetch_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fg-io-prefetch")
        return _fg_io_prefetch_pool


def prefetch_response_frontier_bundle(bundle_key: tuple) -> Future[bytes | None] | None:
    """Only the process running search needs to preload the scoring bundle."""
    if frontier_cache_is_ephemeral() or bundle_key in _scoring_bundle_memory:
        return None
    return _fg_prefetch_executor().submit(prefetch_compatible_bundle_bytes, bundle_key)


def scoring_bundle_from_payload(
    cache_key: tuple, payload: FgResponseFrontierCachePayload
) -> FgResponseFrontierScoringBundle:
    """Convert a freshly built payload directly to a scoring bundle in memory (skips .npz deflate/write/read/inflate)."""
    frontiers = payload.frontiers
    frontier_id_by_object = {id(frontier): idx for idx, frontier in enumerate(frontiers)}
    frontier_idx_by_stat = np.full((MAX_STAT + 1, MAX_STAT + 1), -1, dtype=np.int32)
    for (ft, ff), frontier in payload.frontier_by_key.items():
        frontier_idx_by_stat[ft, ff] = frontier_id_by_object[id(frontier)]
    packed = pack_frontiers(frontiers)
    head_len = min(payload.total_notes, 100)
    rows, pattern_words = intern_surface_row_words(packed["first_surface_pool"])
    head_coeffs = surface_head_coeffs(pattern_words, head_len=head_len)
    pattern_ids = np.ascontiguousarray(rows[:, 0], dtype=np.int32)
    counts = np.ascontiguousarray(rows[:, 1:4], dtype=np.int32)
    return FgResponseFrontierScoringBundle(
        cache_key=cache_key,
        frontier_idx_by_stat=frontier_idx_by_stat,
        raw_fill_by_ff=np.asarray(payload.raw_fill_by_ff, dtype=np.float64),
        non_fever_base_by_ff=np.asarray(payload.non_fever_base_by_ff, dtype=np.int32),
        real_time_by_ft=np.asarray(payload.real_time_by_ft, dtype=np.float64),
        pool=SurfacePool(
            frontier_offsets=packed["first_offsets"],
            frontier_lengths=packed["first_counts"],
            pattern_ids=pattern_ids,
            pattern_words=pattern_words,
            counts=counts,
            head_coeffs=head_coeffs,
            head_greats=surface_head_greats(pattern_words),
        ),
        total_notes=int(payload.total_notes),
        long_notes=int(payload.long_notes),
        use_forced_great_timing=bool(payload.use_forced_great_timing),
    )


def release_fg_response_song_memory(bundle_key: tuple) -> None:
    """Release the decoded arrays as soon as scoring finishes."""
    _scoring_bundle_memory.pop(bundle_key)


def _missing_payload_keys(payload: FgResponseFrontierCachePayload | None, keys: np.ndarray) -> np.ndarray:
    """The rows of `keys` the payload holds no surfaces for."""
    if payload is None:
        return keys
    held = payload.frontier_by_key
    missing = [key for key in keys.tolist() if not (tuple(key) in held and held[tuple(key)].first_frontier)]
    return np.asarray(missing, dtype=np.int32).reshape(-1, 2)


def _assert_head_dominance_box_covers(curves: StatCurves) -> None:
    """Fail loud if a gear rebalance pushes a curve outside the lossless cone filters' box (HEAD_DOM_B/C/F): their proof
    holds ONLY while the box is a superset of the realizable values, so a stale box must never silently under-cover. Reads
    the float32 curves the solve uses."""
    for name, (low, high) in (
        ("Perfect Points", HEAD_DOM_B), ("Combo Multiplier", HEAD_DOM_C), ("Fever Multiplier", HEAD_DOM_F),
    ):
        curve = np.asarray(curves.f32[name], dtype=np.float64)
        if not (low <= float(curve.min()) and float(curve.max()) <= high):
            raise ValueError(
                f"FG cone-filter box {name} ({low}, {high}) no longer covers the gear's [{float(curve.min()):.4f}, "
                f"{float(curve.max()):.4f}]: update HEAD_DOM_* in producer_kernels.py"
            )


def _build_response_frontier_cache_payload(
    song: TimedSong,
    curves: StatCurves,
    stat_keys: np.ndarray,
) -> FgResponseFrontierCachePayload:
    """The frontiers of `stat_keys` (sorted), one per distinct fever geometry, in ONE batch call: the batch entry owns
    region-core-table admission and reduction, and every song-invariant input is built exactly once per song."""
    _assert_head_dominance_box_covers(curves)
    song_inputs, raw_fill_by_ff, non_fever_base_by_ff, real_time_by_ft = response_axes(song, curves)
    search_times = real_time_by_ft - song_inputs.margin_seconds
    geometry_of = {
        (ft_stat, ff_stat): (float(raw_fill_by_ff[ff_stat]), int(non_fever_base_by_ff[ff_stat]), float(search_times[ft_stat]))
        for ft_stat, ff_stat in stat_keys.tolist()
    }
    geometries = tuple(dict.fromkeys(geometry_of.values()))
    built = build_frontiers(
        song_arrays(
            song_inputs.timestamps, song_inputs.perfect_candidates, song_inputs.great_candidates,
            song_inputs.perfect_floor, song_inputs.great_floor, song_inputs.late_great_floor,
            song_inputs.exit_ceiling, song_inputs.lanes,
        ),
        geometries,
        bool(song_inputs.use_forced_great_timing),
    )
    if not all(frontier.first_frontier for frontier in built):
        raise ValueError("FG response frontier cache requires first-frontier surfaces")
    frontier_of = dict(zip(geometries, built, strict=True))
    return FgResponseFrontierCachePayload(
        frontier_by_key={key: frontier_of[geometry] for key, geometry in geometry_of.items()},
        raw_fill_by_ff=raw_fill_by_ff,
        non_fever_base_by_ff=non_fever_base_by_ff,
        real_time_by_ft=real_time_by_ft,
        total_notes=int(song_inputs.total_notes),
        long_notes=int(song_inputs.long_notes),
        use_forced_great_timing=bool(song_inputs.use_forced_great_timing),
    )


def scoring_bundle(
    cache_key: tuple, arrays: dict[str, np.ndarray], *, consume: bool = False
) -> FgResponseFrontierScoringBundle:
    """A bundle file's arrays (fg_cache_store.read_bundle) as a scoring bundle over every stat key it holds.

    By default ``arrays`` is left intact so callers may inspect or re-convert it. Internal loaders that own a freshly
    read dictionary pass ``consume=True`` to drop transient ``surface_patterns`` / ``surface_rows`` buffers while
    unpacking and keep peak RSS down on large charts.
    """
    stat_key_rows = arrays["stat_keys"].astype(np.int32).reshape((-1, 2))
    frontier_idx_by_stat = np.full((MAX_STAT + 1, MAX_STAT + 1), -1, dtype=np.int32)
    frontier_idx_by_stat[stat_key_rows[:, 0], stat_key_rows[:, 1]] = arrays["frontier_ids"]
    total_notes = int(arrays["total_notes"])
    if int(arrays["first_surface_head_len"]) != min(total_notes, 100):
        raise ValueError("FG response frontier scoring bundle has invalid surface head coefficient metadata")
    patterns = arrays.pop("surface_patterns") if consume else arrays["surface_patterns"]
    pattern_count = patterns.shape[1]
    pattern_words, head_coeffs = unpack_surface_patterns(patterns.T)
    del patterns
    rows = arrays.pop("surface_rows") if consume else arrays["surface_rows"]
    if rows.shape[1] and not (0 <= int(rows[0].min()) <= int(rows[0].max()) < pattern_count):
        raise ValueError("FG response surface row references an invalid head-pattern ID")
    counts = np.ascontiguousarray(rows[1:4].T, dtype=np.int32)
    pattern_ids = rows[0].astype(np.int32)
    del rows
    return FgResponseFrontierScoringBundle(
        cache_key=cache_key,
        frontier_idx_by_stat=frontier_idx_by_stat,
        raw_fill_by_ff=arrays["raw_fill_by_ff"],
        non_fever_base_by_ff=arrays["non_fever_base_by_ff"],
        real_time_by_ft=arrays["real_time_by_ft"],
        pool=SurfacePool(
            frontier_offsets=arrays["first_offsets"],
            frontier_lengths=arrays["first_counts"],
            pattern_ids=pattern_ids,
            pattern_words=pattern_words,
            counts=counts,
            head_coeffs=head_coeffs,
            head_greats=surface_head_greats(pattern_words),
        ),
        total_notes=total_notes,
        long_notes=int(arrays["long_notes"]),
        use_forced_great_timing=bool(arrays["use_forced_great_timing"]),
    )


def _missing_stat_keys(bundle: FgResponseFrontierScoringBundle, keys: np.ndarray) -> np.ndarray:
    """The rows of `keys` the bundle does not hold."""
    return keys[bundle.frontier_idx_by_stat[keys[:, 0], keys[:, 1]] < 0]


def load_response_frontier_scoring_bundle(
    song: TimedSong,
    curves: StatCurves,
    *,
    stat_keys: np.ndarray | None = None,
    bundle_key: tuple | None = None,
) -> FgResponseFrontierScoringBundle:
    """The song's scoring bundle (its whole file) holding `stat_keys`, an (n, 2) array (default: every FT/FF key). A
    bundle held in memory that lacks some is read again: another process may have extended the file."""
    keys = all_response_stat_keys() if stat_keys is None else stat_keys
    if bundle_key is None:
        bundle_key = fg_response_frontier_bundle_cache_key(song, curves)
    ephemeral_store = ephemeral_fg_store()
    if ephemeral_store is not None:
        cached = ephemeral_store.get(bundle_key)
        if cached is None or len(_missing_stat_keys(cached, keys)):
            payload = _build_response_frontier_cache_payload(song, curves, all_response_stat_keys())
            cached = scoring_bundle_from_payload(bundle_key, payload)
            ephemeral_store[bundle_key] = cached
        return cached
    cached = _scoring_bundle_memory.get(bundle_key)
    if cached is not None and not len(_missing_stat_keys(cached, keys)):
        return cached
    arrays = read_compatible_bundle(bundle_key)
    if arrays is None:
        raise ValueError(
            "FG response frontier scoring bundle is missing. Startup cache prebuild must build "
            "the candidate-independent all-FT/FF bundle before runtime scoring."
        )
    bundle = scoring_bundle(bundle_key, arrays, consume=True)
    del arrays
    missing = _missing_stat_keys(bundle, keys)
    if len(missing):
        raise ValueError(
            "FG response frontier scoring bundle does not cover requested stat keys. "
            "Startup cache prebuild must build the candidate-independent all-FT/FF bundle before runtime scoring: "
            f"{missing[:5].tolist()!r}"
        )
    _scoring_bundle_memory.put(bundle_key, bundle)
    return bundle


def ensure_response_frontier_cache_for_song(
    song: TimedSong,
    curves: StatCurves,
    *,
    stat_keys: np.ndarray | None = None,
) -> tuple[str, float, Path]:
    """Make sure the song's bundle file holds `stat_keys`, a sorted (n, 2) array (default: every FT/FF key); returns
    (cache source, build ms, bundle file). The bundle is keyed by the song's timing, so a chart-only (non-precise) song
    has its own, distinct from the precise one.

    A hit costs a metadata probe. A miss extends the file with disk as the authoritative base, while one cross-process
    owner holds the read-merge-publish transaction (another process may have published a larger bundle meanwhile)."""
    keys = all_response_stat_keys() if stat_keys is None else stat_keys
    bundle_key = fg_response_frontier_bundle_cache_key(song, curves)
    serving_path = FG_RESPONSE_FRONTIER_CACHE.serving_path(bundle_key)
    if bundle_file_holds(serving_path, keys):
        return "disk", 0.0, serving_path
    started = time.perf_counter()
    source = "disk"
    bundle_path = FG_RESPONSE_FRONTIER_CACHE.file_path(bundle_key)
    with _response_bundle_build_slot, exclusive_file_lock(_bundle_lock_path(bundle_path)):
        bundle = load_payload(bundle_key)
        missing = _missing_payload_keys(bundle, keys)
        if len(missing):
            update = _build_response_frontier_cache_payload(song, curves, missing)
            if bundle is not None:  # disk is the base: what it holds stays, the new keys join
                update = dataclasses.replace(update, frontier_by_key={**bundle.frontier_by_key, **update.frontier_by_key})
            save_payload(bundle_key, update)
            _scoring_bundle_memory.pop(bundle_key)
            source = "built"
    return source, (time.perf_counter() - started) * 1000.0, FG_RESPONSE_FRONTIER_CACHE.serving_path(bundle_key)


def scoring_bundle_covering(song: TimedSong, curves: StatCurves, stat_keys: np.ndarray) -> FgResponseFrontierScoringBundle:
    """The song's scoring bundle holding `stat_keys`, the cells a file lacks built first."""
    cached = _scoring_bundle_memory.get(fg_response_frontier_bundle_cache_key(song, curves))
    if cached is not None and not len(_missing_stat_keys(cached, stat_keys)):
        return cached
    ensure_response_frontier_cache_for_song(song, curves, stat_keys=stat_keys)
    return load_response_frontier_scoring_bundle(song, curves, stat_keys=stat_keys)

def _bundle_lock_path(bundle_path):
    return bundle_path.parent / ".bundle_locks" / f"stripe_{bundle_path.stem[:2]}.lock"
