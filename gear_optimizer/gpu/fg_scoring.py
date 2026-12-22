"""FG batch dispatch and winner decoding."""

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.domain.timing_envelope import TimedSong
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.rules import GEM_BUDGET
from gear_optimizer.solver.fg_scoring import unique_stats
from gear_optimizer.solver.gem_search import GemWinner, decoded_winners

from . import device
from .fg_eval import _fg_song_spec, fg_score_kernel
from .fg_upload import upload_fg_bundle
from .fields import FG_MAX_BATCH
from .scoring import gpu_color_flags

_NO_STATS = np.zeros((1, 7), dtype=np.int32)
_NO_FLOORS = np.zeros(1, dtype=np.int32)


def score_into(
    out: np.ndarray, budget: int, flags: dict[str, int], single_color: int, gpu_bufs: tuple[Any, Any, Any],
    *, stats: np.ndarray = _NO_STATS, floors: np.ndarray = _NO_FLOORS, min_floor: int | None = None, slot: int = 0,
) -> None:
    """A minimum floor selects the resident Base stats and combined 22-column output."""
    n = len(out)
    resident = min_floor is not None
    if n > FG_MAX_BATCH or out.shape != (n, 22 if resident else 8):
        raise ValueError(f"Invalid FG output shape {out.shape} for resident={resident}")
    if not resident and (
        stats is _NO_STATS or floors is _NO_FLOORS or stats.shape != (n, 7) or floors.shape != (n,)
    ):
        raise ValueError("FG needs seven stats and one floor per output row")
    fg_score_kernel(
        _fg_song_spec(n, budget, flags, single_color, slot=slot), gpu_color_flags(flags),
        stats, floors, *gpu_bufs, int(resident), min_floor or 0, out,
    )


def eval_fg_raw(
    uniq_stats: np.ndarray,
    uniq_floors: np.ndarray,
    flags_dict: dict[str, int],
    single_color: int,
    head_len: int,
    body_total: int,
    scoring_bundle: FgResponseFrontierScoringBundle | None,
    *,
    budget: int = GEM_BUDGET,
    slot: int = 0,
    abort_requested: Callable[[], bool],
) -> np.ndarray:
    """Execute only the GPU FG scoring kernel over already-deduped `(uniq_stats, uniq_floors)` on `slot`."""
    n_u = int(uniq_stats.shape[0])
    if n_u == 0:
        return np.empty((0, 8), dtype=np.int32)

    def run() -> np.ndarray:
        device.ensure_ready()
        if scoring_bundle is not None:
            gpu_bufs = upload_fg_bundle(scoring_bundle, head_len, body_total, slot=slot)
        else:
            from .fg_upload import fg_slot_buffers
            gpu_bufs = fg_slot_buffers(slot)
        rows = np.empty((n_u, 8), dtype=np.int32)
        for off in range(0, n_u, FG_MAX_BATCH):
            if abort_requested():
                raise RuntimeError("GpuExecutor aborted: before fg_score_chunk")
            chunk = slice(off, off + FG_MAX_BATCH)
            score_into(
                rows[chunk], budget, flags_dict, single_color, gpu_bufs,
                stats=uniq_stats[chunk], floors=uniq_floors[chunk], slot=slot,
            )
        return rows

    return device.with_vulkan_retry(run)


def eval_fg_batch(
    base_components: np.ndarray,
    song: TimedSong,
    selected_color: str,
    scoring_bundle: FgResponseFrontierScoringBundle,
    *,
    floors: np.ndarray | None = None,
    budget: int = GEM_BUDGET,
    slot: int = 0,
    abort_requested: Callable[[], bool],
) -> dict[tuple[int, ...], GemWinner]:
    """GPU exact FG gem scorer matching `solver.fg_scoring.score_fg_base_components` bit-for-bit."""
    arr = np.ascontiguousarray(base_components, dtype=np.int32)
    n = len(arr)
    if not n:
        return {}
    uniq_stats, required = unique_stats(arr, floors)
    if required is None:
        required = np.full(len(uniq_stats), -1, dtype=np.int32)
    uniq_floors = np.ascontiguousarray(required, dtype=np.int32)
    inputs = song.fg_inputs
    total_notes = int(inputs.total_notes)
    head_len, body_total = min(total_notes, 100), max(0, total_notes - 100)
    flags_dict = build_color_flags(inputs.primary_color, inputs.secondary_color, selected_color)
    single_color = int(inputs.primary_color == inputs.secondary_color)
    rows = eval_fg_raw(
        uniq_stats, uniq_floors, flags_dict, single_color, head_len, body_total, scoring_bundle,
        budget=budget, slot=slot, abort_requested=abort_requested,
    )
    return decode_winners(scoring_bundle, rows, uniq_stats, uniq_floors, budget)


def decode_winners(scoring_bundle, rows, uniq_stats, uniq_floors, budget=GEM_BUDGET):
    hits = decoded_winners(scoring_bundle.pool, rows, uniq_stats, uniq_floors, budget)
    return {key: winner for _, key, winner in hits}
