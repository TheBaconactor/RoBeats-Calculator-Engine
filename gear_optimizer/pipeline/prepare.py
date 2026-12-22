"""A queue task prepared into a NativeSong: its item pools, registry, timeline frontier payload and GPU inputs (cached
per song colors and catalog). The FG scoring bundle loads during the Base search (pipeline.solve.run_exact_search)."""

from __future__ import annotations

import hashlib
import threading
from gear_optimizer.gamedata import GEAR_SLOTS
from collections import OrderedDict

import numpy as np

from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.domain.jobs import SongTask
from gear_optimizer.frontier.cache_scope import frontier_cache_is_ephemeral
from gear_optimizer.frontier.fg_cache import prefetch_response_frontier_bundle
from gear_optimizer.frontier.fg_cache_keys import fg_response_frontier_bundle_cache_key
from gear_optimizer.pipeline.pools import gears_digest_bytes
from gear_optimizer.pipeline.song import (
    NativeSong,
    NativeSongConfig,
    NativeSongGPUInputs,
    NativeSongRuntimeState,
)
from gear_optimizer.solver.base_stats import build_stats_array
from gear_optimizer.solver.ftff_combos import FtffShortlist, ftff_shortlist, reachable_ftff_keys
from gear_optimizer.solver.loadout_selection import effective_tables
from gear_optimizer.solver.item_registry import ItemRegistry
from gear_optimizer.solver.song_preparation import build_prepared_song_core

# Per pool key (_pool_registry): the item registry, its GPU arrays, the FG effective-loadout tables, and the reachable
# pre-gem (FT, FF) keys. Bounded: a long-lived worker adds one key per custom pool; the least recently used goes first.
_CACHE_LOCK = threading.Lock()
_PREP_CACHE_MAX = 32
_PREP_CACHE: "OrderedDict[tuple, tuple[ItemRegistry, dict, tuple[np.ndarray, np.ndarray], np.ndarray]]" = OrderedDict()
_SHORTLIST_CACHE: "OrderedDict[tuple, FtffShortlist]" = OrderedDict()


def _catalog_digest(gears_digest: bytes, song_minis) -> str:
    """The items a song's pools are built from: a request's own catalog (a custom pool) or in-place mapping changes
    must never reuse the cached pools of another catalog."""
    parts = []
    for mini in sorted(song_minis, key=lambda m: m.name):
        g = mini.stats.get
        stats_tuple = (
            g("Perfect Points", 0), g("Combo Multiplier", 0), g("Fever Multiplier", 0),
            g("Fever Fill Rate", 0), g("Fever Time", 0),
            g("Chill", 0), g("Flow", 0), g("Rush", 0), g("Beat", 0), g("Vibe", 0),
        )
        parts.append(f"{mini.name}\0{int(bool(mini.targets_song))}\0{stats_tuple}\n")
    digest = hashlib.blake2b(gears_digest, digest_size=16)
    digest.update("".join(parts).encode())
    return digest.hexdigest()


def _pool_registry(gears, song_minis, primary: str, secondary: str, base_fixed_stats: np.ndarray):
    """The song's item registry, GPU arrays, effective-loadout tables (gear name rank, mini signature id),
    reachable pre-gem (FT, FF) keys, and content-derived pool key."""
    from gear_optimizer.pipeline.pools import initialize_pools

    targeting_minis = tuple(sorted(mini.name for mini in song_minis if mini.targets_song))
    fixed_key = tuple(int(x) for x in base_fixed_stats.ravel())
    gears_digest = gears_digest_bytes(gears)
    pool_key = (primary, secondary, GEAR_SLOTS, targeting_minis, fixed_key, _catalog_digest(gears_digest, song_minis))
    with _CACHE_LOCK:
        if pool_key in _PREP_CACHE:
            _PREP_CACHE.move_to_end(pool_key)
            return *_PREP_CACHE[pool_key], pool_key
    gear_pool, mini_pool = initialize_pools(
        gears, song_minis, primary, list(GEAR_SLOTS), s_color=secondary, gears_digest=gears_digest
    )
    registry = ItemRegistry(gear_pool, mini_pool, list(GEAR_SLOTS))
    gpu_data = registry.to_gpu_arrays()
    prepared = (
        registry, gpu_data, effective_tables(registry, primary, secondary),
        reachable_ftff_keys(gpu_data["item_stats"], gpu_data["slot_start"], gpu_data["slot_count"], base_fixed_stats),
    )
    with _CACHE_LOCK:
        _PREP_CACHE[pool_key] = prepared
        if len(_PREP_CACHE) > _PREP_CACHE_MAX:
            _PREP_CACHE.popitem(last=False)
    return *prepared, pool_key


