"""A song being solved: its configuration, its GPU inputs, and the state each stage leaves on it."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from gear_optimizer.gamedata import SongMini
from gear_optimizer.solver.search_inputs import SearchInputs
from gear_optimizer.solver.item_registry import ItemRegistry
from gear_optimizer.domain.timing_envelope import TimedSong


@dataclass
class NativeSongConfig:
    song_name: str = ""
    task_key: str = ""
    db_key: str = ""


@dataclass
class RankedInputs(SearchInputs):
    meta_primary_color: str = ""
    fg_gear_name_rank: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int32))
    fg_mini_sig_id: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int32))


@dataclass
class NativeSongGPUInputs(RankedInputs):
    # The song's minis by name (Mini Ascension applied).
    minis_by_name: dict[str, SongMini] = field(default_factory=dict)
    meta_secondary_color: str = ""
    registry: ItemRegistry = field(default=None)  # type: ignore[assignment]

    def as_search_inputs(self) -> RankedInputs:
        """Compact search inputs without host item registries or cached FG envelopes."""
        timed = self.timed_song
        slim_timed = TimedSong(
            chart=timed.chart,
            mode=timed.mode,
            baseline_hash=timed.baseline_hash,
            hit_timestamps=timed.hit_timestamps,
            perfect_candidates=timed.perfect_candidates,
            perfect_floor=timed.perfect_floor,
            great_floor=timed.great_floor,
            great_candidates=timed.great_candidates,
            late_great_floor=timed.late_great_floor,
            exit_ceiling=timed.exit_ceiling,
        )
        slim_timed.__dict__["timeline_key"] = timed.timeline_key
        return RankedInputs(
            meta_primary_color=self.meta_primary_color,
            fg_gear_name_rank=self.fg_gear_name_rank,
            fg_mini_sig_id=self.fg_mini_sig_id,
            timed_song=slim_timed,
            curves=self.curves,
            color_flags=self.color_flags,
            item_stats=self.item_stats,
            slot_start=self.slot_start,
            slot_count=self.slot_count,
            base_fixed_stats_arr=self.base_fixed_stats_arr,
            ftff_shortlist=self.ftff_shortlist,
            pool_token=self.pool_token,
            shortlist_token=self.shortlist_token,
            cached_dual=self.cached_dual,
        )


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


@dataclass
class SearchSong:
    """Only state the GPU process needs during a lease. The CPU worker retains the registry."""
    gpu_inputs: RankedInputs
    runtime: NativeSongRuntimeState = field(default_factory=NativeSongRuntimeState)
