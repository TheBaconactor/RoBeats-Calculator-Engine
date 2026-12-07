"""GPU Taichi kernels: exact batch gem evaluation, on-device 1-swap neighborhood polish, and unified Voronoi/sub-box scan."""

from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_ELEMENT_GAIN, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from . import fields
from .fields import (
    GA_FTFF_LANES,
    GA_REF_LANES,
    GA_RESULT_COLS,
    GA_WINNER_COLS,
    ITEM_STAT_DIM,
    MAX_GENOMES,
    MAX_SLOTS,
    VORONOI_NEG_INF,
    VORONOI_SLACK_SCALE,
    VORONOI_SUB_BINS,
    VORONOI_SUB_SIDE,
)
from .runtime import ti
from .scoring import (
    GpuColorFlags,
    exact_gem_search,
    gem_reference,
    gem_weights,
    gems_to_cap,
    lookup_ref_cm,
    lookup_ref_fm,
    lookup_ref_pp,
    pair_floor,
    reference_bound,
    search_context,
    shape_value,
    surface_search,
)

_I32_ARRAY = ti.types.ndarray(dtype=ti.i32, ndim=1)

VoronoiScanSpec = ti.types.struct(
    n_u=ti.i32,
    u_offset=ti.i32,
    n_j=ti.i32,
    min_cm=ti.i32,
    max_cm=ti.i32,
    min_fm=ti.i32,
    max_fm=ti.i32,
    threshold=ti.f32,
    has_great=ti.i32,
    c_pp=ti.f32,
    do_sub=ti.i32,
    cm_lo=ti.i32,
    cm_step=ti.i32,
    fm_lo=ti.i32,
    fm_step=ti.i32,
)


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
    combos: _I32_ARRAY,
    n_combos: ti.i32,
    combos_dev: _I32_ARRAY,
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


@ti.func
def _sort3_i32(a: ti.i32, b: ti.i32, c: ti.i32) -> ti.types.vector(3, ti.i32):
    if b < a:
        a, b = b, a
    if c < b:
        b, c = c, b
    if b < a:
        a, b = b, a
    return ti.Vector([a, b, c])


@ti.func
def _base_stats7(ids: ti.types.vector(MAX_SLOTS, ti.i32), flags: GpuColorFlags) -> ti.types.vector(7, ti.i32):
    """[PP, CM, FM, primary, secondary, FT, FF] of the fixed stats plus `ids` (id 0 = empty slot)."""
    st = ti.Vector([fields.base_fixed_stats[c] for c in ti.static(range(ITEM_STAT_DIM))])
    for s in ti.static(range(MAX_SLOTS)):
        if ids[s] > 0:
            for c in ti.static(range(ITEM_STAT_DIM)):
                st[c] += fields.item_stats[ids[s], c]
    p_val = (st[5] * flags.is_p_ft) + (st[6] * flags.is_p_ff) + (st[7] * flags.is_p_fm) + (st[8] * flags.is_p_cm) + (st[9] * flags.is_p_pp)
    s_val = (st[5] * flags.is_s_ft) + (st[6] * flags.is_s_ff) + (st[7] * flags.is_s_fm) + (st[8] * flags.is_s_cm) + (st[9] * flags.is_s_pp)
    return ti.Vector([st[0], st[1], st[2], p_val, s_val, st[3], st[4]])


@ti.func
def _memo_slot(g: ti.i32) -> ti.i32:
    h = ti.u32(2166136261)
    for i in ti.static(range(7)):
        value = ti.cast(fields.genome_base_stats[g][i], ti.i32)
        h = (h ^ ti.cast(value + 32769, ti.u32)) * ti.u32(16777619)
    return ti.cast(h % ti.u32(fields.GA_EVAL_CACHE_SIZE), ti.i32)


@ti.func
def _prepare_evals(n_genomes: ti.i32):
    """Reset per-batch evaluation bookkeeping and release the previous batch's claimed memo slots."""
    for i in range(fields.ga_eval_dirty_count[0]):
        fields.ga_eval_cache_owner[fields.ga_eval_dirty_slots[i]] = MAX_GENOMES
    for _ in range(1):
        fields.ga_search_count[0] = 0
        fields.ga_eval_dirty_count[0] = 0
        fields.ga_rep_count[0] = 0