def prepare_native_song(task: SongTask, *, prefetch_fg: bool = True) -> NativeSong:
    """Prepare the song's item pools, FT/FF shortlist, and timeline frontier off the GPU owner thread."""
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload

    context = task.context
    core = build_prepared_song_core(
        fp=task.file_path, found_song_name=task.song_name, mode=task.mode, minis=context.minis, chart=task.chart
    )
    timed_song = core.song
    fg_bundle_key = fg_response_frontier_bundle_cache_key(timed_song, context.curves)
    fg_prefetch = prefetch_response_frontier_bundle(fg_bundle_key) if prefetch_fg else None
    primary, secondary = timed_song.chart.primary, timed_song.chart.secondary
    base_fixed_stats = np.asarray(build_stats_array(core.fixed_stats), dtype=np.int32)
    registry, gpu_data, (fg_gear_name_rank, fg_mini_sig_id), reach, pool_key = _pool_registry(
        context.gears, core.minis, primary, secondary, base_fixed_stats
    )
    color_flags = build_color_flags(primary, secondary, primary)
    # The timeline frontier payload is hydrated here (host side, no Taichi), so the GPU owner's upload during the Base search hits
    # memory; a payload the startup cache lacks is built and persisted here, off the owner.
    frontier_load = build_or_load_timeline_frontier_payload(timed_song, context.curves)
    payload = frontier_load.payload
    ephemeral = frontier_cache_is_ephemeral()
    shortlist_key = (frontier_load.cache_key, tuple(sorted(color_flags.items())), pool_key)
    with _CACHE_LOCK:
        shortlist = None if ephemeral else _SHORTLIST_CACHE.get(shortlist_key)
        if shortlist is not None:
            _SHORTLIST_CACHE.move_to_end(shortlist_key)
    if shortlist is None:
        shortlist = ftff_shortlist(payload, reach=reach, color_flags=color_flags)
        if not ephemeral:
            with _CACHE_LOCK:
                _SHORTLIST_CACHE[shortlist_key] = shortlist
                if len(_SHORTLIST_CACHE) > _PREP_CACHE_MAX:
                    _SHORTLIST_CACHE.popitem(last=False)
    song = NativeSong(
        config=NativeSongConfig(
            song_name=task.song_name,
            task_key=task.label,
            db_key=task.song_name.strip(),
        ),
        gpu_inputs=NativeSongGPUInputs(
            timed_song=timed_song,
            curves=context.curves,
            color_flags=color_flags,
            item_stats=gpu_data["item_stats"],
            slot_start=gpu_data["slot_start"],
            slot_count=gpu_data["slot_count"],
            base_fixed_stats_arr=base_fixed_stats,
            ftff_shortlist=shortlist,
            minis_by_name={mini.name: mini for mini in core.minis},
            meta_primary_color=primary,
            meta_secondary_color=secondary,
            registry=registry,
            fg_gear_name_rank=fg_gear_name_rank,
            fg_mini_sig_id=fg_mini_sig_id,
        ),
        runtime=NativeSongRuntimeState(),
    )
    song.runtime.fg.fg_bundle_key = fg_bundle_key
    song.runtime.fg.fg_prefetch_future = fg_prefetch
    return song
