"""Song-specific mini signatures and display groups."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from ..gamedata import Mini, SongMini

def _pick_representatives(groups: list[list[str]], *, clean: bool = False) -> list[str]:
    reps: list[str] = []
    used: set[str] = set()
    group_counts: dict[tuple[str, ...], int] = {}
    for g0 in groups or ():
        if not g0:
            continue
        if clean:
            g = [s for x in g0 if x is not None and (s := (x.strip() if isinstance(x, str) else str(x).strip()))]
            if not g:
                continue
        else:
            g = g0
        key = tuple(g)
        seen = group_counts.get(key, 0)
        group_counts[key] = seen + 1
        preferred = g[seen % len(g)]
        choice = preferred if preferred not in used else next((n for n in g if n not in used), preferred)
        reps.append(choice)
        used.add(choice)
    return reps


def representative_mini_names(groups: list[list[str]]) -> list[str]:
    """
    Pick a deterministic representative name per group.

    When the same mini-variant group appears multiple times (e.g., two equipped minis
    that are song-context equivalent), prefer picking distinct names across slots
    when possible so downstream displays don't show duplicate minis.
    """
    return _pick_representatives(groups, clean=True)


def _normalized_groups(groups: list[list[str]]) -> list[list[str]]:
    """Each non-empty group as its sorted unique stripped names (empty names and groups dropped)."""
    normalized: list[list[str]] = []
    for g0 in groups or ():
        if not g0:
            continue
        g = [s for x in g0 if x is not None and (s := (x.strip() if isinstance(x, str) else str(x).strip()))]
        if g:
            normalized.append(sorted(set(g)))
    return normalized


def rotate_mini_groups_for_slot_display(groups: list[list[str]]) -> list[list[str]]:
    """
    Rotate mini variant groups so the representative for each slot becomes the first element.

    Minis are stored as "variant groups" per equipped slot, e.g. [["A","B"], ["A","B"], ["C"]], and
    consumers show `group[0]` as the slot's mini. When a variant group repeats across slots, the
    representatives rotate so the first elements are distinct when possible (A/B, A/B, C -> A/B, B/A, C).

    This preserves determinism while keeping the full variant set in each slot group.
    """
    normalized = _normalized_groups(groups)
    reps = _pick_representatives(normalized)
    return [[rep, *[n for n in g if n != rep]] if len(g) > 1 and rep in g else g for g, rep in zip(normalized, reps)]


def normalize_minis_groups_for_display(groups: list[list[str]]) -> list[list[str]]:
    """Normalize minis groups for frontend display.

    The DB can legitimately store repeated *variant groups* when multiple equipped
    minis are song-context equivalent. Example (two slots share the same signature):

        [["A", "B"], ["A", "B"], ["C"]]

    Semantically this means: two distinct slots, each of which could be A or B
    across equivalent loadouts. For display, showing "A / B" twice is confusing;
    it's clearer to show one concrete name per slot when duplicates occur:

        [["A"], ["B"], ["C"]]

    Rules:
    - If a variant group appears only once, keep it as-is (so true duo-name minis
      like "BlackY / Heavy Metal Starlet" remain a single displayed slot).
    - If a variant group appears multiple times and has multiple candidate names,
      expand each occurrence into a singleton using `representative_mini_names`.

    This is a display-layer transformation only; it does not change the underlying
    equivalence model.
    """
    normalized = _normalized_groups(groups)
    counts: Counter[tuple[str, ...]] = Counter(tuple(g) for g in normalized)
    reps = _pick_representatives(normalized)
    return [
        [rep] if counts[tuple(g)] > 1 and len(g) > 1 and rep else g
        for g, rep in zip(normalized, reps)
    ]


def effective_mini_signature(
    mini_stats: Mapping[str, int],
    primary_color: str,
    secondary_color: str,
    selected_color: str,
) -> tuple[Any, ...]:
    """
    Song-context effective signature for a single mini.

    Includes:
    - Core scoring stats: PP/CM/FM/FT/FF
    - Only elemental stats that can matter for this song context:
      primary, secondary, selected (duplicates allowed; caller may canonicalize)
    """
    get = mini_stats.get
    return (
        get("Perfect Points", 0),
        get("Combo Multiplier", 0),
        get("Fever Multiplier", 0),
        get("Fever Time", 0),
        get("Fever Fill Rate", 0),
        get(primary_color, 0) if primary_color else 0,
        get(secondary_color, 0) if secondary_color else 0,
        get(selected_color, 0) if selected_color else 0,
    )


def effective_mini_signature_for_name(
    mini_name: str,
    minis_by_name: Mapping[str, Mini | SongMini],
    primary_color: str,
    secondary_color: str,
    selected_color: str,
) -> tuple[Any, ...]:
    if not mini_name:
        return ("name", "")
    mini = minis_by_name.get(mini_name)
    if mini is None:
        # Unknown mini: do not over-merge.
        return ("name", mini_name)
    return effective_mini_signature(mini.stats, primary_color, secondary_color, selected_color)


def song_mini_identity_table(
    minis_by_name: Mapping[str, Mini | SongMini],
    primary_color: str,
    secondary_color: str,
    selected_color: str,
) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Per-song lookup from mini name -> (signature string for hashing/sorting, canonical sorted variant group)."""
    by_signature: dict[tuple[Any, ...], list[str]] = {}
    for name, mini in minis_by_name.items():
        sig = effective_mini_signature(mini.stats, primary_color, secondary_color, selected_color)
        by_signature.setdefault(sig, []).append(name)
    table = {}
    for sig, names in by_signature.items():
        entry = ("|".join(map(str, sig)), tuple(sorted({n.strip() for n in names if n.strip()})))
        for name in names:
            table[name] = entry
    return table