@ti.func
def _memo_lookup(g: ti.i32):
    """Restore a genome's cached winner on a full 7-stat hit; claim the memo slot on a miss."""
    fields.ga_eval_incumbent_score[g] = 0
    fields.ga_survivor_count[g] = 0
    stats = fields.genome_base_stats[g]
    slot = _memo_slot(g)
    hit = fields.ga_eval_cache_results[slot][0] != 0
    for i in ti.static(range(7)):
        if stats[i] != fields.ga_eval_cache_stats[slot][i]:
            hit = False
    if hit:
        for i in ti.static(range(GA_WINNER_COLS)):
            fields.chunk_best_results[g, i] = fields.ga_eval_cache_results[slot][i]
    else:
        for i in ti.static(range(GA_WINNER_COLS)):
            fields.chunk_best_results[g, i] = 0
        prev = ti.atomic_min(fields.ga_eval_cache_owner[slot], g)
        if prev == MAX_GENOMES:
            entry = ti.atomic_add(fields.ga_eval_dirty_count[0], 1)
            fields.ga_eval_dirty_slots[entry] = slot


@ti.func
def _aggregate_and_lookup(n_genomes: ti.i32, flags: GpuColorFlags):
    for g in range(n_genomes):
        b = _base_stats7(ti.Vector([fields.population_indices[g, s] for s in ti.static(range(MAX_SLOTS))]), flags)
        for i in ti.static(range(7)):
            fields.genome_base_stats[g][i] = ti.cast(b[i], ti.i16)
        _memo_lookup(g)


@ti.func
def _resolve_representatives(n_genomes: ti.i32):
    for g in range(n_genomes):
        rep = g
        if fields.chunk_best_results[g, 0] == 0:
            owner = fields.ga_eval_cache_owner[_memo_slot(g)]
            if owner < n_genomes:
                same = True
                for i in ti.static(range(7)):
                    if fields.genome_base_stats[g][i] != fields.genome_base_stats[owner][i]:
                        same = False
                if same:
                    rep = owner
            if rep == g:
                slot = ti.atomic_add(fields.ga_rep_count[0], 1)
                fields.ga_rep_list[slot] = g
        fields.ga_exact_eval_rep_idx[g] = rep


@ti.func
def _scatter_results(n_genomes: ti.i32):
    for g in range(n_genomes):
        rep = fields.ga_exact_eval_rep_idx[g]
        if rep != g:
            for i in ti.static(range(GA_WINNER_COLS)):
                fields.chunk_best_results[g, i] = fields.chunk_best_results[rep, i]
        if g < fields.ga_eval_dirty_count[0]:
            slot = fields.ga_eval_dirty_slots[g]
            owner = fields.ga_eval_cache_owner[slot]
            if owner < n_genomes:
                for i in ti.static(range(7)):
                    fields.ga_eval_cache_stats[slot][i] = ti.cast(fields.genome_base_stats[owner][i], ti.i32)
                for i in ti.static(range(GA_WINNER_COLS)):
                    fields.ga_eval_cache_results[slot][i] = fields.chunk_best_results[owner, i]


@ti.func
def _combo_option(combo_idx: ti.i32, stats: ti.types.vector(7, ti.i32), flags: GpuColorFlags) -> ti.types.vector(4, ti.i32):
    ft: ti.i32 = fields.ftff_combo_ft[combo_idx]
    ff: ti.i32 = fields.ftff_combo_ff[combo_idx]
    ft_idx: ti.i32 = ti.min(MAX_STAT, ti.max(0, stats[5] + (ft * STAT_GEM_GAIN_FEVER)))
    ff_idx: ti.i32 = ti.min(MAX_STAT, ti.max(0, stats[6] + (ff * STAT_GEM_GAIN_FEVER)))
    p_val: ti.i32 = stats[3] + (ft * STAT_GEM_ELEMENT_GAIN * flags.is_p_ft) + (ff * STAT_GEM_ELEMENT_GAIN * flags.is_p_ff)
    s_val: ti.i32 = stats[4] + (ft * STAT_GEM_ELEMENT_GAIN * flags.is_s_ft) + (ff * STAT_GEM_ELEMENT_GAIN * flags.is_s_ff)
    return ti.Vector([
        fields.grid_frontier_offset[ft_idx, ff_idx],
        fields.grid_frontier_count[ft_idx, ff_idx],
        GEM_BUDGET - ft - ff,
        (p_val << 1) + s_val,
    ])


