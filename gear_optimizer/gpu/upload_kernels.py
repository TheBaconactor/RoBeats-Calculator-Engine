"""Upload static tables and dynamic genome batches into slot-resident device storage."""

from gear_optimizer.frontier.timeline_producer import GRID_SIZE

from . import fields
from .fields import (
    ITEM_STAT_DIM,
    MAX_SLOTS,
)
from .runtime import ti

_I32_ARRAY = ti.types.ndarray(dtype=ti.i32, ndim=1)
_I32_2D = ti.types.ndarray(dtype=ti.i32, ndim=2)
_U32_2D = ti.types.ndarray(dtype=ti.u32, ndim=2)
_F32_2D = ti.types.ndarray(dtype=ti.f32, ndim=2)
_COMBOS = ti.types.ndarray(dtype=ti.i16, ndim=1)


@ti.kernel
def upload_items_kernel(
    slot: ti.i32,
    items: _I32_2D,
    items_dev: _I32_2D,
    n_items: ti.i32,
    starts: _I32_ARRAY,
    counts: _I32_ARRAY,
    base_fixed: _I32_ARRAY,
):
    """Upload the song's item stat rows, slot pools, and fixed stats into `slot` without host syncs."""
    for i, j in ti.ndrange(n_items, ti.static(ITEM_STAT_DIM)):
        items_dev[i, j] = items[i, j]
    for s in ti.static(range(MAX_SLOTS)):
        fields.slot_start[slot, s] = starts[s]
        fields.slot_count[slot, s] = counts[s]
    for c in ti.static(range(ITEM_STAT_DIM)):
        fields.base_fixed_stats[slot, c] = base_fixed[c]


@ti.kernel
def upload_timeline_kernel(
    slot: ti.i32,
    head_len: ti.i32,
    counts: _I32_2D,
    offsets: _I32_2D,
    used: ti.i32,
    body_fever: _I32_ARRAY,
    body_normal: _I32_ARRAY,
    masks: _U32_2D,
    head_coeffs: ti.types.ndarray(dtype=ti.i16, ndim=2),
    tl_body_dev: _I32_2D,
    tl_masks_dev: _U32_2D,
    tl_shape_dev: _F32_2D,
):
    """Upload the song's timeline frontier into `slot` in one async launch and clear its evaluation memo."""
    for i in range(fields.GA_EVAL_CACHE_SIZE):
        # A zero score invalidates the whole entry. Hits overwrite all columns.
        fields.ga_eval_cache_results[slot, i][0] = 0
    for _ in range(1):
        fields.song_head_len[slot] = head_len
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        fields.grid_frontier_count[slot, ft, ff] = counts[ft, ff]
        fields.grid_frontier_offset[slot, ft, ff] = offsets[ft, ff]
    for i in range(used):
        bf = body_fever[i]
        bn = body_normal[i]
        tl_body_dev[i, 0] = bf
        tl_body_dev[i, 1] = bn
        for word in ti.static(range(4)):
            tl_masks_dev[i, word] = masks[i, word]
        sigma_hn: ti.f32 = ti.cast(head_coeffs[i, 2], ti.f32) / 100.0
        sigma_hf: ti.f32 = ti.cast(head_coeffs[i, 3], ti.f32) / 100.0
        tl_shape_dev[i, 0] = ti.cast(bf, ti.f32) + sigma_hf
        tl_shape_dev[i, 1] = ti.cast(bn, ti.f32) + sigma_hn
        tl_shape_dev[i, 2] = ti.cast(head_coeffs[i, 1], ti.f32) - sigma_hf
        tl_shape_dev[i, 3] = ti.cast(head_coeffs[i, 0], ti.f32) - sigma_hn


@ti.kernel
def upload_shortlist_kernel(
    slot: ti.i32,
    starts: _I32_ARRAY,
    counts: _I32_ARRAY,
    combos: _COMBOS,
    n_combos: ti.i32,
    combos_dev: _COMBOS,
):
    """Upload the song's FT/FF shortlist into `slot`'s start/count fields and reusable combos buffer."""
    for i in range(GRID_SIZE * GRID_SIZE):
        fields.shortlist_start[slot, i] = starts[i]
        fields.shortlist_count[slot, i] = counts[i]
    for i in range(n_combos):
        combos_dev[i] = combos[i]


@ti.kernel
def load_population_kernel(population: _I32_2D, n_genomes: ti.i32):
    for g, s in ti.ndrange(n_genomes, ti.static(MAX_SLOTS)):
        fields.population_indices[g, s] = population[g, s]
