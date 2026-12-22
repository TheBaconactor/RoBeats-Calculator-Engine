"""On-device one-swap seeding and polish."""

from . import fields
from .base_eval_kernels import _result_row, _sort3_i32
from .fields import (
    GA_RESULT_COLS,
    MAX_GENOMES,
    MAX_SLOTS,
)
from .runtime import ti

# --- On-device fused 1-swap seed + top-K polish ---------------------------------------------------------------


@ti.func
def _expand_centers_1swap(c_start: ti.i32, c_end: ti.i32):
    """Append all valid 1-swap neighbors of swap_centers[c_start..c_end] into population_indices[swap_count..MAX_GENOMES]."""
    for c in range(c_start, c_end):
        for s in range(6):
            st, cnt = fields.slot_start[s], fields.slot_count[s]
            cur = fields.swap_centers[c, s]
            for k in range(cnt):
                item_id = st + k
                if item_id != cur:
                    row = ti.atomic_add(fields.swap_count[0], 1)
                    if row < MAX_GENOMES:
                        for j in ti.static(range(6)):
                            fields.population_indices[row, j] = item_id if j == s else fields.swap_centers[c, j]
                        ms = _sort3_i32(fields.swap_centers[c, 6], fields.swap_centers[c, 7], fields.swap_centers[c, 8])
                        fields.population_indices[row, 6], fields.population_indices[row, 7], fields.population_indices[row, 8] = ms[0], ms[1], ms[2]
        m_st, m_cnt = fields.slot_start[6], fields.slot_count[6]
        m0, m1, m2 = fields.swap_centers[c, 6], fields.swap_centers[c, 7], fields.swap_centers[c, 8]
        for k in range(m_cnt):
            item_id = m_st + k
            if item_id != m0 and item_id != m1 and item_id != m2:
                for ms_idx in ti.static(range(3)):
                    row = ti.atomic_add(fields.swap_count[0], 1)
                    if row < MAX_GENOMES:
                        for j in ti.static(range(6)):
                            fields.population_indices[row, j] = fields.swap_centers[c, j]
                        a = item_id if ms_idx == 0 else m0
                        b = item_id if ms_idx == 1 else m1
                        d = item_id if ms_idx == 2 else m2
                        ms = _sort3_i32(a, b, d)
                        fields.population_indices[row, 6], fields.population_indices[row, 7], fields.population_indices[row, 8] = ms[0], ms[1], ms[2]


@ti.func
def _pick_distinct_centers(g_lo: ti.i32, g_hi: ti.i32, dst_start: ti.i32, n_pick: ti.i32) -> ti.i32:
    """Select up to `n_pick` highest-scoring rows in `[g_lo, g_hi)` with distinct 7-stat profiles from
    `swap_centers[0..dst_start + picked]` (stored into `swap_centers[dst_start..]`)."""
    picked = ti.i32(0)
    for _p in range(n_pick):
        best_sc = ti.i32(0)
        best_g = ti.i32(-1)
        for g in range(g_lo, g_hi):
            sc = fields.chunk_best_results[g, 0]
            if sc > best_sc:
                dup = ti.i32(0)
                for q in range(dst_start + picked):
                    same = ti.i32(1)
                    for i in ti.static(range(7)):
                        if fields.genome_base_stats[g][i] != fields.swap_center_stats[q][i]:
                            same = 0
                    if same != 0:
                        dup = 1
                        break
                if dup == 0:
                    best_sc = sc
                    best_g = g
        if best_g >= 0:
            slot = dst_start + picked
            for s in ti.static(range(MAX_SLOTS)):
                fields.swap_centers[slot, s] = fields.population_indices[best_g, s]
            fields.swap_center_stats[slot] = fields.genome_base_stats[best_g]
            picked += 1
    return picked


@ti.kernel
def seed_init_expand_kernel(
    centers: ti.types.ndarray(dtype=ti.i32, ndim=2),
    n_centers: ti.i32,
    n_expand: ti.i32,
    n1_bound: ti.i32,
    n_max_bound: ti.i32,
):
    """Wave 1 setup: pad `0..n_max_bound` with `centers[0]`, load `centers`, and append 1-swap neighbors of the last
    `n_expand` centers into `population_indices[0..n1_bound]`."""
    for g, s in ti.ndrange(n_max_bound, ti.static(MAX_SLOTS)):
        fields.population_indices[g, s] = centers[0, s]
    for _ in range(1):
        fields.swap_count[0] = 0
        fields.swap_count[1] = 0
        fields.swap_count[2] = 0
    for c in range(n_centers):
        row = ti.atomic_add(fields.swap_count[0], 1)
        if row < n1_bound:
            for s in ti.static(range(MAX_SLOTS)):
                fields.population_indices[row, s] = centers[c, s]
    start_c = ti.max(0, n_centers - n_expand)
    eff_expand = n_centers - start_c
    for c in range(eff_expand):
        for s in ti.static(range(MAX_SLOTS)):
            fields.swap_centers[c, s] = centers[start_c + c, s]
    _expand_centers_1swap(0, eff_expand)
    for _ in range(1):
        if fields.swap_count[0] > n1_bound:
            fields.swap_count[0] = n1_bound


@ti.kernel
def seed_pick_expand_kernel(n_pick: ti.i32, n_bound: ti.i32):
    """Wave 2/3 setup: pick up to `n_pick` highest-scoring newly evaluated rows with distinct 7-stat profiles and
    append their 1-swap neighbors into `population_indices[..n_bound]` (queued async before `evaluate_kernel`)."""
    for _ in range(1):
        g_lo = fields.swap_count[1]
        g_hi = fields.swap_count[0]
        dst = fields.swap_count[2]
        picked = _pick_distinct_centers(g_lo, g_hi, dst, n_pick)
        fields.swap_count[1] = g_hi
        fields.swap_count[2] = dst + picked
        fields.swap_count[3] = dst
    _expand_centers_1swap(fields.swap_count[3], fields.swap_count[2])
    for _ in range(1):
        if fields.swap_count[0] > n_bound:
            fields.swap_count[0] = n_bound


@ti.kernel
def read_seed_polish_kernel(
    n_out: ti.i32,
    genomes_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    eval_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    count_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
):
    """Read back evaluated rows and the actual populated count from `seed_and_polish_kernel`."""
    for _ in range(1):
        count_out[0] = fields.swap_count[0]
    for g in range(n_out):
        for s in ti.static(range(MAX_SLOTS)):
            genomes_out[g, s] = fields.population_indices[g, s]
        result = _result_row(g)
        for j in ti.static(range(GA_RESULT_COLS)):
            eval_out[g, j] = result[j]
        stats = fields.genome_base_stats[g]
        for j in ti.static(range(7)):
            eval_out[g, GA_RESULT_COLS + j] = ti.cast(stats[j], ti.i32)