@ti.func
def _scan_best_surface(n_genomes: ti.i32, flags: GpuColorFlags, combos: _I32_ARRAY, at_pair: ti.template()):
    weights = gem_weights(flags)
    w_ov: ti.i32 = weights[3]
    ref_lanes = ti.static(GA_REF_LANES)
    for tid in range(n_genomes * ref_lanes):
        r = tid // ref_lanes
        if r >= fields.ga_rep_count[0]:
            continue
        lane = tid - r * ref_lanes
        genome = fields.ga_rep_list[r]
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        stat_key: ti.i32 = ti.min(stats[5], MAX_STAT) * (MAX_STAT + 1) + ti.min(stats[6], MAX_STAT)
        span_start = fields.shortlist_start[stat_key]
        span_cnt = fields.shortlist_count[stat_key]
        pair0 = ti.i32(0)
        pair1 = ti.i32(0)
        least_budget = ti.i32(0)
        if ti.static(at_pair):
            pair0 = fields.ga_rep_pair[genome, 0]
            pair1 = fields.ga_rep_pair[genome, 1]
            least_budget = pair0 + pair1
        else:
            pair0 = gems_to_cap(stats[1], STAT_GEM_GAIN_NORMAL)
            pair1 = gems_to_cap(stats[2], STAT_GEM_GAIN_FEVER)
        pair_cost: ti.i32 = (pair0 * (w_ov - weights[1])) + (pair1 * (w_ov - weights[2]))
        combo_mul: ti.f32 = lookup_ref_cm(stats[1] + (pair0 * STAT_GEM_GAIN_NORMAL))
        fever_mul: ti.f32 = lookup_ref_fm(stats[2] + (pair1 * STAT_GEM_GAIN_FEVER))
        pp_base: ti.f32 = lookup_ref_pp(stats[0])
        top_value: ti.f32 = -1.0e30
        top_pool = ti.i32(0)
        top_budget = ti.i32(0)
        top_init = ti.i32(0)
        largest_budget = ti.i32(0)
        k = lane
        while k < span_cnt:
            option = _combo_option(combos[span_start + k], stats, flags)
            largest_budget = ti.max(largest_budget, option[2])
            if option[2] >= least_budget:
                base: ti.f32 = ti.cast(option[3] + (option[2] * w_ov) - pair_cost, ti.f32) + pp_base
                for pool_idx in range(option[0], option[0] + option[1]):
                    value = base * shape_value(fields.grid_frontier_shape_pool[pool_idx], combo_mul, fever_mul)
                    if value > top_value:
                        top_value = value
                        top_pool, top_budget, top_init = pool_idx, option[2], option[3]
            k += ref_lanes
        fields.ga_ref_lane_val[r, lane] = top_value
        fields.ga_ref_lane_top[r, lane, 0] = top_pool
        fields.ga_ref_lane_top[r, lane, 1] = top_budget
        fields.ga_ref_lane_top[r, lane, 2] = top_init
        fields.ga_ref_lane_top[r, lane, 3] = largest_budget


@ti.func
def _reduce_ref_lanes(r: ti.i32) -> ti.types.vector(4, ti.i32):
    top_value: ti.f32 = -1.0e30
    top_pool = ti.i32(0)
    top_budget = ti.i32(0)
    top_init = ti.i32(0)
    largest_budget = ti.i32(0)
    for lane in range(ti.static(GA_REF_LANES)):
        largest_budget = ti.max(largest_budget, fields.ga_ref_lane_top[r, lane, 3])
        value = fields.ga_ref_lane_val[r, lane]
        if value > top_value:
            top_value = value
            top_pool = fields.ga_ref_lane_top[r, lane, 0]
            top_budget = fields.ga_ref_lane_top[r, lane, 1]
            top_init = fields.ga_ref_lane_top[r, lane, 2]
    return ti.Vector([top_pool, top_budget, top_init, largest_budget])


