"""A song's item pools: the gear per slot and the minis that can matter for the song."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
import hashlib

from gear_optimizer.data.loadout_equivalence import effective_mini_signature
from gear_optimizer.gamedata import Gear, SongMini, song_secondary


def prune_mini_pool_lossless_for_song(mini_list, primary_color, secondary_color=""):
    """Keep at most three witnesses of one song-context effective mini signature: three slots can use no more."""
    rows = []
    multiplicities = {}
    for row in mini_list or []:
        sig = effective_mini_signature(row.stats, primary_color, secondary_color, primary_color)
        seen = multiplicities.get(sig, 0)
        if seen < 3:
            multiplicities[sig] = seen + 1
            rows.append(row)
    return rows


def gears_digest_bytes(gears: Mapping[str, Gear]) -> bytes:
    """Content digest of a gear catalog (keys, names, slots, Perfect Time, and stats)."""
    cache = getattr(gears, "_digest_cache", None)
    if cache is not None:
        cached = cache.get("gears_digest")
        if cached is not None:
            return cached
    parts = []
    for key in sorted(gears):
        gear = gears[key]
        g = gear.stats.get
        stats_tuple = (
            g("Perfect Points", 0), g("Combo Multiplier", 0), g("Fever Multiplier", 0),
            g("Fever Fill Rate", 0), g("Fever Time", 0),
            g("Chill", 0), g("Flow", 0), g("Rush", 0), g("Beat", 0), g("Vibe", 0),
        )
        parts.append(f"{key}\0{gear.name}\0{gear.slot}\0{gear.perfect_time}\0{stats_tuple}\n")
    digest = hashlib.blake2b("".join(parts).encode(), digest_size=16).digest()
    if cache is not None:
        cache["gears_digest"] = digest
    return digest


_CACHE_LOCK = threading.Lock()
_GEAR_POOL_MAX = 32
_GEAR_POOL_CACHE: OrderedDict[tuple[tuple[str, ...], bytes], dict[str, list[Gear]]] = OrderedDict()


def _get_gear_pool(gears: Mapping[str, Gear], slots, *, gears_digest: bytes | None = None) -> dict[str, list[Gear]]:
    slots_key = tuple(str(s) for s in slots)
    cache_key = (slots_key, gears_digest_bytes(gears) if gears_digest is None else gears_digest)
    with _CACHE_LOCK:
        cached = _GEAR_POOL_CACHE.get(cache_key)
        if cached is not None:
            _GEAR_POOL_CACHE.move_to_end(cache_key)
            return cached

    gear_pool: dict[str, list[Gear]] = {s: [] for s in slots_key}
    for gear in gears.values():
        if gear.slot in gear_pool:
            gear_pool[gear.slot].append(gear)

    with _CACHE_LOCK:
        _GEAR_POOL_CACHE[cache_key] = gear_pool
        if len(_GEAR_POOL_CACHE) > _GEAR_POOL_MAX:
            _GEAR_POOL_CACHE.popitem(last=False)
    return gear_pool


_MINI_COLOR_ORDER = ("Rush", "Flow", "Chill", "Beat", "Vibe")


def _mini_colors(mini: SongMini) -> tuple[str | None, str | None]:
    """A mini's two highest colors (ties keep _MINI_COLOR_ORDER; a zero color counts as none)."""
    ranked = sorted(((c, mini.stats[c]) for c in _MINI_COLOR_ORDER), key=lambda x: x[1], reverse=True)
    primary = ranked[0][0] if ranked[0][1] > 0 else None
    secondary = ranked[1][0] if ranked[1][1] > 0 else None
    return primary, secondary


def _mini_matches_song(mini: SongMini, song_primary: str, song_secondary: str) -> bool:
    """
    A mini joins the pool when its primary color is one of the song's colors, its secondary color is
    the song's primary, or it targets the song and has a song color.
    """
    if mini.targets_song:
        if song_primary and mini.stats.get(song_primary, 0) > 0:
            return True
        if song_secondary and mini.stats.get(song_secondary, 0) > 0:
            return True
    mini_primary, mini_secondary = _mini_colors(mini)
    if mini_primary == song_primary:
        return True
    if song_secondary and mini_primary == song_secondary:
        return True
    return mini_secondary == song_primary


def initialize_pools(
    gears: Mapping[str, Gear],
    minis: Sequence[SongMini],
    p_color: str,
    slots,
    s_color: str | None = None,
    *,
    gears_digest: bytes | None = None,
) -> tuple[dict[str, list[Gear]], list[SongMini]]:
    """The song's unpruned gear pool per slot and mini pool. Exact-output minis capped at three witnesses of
    one effective signature: a three-mini loadout can materialize every effective outcome they form."""
    secondary = song_secondary(p_color, s_color)
    mini_pool = [m for m in minis if _mini_matches_song(m, p_color, secondary)]
    mini_pool = prune_mini_pool_lossless_for_song(mini_pool, p_color, secondary)
    if len(mini_pool) < 3:
        raise ValueError("At least three eligible minis are required")
    return _get_gear_pool(gears, slots, gears_digest=gears_digest), mini_pool
