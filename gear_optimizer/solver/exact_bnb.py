"""Search contracts, bounds and callbacks for exact Base and Force Greats."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from .exact_dual import DualPool
from .loadout_selection import LoadoutSelection
from .search_contracts import Box, FgExtractRequest, PincerScanRequest, PincerScanResult

_MIN_CUT_GAIN = 0.05
_SUB_SIDE = 8
_SUB_BINS = _SUB_SIDE * _SUB_SIDE
_MAX_VERTICES = 32
_PROBE_CHUNK = 8_192
_FG_STREAM_CHUNK = 16_384
_FG_SEED_CHUNK = 2_048
_WIDE_SLACK = 150.0
_MAX_SPLIT_DEPTH = 4
_NO_TIMING = np.empty((0, 0, 5), dtype=np.int16)

BatchEvaluator = Callable[[np.ndarray, int, Callable[[], None] | None], tuple[np.ndarray, np.ndarray]]
FgBatchEvaluator = Callable[[np.ndarray, np.ndarray | None], dict[tuple[int, ...], Any]]
SeedPolishEvaluator = Callable[[np.ndarray, Callable[[], None] | None], tuple[np.ndarray, np.ndarray, np.ndarray]]
VoronoiScanner = Callable[
    [
        tuple[np.ndarray, np.ndarray],
        np.ndarray,
        tuple[np.ndarray, np.ndarray],
        tuple[int, int, int, int],
        tuple[float, bool],
    ],
    tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int], tuple[np.ndarray, np.ndarray, np.ndarray] | None],
]
PincerScanner = Callable[[PincerScanRequest], PincerScanResult]
FgPincerExtractor = Callable[[FgExtractRequest], tuple[np.ndarray, np.ndarray, np.ndarray, Box]]
FusedEvaluator = Callable[[np.ndarray, int], tuple[np.ndarray, np.ndarray, dict]]


def great_cost(perfect_points: float) -> float:
    """Per-Great loss in the relaxed Force Greats score bound, before note rounding."""
    return (2.0 / 3.0) * float(perfect_points) - 150.0


@dataclass(frozen=True, slots=True)
class ExactCallbacks:
    """GPU device callbacks supplied by pipeline.solve."""

    seed_and_polish: SeedPolishEvaluator
    voronoi_scan: VoronoiScanner


@dataclass(frozen=True, slots=True)
class DualState:
    """Song-level priced space and equivalence tables shared from Base to FG."""

    space: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]
    orig_ids: np.ndarray
    signed: DualPool
    gear_rank: np.ndarray
    mini_sig: np.ndarray
    min_s: np.ndarray
    max_s: np.ndarray
    max_pre_pp: int
    init_values: np.ndarray
    init_prices: np.ndarray
    seed_pool: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None


@dataclass(frozen=True, slots=True)
class ExactBaseSolve:
    """Result of the exact capless Voronoi Branch-and-Cut Base search."""

    selection: LoadoutSelection
    dual: DualState
    survivors_evaluated: int


@dataclass(frozen=True, slots=True)
class ExactFgSolve:
    """Result of the exact capless FG Pincer Branch-and-Cut search (`FG > Base`)."""

    fg_rows: dict[tuple[int, ...], Any]
    outside_loadouts: tuple[np.ndarray, np.ndarray, np.ndarray]
    unsearched_score: int = 0
    refill: Callable[[], ExactFgSolve] | None = None
    search_state: Any = None


@dataclass(frozen=True, slots=True)
class SearchBackend:
    """Typed bundle of GPU/search operations shared across local and remote worker backends."""

    seed_and_polish: SeedPolishEvaluator
    evaluate_batch: BatchEvaluator
    voronoi_scan: VoronoiScanner
    pincer_scan: PincerScanner
    extract_fg: FgPincerExtractor
    evaluate_fg: FgBatchEvaluator
    evaluate_bulk: FusedEvaluator

    @property
    def base_callbacks(self) -> ExactCallbacks:
        return ExactCallbacks(seed_and_polish=self.seed_and_polish, voronoi_scan=self.voronoi_scan)

    def fg_context(self, dual: DualState) -> FgSearchContext:
        return FgSearchContext(
            dual=dual,
            pincer_scan=self.pincer_scan,
            extract_fg=self.extract_fg,
            evaluate_batch=self.evaluate_batch,
            evaluate_fg=self.evaluate_fg,
            evaluate_bulk=self.evaluate_bulk,
        )


@dataclass(frozen=True, slots=True)
class FgSearchContext:
    dual: DualState
    pincer_scan: PincerScanner
    extract_fg: FgPincerExtractor
    evaluate_batch: BatchEvaluator
    evaluate_fg: FgBatchEvaluator
    evaluate_bulk: FusedEvaluator
