"""A song being solved: its configuration, its GPU inputs, and the state each stage leaves on it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from gear_optimizer.gamedata import SongMini
from gear_optimizer.solver.search_inputs import SearchInputs
from gear_optimizer.solver.item_registry import ItemRegistry


@dataclass
class NativeSongConfig:
    song_name: str = ""
    db_key: str = ""


@dataclass(kw_only=True)
class NativeSongGPUInputs(SearchInputs):
    meta_primary_color: str
    meta_secondary_color: str
    fg_gear_name_rank: np.ndarray
    fg_mini_sig_id: np.ndarray
    minis_by_name: dict[str, SongMini]
    registry: ItemRegistry


@dataclass
class NativeSongFGState:
    # The song's FG scoring bundle (pipeline.fg.prepare_fg_static), released once its FG results are materialized.
    fg_response_scoring_bundle: Any | None = None
    # Cached FG bundle key derived once in prepare_native_song (avoids re-hashing 6 note arrays on load).
    fg_bundle_key: tuple | None = None
    # Optional background Future reading the raw compressed .npz bytes into the memory LRU during preparation and Base search.
    fg_prefetch_future: Any | None = None


@dataclass
class NativeSongRuntimeState:
    fg: NativeSongFGState = field(default_factory=NativeSongFGState)


# eq=False (identity equality and hash): a generated value __eq__ would compare NativeSongGPUInputs' numpy fields
# (ambiguous truth) and recurse into the deep repr. No code compares songs by value.
@dataclass(eq=False)
class NativeSong:
    config: NativeSongConfig
    gpu_inputs: NativeSongGPUInputs
    runtime: NativeSongRuntimeState
