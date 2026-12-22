"""Upload static tables and dynamic genome batches."""

from . import fields
from .fields import (
    GA_WINNER_COLS,
    ITEM_STAT_DIM,
    MAX_SLOTS,
)
from .runtime import ti

_I32_ARRAY = ti.types.ndarray(dtype=ti.i32, ndim=1)
_COMBOS = ti.types.ndarray(dtype=ti.i16, ndim=1)


@ti.kernel
def upload_items_kernel(
    items: ti.types.ndarray(dtype=ti.i32, ndim=2),
    n_items: ti.i32,
    starts: ti.types.ndarray(dtype=ti.i32, ndim=1),
    counts: ti.types.ndarray(dtype=ti.i32, ndim=1),
    base_fixed: ti.types.ndarray(dtype=ti.i32, ndim=1),
):
    """Upload the song's item stat rows, slot pools, and fixed stats without padded transfers or host syncs."""
    for i, j in ti.ndrange(n_items, ti.static(ITEM_STAT_DIM)):
        fields.item_stats[i, j] = items[i, j]
    for s in ti.static(range(MAX_SLOTS)):
        fields.slot_start[s] = starts[s]
        fields.slot_count[s] = counts[s]
    for c in ti.static(range(ITEM_STAT_DIM)):
        fields.base_fixed_stats[c] = base_fixed[c]


@ti.kernel
def upload_timeline_kernel(
    head_len: ti.i32,
    counts: ti.types.ndarray(dtype=ti.i32, ndim=2),
    offsets: ti.types.ndarray(dtype=ti.i32, ndim=2),
    used: ti.i32,
    body_fever: ti.types.ndarray(dtype=ti.i32, ndim=1),
    body_normal: ti.types.ndarray(dtype=ti.i32, ndim=1),
    masks: ti.types.ndarray(dtype=ti.u32, ndim=2),
    head_coeffs: ti.types.ndarray(dtype=ti.i16, ndim=2),
):
    """Upload the song's timeline frontier in one async launch and clear the evaluation memo."""
    for i in range(fields.GA_EVAL_CACHE_SIZE):
        fields.ga_eval_cache_results[i] = ti.Vector.zero(ti.i32, GA_WINNER_COLS)
    for _ in range(1):
        fields.song_head_len[0] = head_len
    for ft, ff in fields.grid_frontier_count:
        fields.grid_frontier_count[ft, ff] = counts[ft, ff]
        fields.grid_frontier_offset[ft, ff] = offsets[ft, ff]
    for i in range(used):
        fields.grid_frontier_body_fever_pool[i] = body_fever[i]
        fields.grid_frontier_body_normal_pool[i] = body_normal[i]
        for word in ti.static(range(4)):
            fields.grid_frontier_masks_bits_pool[i, word] = masks[i, word]
        sigma_hn: ti.f32 = ti.cast(head_coeffs[i, 2], ti.f32) / 100.0
        sigma_hf: ti.f32 = ti.cast(head_coeffs[i, 3], ti.f32) / 100.0
        fields.grid_frontier_shape_pool[i] = ti.Vector([
            ti.cast(body_fever[i], ti.f32) + sigma_hf,
            ti.cast(body_normal[i], ti.f32) + sigma_hn,
            ti.cast(head_coeffs[i, 1], ti.f32) - sigma_hf,
            ti.cast(head_coeffs[i, 0], ti.f32) - sigma_hn,
        ])


@ti.kernel
def upload_shortlist_kernel(
    starts: _I32_ARRAY,
    counts: _I32_ARRAY,
    combos: _COMBOS,
    n_combos: ti.i32,
    combos_dev: _COMBOS,
):
    """Upload the song's FT/FF shortlist into fixed start/count fields and the reusable combos buffer."""
    for i in fields.shortlist_start:
        fields.shortlist_start[i] = starts[i]
        fields.shortlist_count[i] = counts[i]
    for i in range(n_combos):
        combos_dev[i] = combos[i]


@ti.kernel
def load_population_kernel(population: ti.types.ndarray(dtype=ti.i32, ndim=2), n_genomes: ti.i32):
    for g, s in ti.ndrange(n_genomes, ti.static(MAX_SLOTS)):
        fields.population_indices[g, s] = population[g, s]
