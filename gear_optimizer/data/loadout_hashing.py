"""Centralized loadout hashing utilities.

All loadout hash computation lives here so callers share one implementation
instead of maintaining duplicate MD5 logic across packages.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from gear_optimizer.gamedata import Mini, SongMini


def loadout_hash_from_sig_strings(gear_names, mini_sig_strings) -> str:
    """MD5 effective loadout hash from non-empty gear names and pre-formatted mini signature strings."""
    g = sorted(n for n in (gear_names or ()) if n)
    m = sorted(mini_sig_strings or ())
    return hashlib.md5(f"GEAR:{'|'.join(g)}::MINIS:{'|'.join(m)}".encode("utf-8")).hexdigest()


def compact_mini_names(mini_items) -> list[str]:
    """Minis given as items, names or variant groups (first name of a group), as names; a name written as a
    JSON-ish list string ("['A', 'B']") counts as its first element."""

    def first_name(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (Mini, SongMini)):
            return value.name
        if isinstance(value, (list, tuple)):
            for item in value:
                name = first_name(item)
                if name:
                    return name
            return ""
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("[") and text.endswith("]"):
                match = re.search(r"[\"']([^\"']+)[\"']", text)
                if match:
                    return match.group(1).strip()
            return text
        return str(value).strip()

    return [name for name in (first_name(m) for m in mini_items or []) if name]