@ti.func
def _build_reference(n_genomes: ti.i32, flags: GpuColorFlags):
    w_ov: ti.i32 = gem_weights(flags)[3]
    for r in range(n_genomes):
        if r >= fields.ga_rep_count[0]:
            continue
        genome = fields.ga_rep_list[r]
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        stat_key: ti.i32 = ti.min(stats[5], MAX_STAT) * (MAX_STAT + 1) + ti.min(stats[6], MAX_STAT)
        if fields.shortlist_count[stat_key] <= 0:
            continue
        top = _reduce_ref_lanes(r)
        base: ti.i32 = top[2] + (top[1] * w_ov)
        wide = search_context(top[3], stats, base - (top[3] * w_ov), flags, top[0])
        best = surface_search(wide, 0, False)
        fields.ga_rep_pair[genome, 0] = best[2]
        fields.ga_rep_pair[genome, 1] = best[3]
        fields.ga_gem_reference[genome] = gem_reference(wide, base, best[0])


@ti.func
def _set_incumbent(n_genomes: ti.i32, flags: GpuColorFlags, min_floor: ti.i32):
    for r in range(n_genomes):
        if r >= fields.ga_rep_count[0]:
            continue
        genome = fields.ga_rep_list[r]
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        stat_key: ti.i32 = ti.min(stats[5], MAX_STAT) * (MAX_STAT + 1) + ti.min(stats[6], MAX_STAT)
        if fields.shortlist_count[stat_key] <= 0:
            continue
        top = _reduce_ref_lanes(r)
        floor = pair_floor(
            search_context(top[1], stats, top[2], flags, top[0]),
            fields.ga_rep_pair[genome, 0],
            fields.ga_rep_pair[genome, 1],
        )
        fields.ga_eval_incumbent_score[genome] = ti.max(min_floor, floor)


@ti.func
def _filter_survivors(n_genomes: ti.i32, flags: GpuColorFlags, combos: _I32_ARRAY):
    w_ov: ti.i32 = gem_weights(flags)[3]
    ref_lanes = ti.static(GA_REF_LANES)
    lanes = ti.static(GA_FTFF_LANES)
    for tid in range(n_genomes * ref_lanes):
        r = tid // ref_lanes
        if r >= fields.ga_rep_count[0]:
            continue
        lane = tid - r * ref_lanes
        genome = fields.ga_rep_list[r]
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        stat_key: ti.i32 = ti.min(stats[5], MAX_STAT) * (MAX_STAT + 1) + ti.min(stats[6], MAX_STAT)
        span_start = fields.shortlist_start[stat_key]
        span_cnt = fields.shortlist_count[stat_key]
        incumbent = ti.cast(fields.ga_eval_incumbent_score[genome], ti.f32)
        reference = fields.ga_gem_reference[genome]
        k = lane
        while k < span_cnt:
            combo_idx: ti.i32 = combos[span_start + k]
            option = _combo_option(combo_idx, stats, flags)
            option_base: ti.f32 = ti.cast(option[3] + (option[2] * w_ov), ti.f32)
            reaches = ti.i32(0)
            for pool_idx in range(option[0], option[0] + option[1]):
                if reference_bound(reference, option_base, fields.grid_frontier_shape_pool[pool_idx]) >= incumbent:
                    reaches = 1
                    break
            if reaches != 0:
                survivor_idx = ti.atomic_add(fields.ga_survivor_count[genome], 1)
                if survivor_idx < lanes:
                    fields.ga_survivors[genome, survivor_idx] = combo_idx
                    slot = ti.atomic_add(fields.ga_search_count[0], 1)
                    fields.ga_search_list[slot] = (genome * lanes) + survivor_idx
            k += ref_lanes


