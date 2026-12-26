"""Typed host/device operations for the exact search. Surfaces can stay GPU-resident across cut rounds."""

from dataclasses import dataclass
import itertools

import numpy as np

from gear_optimizer.domain.frontier_types import TimelineFrontierGridPayload
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from .ftff_combos import FtffShortlist
from .gem_search import GemWinner

# Shared dimensions of the host buffers and the compiled device fields.
MAX_GENOMES = 7040
FG_MAX_BATCH = 4096
# Prices with and without the element gem, then a cut per multiplier or timing axis.
# Pincer also covers four signed gem boundaries. Each active vertex can add one cut.
BASE_INITIAL_VERTICES = 2 + 4
VORONOI_PINCER_K = 12  # shared width of the CPU and GPU swap-cost tables
MAX_VORONOI_VERTICES = 2 * (BASE_INITIAL_VERTICES + 4)
VORONOI_SUB_SIDE = 8
VORONOI_SUB_BINS = VORONOI_SUB_SIDE**2
VORONOI_SLACK_SCALE = 1000.0
SLACK_UNIT = 1 / VORONOI_SLACK_SCALE
INACTIVE_SLACK = -1.0e18

FusedBatch = tuple[np.ndarray, np.ndarray, list[tuple[int, tuple[int, ...], GemWinner]]]
Box = tuple[int, int, int, int]
Surfaces = tuple[np.ndarray, np.ndarray, np.ndarray]

_SURFACE_IDS = itertools.count(1)


def next_surface_id() -> int:
    """Return a monotonically increasing non-zero surface handle for GPU-resident surface reuse."""
    return next(_SURFACE_IDS)


@dataclass(frozen=True, slots=True)
class PincerDual:
    lams: np.ndarray
    mus: np.ndarray
    element_caps: np.ndarray
    free_caps: np.ndarray
    element_cost: np.ndarray
    free_cost: np.ndarray


@dataclass(frozen=True, slots=True)
class PincerScanRequest:
    key: tuple
    payload: TimelineFrontierGridPayload | None
    surfaces: Surfaces | None
    dual: PincerDual
    box: Box
    threshold: float
    c_pp: float
    margin: float
    min_ft: int
    min_ff: int
    w_ov_m_ff: float
    w_ov_m_ft: float
    do_sub: bool
    want_alive: bool
    stride: int
    do_timing: bool
    row_spans: np.ndarray | None = None
    surface_id: int = 0
    next_surface_id: int = 0
    gpu_spans_mode: int = 0
    n_surfaces: int = 0


@dataclass(frozen=True, slots=True)
class PincerScanResult:
    slacks: np.ndarray
    witnesses: np.ndarray
    pre: np.ndarray
    caps: np.ndarray
    limits: np.ndarray
    minima: np.ndarray
    box: Box
    alive: np.ndarray | None
    subboxes: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None


@dataclass(frozen=True, slots=True)
class FgExtractRequest:
    bundle: FgResponseFrontierScoringBundle | None
    key: tuple
    payload: TimelineFrontierGridPayload | None
    shortlist: FtffShortlist | None
    notes: tuple[int, int]
    cmfm: Box
    ftff: Box
    dual: tuple[np.ndarray, np.ndarray]
    threshold: float
    c_pp: float
    shortlist_token: tuple | None = None
    surface_id: int = 0