@ti.func
def _search_combos(n_genomes: ti.i32, flags: GpuColorFlags, combos: _I32_ARRAY):
    lanes = ti.static(GA_FTFF_LANES)
    for slot in range(n_genomes * lanes):
        if slot >= fields.ga_search_count[0]:
            continue
        entry = fields.ga_search_list[slot]
        genome = entry // lanes
        lane = entry - genome * lanes
        survivors = fields.ga_survivor_count[genome]
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        reference = fields.ga_gem_reference[genome]
        best = ti.Vector.zero(ti.i32, GA_WINNER_COLS)
        stat_key: ti.i32 = ti.min(stats[5], MAX_STAT) * (MAX_STAT + 1) + ti.min(stats[6], MAX_STAT)
        listed = survivors <= lanes
        n_combos: ti.i32 = survivors if listed else fields.shortlist_count[stat_key]
        local_c: ti.i32 = lane
        while local_c < n_combos:
            combo_idx: ti.i32 = combos[fields.shortlist_start[stat_key] + local_c]
            if listed:
                combo_idx = fields.ga_survivors[genome, local_c]
            cull_threshold: ti.i32 = ti.max(best[0] - 1, fields.ga_eval_incumbent_score[genome])
            result = exact_gem_search(
                _combo_option(combo_idx, stats, flags), stats, flags, cull_threshold, reference,
                fields.ga_rep_pair[genome, 0], fields.ga_rep_pair[genome, 1],
            )
            if result[0] + 1 > best[0]:
                best = ti.Vector([result[0] + 1, combo_idx, result[1], result[2], result[3], result[4]])
                ti.atomic_max(fields.ga_eval_incumbent_score[genome], result[0])
            local_c += lanes
        for i in ti.static(range(GA_WINNER_COLS)):
            fields.ga_lane_best_results[genome, lane, i] = best[i]


@ti.func
def _finish_lanes(n_genomes: ti.i32):
    for g in range(n_genomes):
        best_score, best_combo = 0, 0
        best_lane = ti.i32(-1)
        for lane in range(ti.min(fields.ga_survivor_count[g], GA_FTFF_LANES)):
            score = fields.ga_lane_best_results[g, lane, 0]
            combo = fields.ga_lane_best_results[g, lane, 1]
            if score > best_score or (score == best_score and combo < best_combo):
                best_score, best_combo = score, combo
                best_lane = lane
        if best_lane >= 0:
            for i in ti.static(range(GA_WINNER_COLS)):
                fields.chunk_best_results[g, i] = fields.ga_lane_best_results[g, best_lane, i]


@ti.func
def _evaluate_range(n_genomes: ti.i32, flags: GpuColorFlags, combos: _I32_ARRAY, min_floor: ti.i32):
    _prepare_evals(n_genomes)
    _aggregate_and_lookup(n_genomes, flags)
    _resolve_representatives(n_genomes)
    _scan_best_surface(n_genomes, flags, combos, False)
    _build_reference(n_genomes, flags)
    _scan_best_surface(n_genomes, flags, combos, True)
    _set_incumbent(n_genomes, flags, min_floor)
    _filter_survivors(n_genomes, flags, combos)
    _search_combos(n_genomes, flags, combos)
    _finish_lanes(n_genomes)
    _scatter_results(n_genomes)


@ti.kernel
def evaluate_kernel(n_genomes: ti.i32, flags: GpuColorFlags, combos: _I32_ARRAY, min_floor: ti.i32):
    """Exact batch evaluation with memoization and optional score-floor pruning (`min_floor == 0` disables floor)."""
    _evaluate_range(n_genomes, flags, combos, min_floor)


@ti.func
def _result_row(genome: ti.i32) -> ti.types.vector(GA_RESULT_COLS, ti.i32):
    combo_idx = fields.chunk_best_results[genome, 1]
    result = ti.Vector.zero(ti.i32, GA_RESULT_COLS)
    result[0] = fields.chunk_best_results[genome, 0] - 1
    result[1] = fields.ftff_combo_ft[combo_idx]
    result[2] = fields.ftff_combo_ff[combo_idx]
    for i in ti.static(range(4)):
        result[3 + i] = fields.chunk_best_results[genome, 2 + i]
    return result


@ti.kernel
def read_evaluated_kernel(n_genomes: ti.i32, out: ti.types.ndarray(dtype=ti.i32, ndim=2)):
    """Read back [score, FT, FF, PP, CM, FM, element, base_stats(7)] for the first n_genomes rows."""
    for g in range(n_genomes):
        result = _result_row(g)
        for j in ti.static(range(GA_RESULT_COLS)):
            out[g, j] = result[j]
        stats = fields.genome_base_stats[g]
        for j in ti.static(range(7)):
            out[g, GA_RESULT_COLS + j] = ti.cast(stats[j], ti.i32)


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
        if m_cnt >= 3:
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


# --- Unified contention-free GPU Voronoi + 8x8 sub-box scanner (Base & FG) ------------------------------------


@ti.kernel
def upload_voronoi_surfaces_kernel(
    n_u: ti.i32,
    has_great: ti.i32,
    eff_in: ti.types.ndarray(dtype=ti.f32, ndim=2),
    great_in: ti.types.ndarray(dtype=ti.f32, ndim=2),
    mm_in: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    for u in range(n_u):
        fields.vor_eff[u] = ti.Vector([eff_in[u, 0], eff_in[u, 1], eff_in[u, 2], eff_in[u, 3]])
        fields.vor_mm[u] = ti.Vector([mm_in[u, 0], mm_in[u, 1], mm_in[u, 2], mm_in[u, 3]])
        if has_great != 0:
            fields.vor_great[u] = ti.Vector([great_in[u, 0], great_in[u, 1], great_in[u, 2], great_in[u, 3]])


@ti.kernel
def upload_voronoi_vertices_kernel(
    n_u: ti.i32,
    j0: ti.i32,
    n_add: ti.i32,
    rel_in: ti.types.ndarray(dtype=ti.f32, ndim=2),
    val_in: ti.types.ndarray(dtype=ti.f32, ndim=1),
    p1_in: ti.types.ndarray(dtype=ti.f32, ndim=1),
    p2_in: ti.types.ndarray(dtype=ti.f32, ndim=1),
):
    for u, k in ti.ndrange(n_u, n_add):
        fields.vor_rel[u, j0 + k] = rel_in[u, k]
    for k in range(n_add):
        fields.vor_val[j0 + k] = val_in[k]
        fields.vor_p1[j0 + k] = p1_in[k]
        fields.vor_p2[j0 + k] = p2_in[k]


@ti.kernel
def voronoi_reset_kernel(n_j: ti.i32, do_sub: ti.i32):
    for m, j in ti.ndrange(n_j, n_j):
        fields.vor_v_sl[m, j] = VORONOI_NEG_INF
    for m in range(n_j):
        fields.vor_v_wsl[m] = VORONOI_NEG_INF
        fields.vor_v_wpt[m] = ti.Vector([0, 0, 0])
        fields.vor_v_cp[m, 0] = MAX_STAT
        for d in ti.static(range(1, 5)):
            fields.vor_v_cp[m, d] = 0
    for _ in range(1):
        fields.vor_box[0], fields.vor_box[1], fields.vor_box[2], fields.vor_box[3] = MAX_STAT, 0, MAX_STAT, 0
    if do_sub != 0:
        tot_b = n_j * VORONOI_SUB_BINS
        for b, j in ti.ndrange(tot_b, n_j):
            fields.vor_b_sl[b, j] = VORONOI_NEG_INF
        for b in range(tot_b):
            fields.vor_b_cp[b, 0] = MAX_STAT
            for d in ti.static(range(1, 5)):
                fields.vor_b_cp[b, d] = 0
            for d in ti.static(range(4)):
                fields.vor_b_mn[b, d] = MAX_STAT


@ti.kernel
def voronoi_scan_chunk_kernel(spec: VoronoiScanSpec):
    """Scan a chunk of surfaces over [min_cm..max_cm] x [min_fm..max_fm] into Voronoi piece slacks, worst points,
    stat caps, surviving bounding box, and optional 8x8 sub-boxes (read-before-atomic avoids contention)."""
    n_cm = spec.max_cm - spec.min_cm + 1
    f_min = fields.ref_fm_field[spec.min_fm]
    f_max = fields.ref_fm_field[spec.max_fm]
    pos_c = ti.i32(1) if spec.c_pp >= 0.0 else ti.i32(0)
    for tid in range(spec.n_u * n_cm):
        u = tid // n_cm
        cm = spec.min_cm + (tid - u * n_cm)
        sh = fields.vor_eff[u]
        cv = fields.ref_cm_field[cm]
        al, be = sh[0] * cv + sh[2], sh[1] * cv + sh[3]
        ga = ti.f32(0.0)
        gb = ti.f32(0.0)
        if spec.has_great != 0:
            sg = fields.vor_great[u]
            ga, gb = sg[0] * cv + sg[2], sg[1] * cv + sg[3]
        psi_row = (ga * (f_min if pos_c != 0 else f_max) + gb) if spec.has_great != 0 else ti.f32(0.0)
        req_row = (spec.threshold + spec.c_pp * psi_row) / (al * f_max + be) - 0.05
        row_ok = ti.i32(1)
        for j in range(spec.n_j):
            if fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * ti.cast(cm, ti.f32) - fields.vor_p2[j] * ti.cast(spec.min_fm, ti.f32) < req_row:
                row_ok = 0
                break
        if row_ok == 0:
            continue
        mm = fields.vor_mm[u]
        row_fm_lo = MAX_STAT
        row_fm_hi = -1
        fm0 = spec.min_fm
        while fm0 <= spec.max_fm:
            fm1 = ti.min(fm0 + 7, spec.max_fm)
            ff0_v, ff1_v = fields.ref_fm_field[fm0], fields.ref_fm_field[fm1]
            psi_t = (ga * (ff0_v if pos_c != 0 else ff1_v) + gb) if spec.has_great != 0 else ti.f32(0.0)
            req_t = (spec.threshold + spec.c_pp * psi_t) / (al * ff1_v + be) - 0.05
            t_ok = ti.i32(1)
            for j in range(spec.n_j):
                if fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * ti.cast(cm, ti.f32) - fields.vor_p2[j] * ti.cast(fm0, ti.f32) < req_t:
                    t_ok = 0
                    break
            if t_ok != 0:
                for fm in range(fm0, fm1 + 1):
                    fv = fields.ref_fm_field[fm]
                    num = spec.threshold + (spec.c_pp * (ga * fv + gb) if spec.has_great != 0 else ti.f32(0.0))
                    req = num / (al * fv + be) - 0.05
                    m_star = ti.i32(0)
                    b_min = ti.f32(1.0e18)
                    ok = ti.i32(1)
                    for jj in range(spec.n_j):
                        j = spec.n_j - 1 - jj
                        bv = fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * ti.cast(cm, ti.f32) - fields.vor_p2[j] * ti.cast(fm, ti.f32)
                        if bv < req:
                            ok = 0
                            break
                        if bv < b_min:
                            b_min = bv
                            m_star = j
                    if ok == 0:
                        continue
                    if fm < row_fm_lo:
                        row_fm_lo = fm
                    if fm > row_fm_hi:
                        row_fm_hi = fm
                    sl_m_i = ti.cast(ti.min(2.0e9, (b_min - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
                    if sl_m_i > fields.vor_v_wsl[m_star]:
                        prev = ti.atomic_max(fields.vor_v_wsl[m_star], sl_m_i)
                        if sl_m_i > prev:
                            # Target hint for cutting-plane optimization (every component is in-bounds and sound).
                            fields.vor_v_wpt[m_star] = ti.Vector([spec.u_offset + u, cm, fm])
                    if cm > fields.vor_v_cp[m_star, 1]:
                        ti.atomic_max(fields.vor_v_cp[m_star, 1], cm)
                    if fm > fields.vor_v_cp[m_star, 2]:
                        ti.atomic_max(fields.vor_v_cp[m_star, 2], fm)
                    if mm[1] > fields.vor_v_cp[m_star, 3]:
                        ti.atomic_max(fields.vor_v_cp[m_star, 3], mm[1])
                    if mm[3] > fields.vor_v_cp[m_star, 4]:
                        ti.atomic_max(fields.vor_v_cp[m_star, 4], mm[3])
                    bid = ti.i32(0)
                    if spec.do_sub != 0:
                        cb = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (cm - spec.cm_lo) // spec.cm_step))
                        fb = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (fm - spec.fm_lo) // spec.fm_step))
                        bid = m_star * VORONOI_SUB_BINS + cb * VORONOI_SUB_SIDE + fb
                        if cm > fields.vor_b_cp[bid, 1]:
                            ti.atomic_max(fields.vor_b_cp[bid, 1], cm)
                        if fm > fields.vor_b_cp[bid, 2]:
                            ti.atomic_max(fields.vor_b_cp[bid, 2], fm)
                        if mm[1] > fields.vor_b_cp[bid, 3]:
                            ti.atomic_max(fields.vor_b_cp[bid, 3], mm[1])
                        if mm[3] > fields.vor_b_cp[bid, 4]:
                            ti.atomic_max(fields.vor_b_cp[bid, 4], mm[3])
                        if cm < fields.vor_b_mn[bid, 0]:
                            ti.atomic_min(fields.vor_b_mn[bid, 0], cm)
                        if fm < fields.vor_b_mn[bid, 1]:
                            ti.atomic_min(fields.vor_b_mn[bid, 1], fm)
                        if mm[0] < fields.vor_b_mn[bid, 2]:
                            ti.atomic_min(fields.vor_b_mn[bid, 2], mm[0])
                        if mm[2] < fields.vor_b_mn[bid, 3]:
                            ti.atomic_min(fields.vor_b_mn[bid, 3], mm[2])
                    for j in range(spec.n_j):
                        bv = fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * ti.cast(cm, ti.f32) - fields.vor_p2[j] * ti.cast(fm, ti.f32)
                        sl_i = ti.cast(ti.min(2.0e9, (bv - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
                        if sl_i > fields.vor_v_sl[m_star, j]:
                            ti.atomic_max(fields.vor_v_sl[m_star, j], sl_i)
                        if spec.do_sub != 0 and sl_i > fields.vor_b_sl[bid, j]:
                            ti.atomic_max(fields.vor_b_sl[bid, j], sl_i)
            fm0 += 8
        if row_fm_hi >= 0:
            if cm < fields.vor_box[0]:
                ti.atomic_min(fields.vor_box[0], cm)
            if cm > fields.vor_box[1]:
                ti.atomic_max(fields.vor_box[1], cm)
            if row_fm_lo < fields.vor_box[2]:
                ti.atomic_min(fields.vor_box[2], row_fm_lo)
            if row_fm_hi > fields.vor_box[3]:
                ti.atomic_max(fields.vor_box[3], row_fm_hi)


@ti.kernel
def read_voronoi_kernel(
    meta: ti.types.vector(2, ti.i32),  # [n_j, do_sub]
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    wpt_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_mn_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Read back Voronoi pieces and (when `meta[1] != 0`) 8x8 sub-boxes in a single Vulkan sync."""
    n_j, do_sub = meta[0], meta[1]
    for m, j in ti.ndrange(n_j, n_j):
        sl_out[m, j] = fields.vor_v_sl[m, j]
    for m in range(n_j):
        pt = fields.vor_v_wpt[m]
        wpt_out[m, 0], wpt_out[m, 1], wpt_out[m, 2] = pt[0], pt[1], pt[2]
        for d in ti.static(range(5)):
            cp_out[m, d] = fields.vor_v_cp[m, d]
    for d in ti.static(range(4)):
        box_out[d] = fields.vor_box[d]
    tot_b = n_j * VORONOI_SUB_BINS if do_sub != 0 else 0
    for b, j in ti.ndrange(tot_b, n_j):
        b_sl_out[b, j] = fields.vor_b_sl[b, j]
    for b in range(tot_b):
        for d in ti.static(range(5)):
            b_cp_out[b, d] = fields.vor_b_cp[b, d]
        for d in ti.static(range(4)):
            b_mn_out[b, d] = fields.vor_b_mn[b, d]
