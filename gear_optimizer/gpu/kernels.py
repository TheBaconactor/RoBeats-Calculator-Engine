"""GPU Taichi kernels: exact batch gem evaluation, on-device 1-swap neighborhood polish, and unified Voronoi/sub-box scan."""

from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_ELEMENT_GAIN, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from . import fields
from .fields import (
    GA_FTFF_LANES,
    GA_REF_LANES,
    GA_RESULT_COLS,
    GA_WINNER_COLS,
    GRID_SIZE,
    ITEM_STAT_DIM,
    MAX_GENOMES,
    MAX_SLOTS,
    VORONOI_NEG_INF,
    VORONOI_PINCER_COST_ROWS,
    VORONOI_PINCER_K,
    VORONOI_POS_INF,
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
    do_sub=ti.i32,
    cm_lo=ti.i32,
    cm_step=ti.i32,
    fm_lo=ti.i32,
    fm_step=ti.i32,
)

VoronoiPincerSpec = ti.types.struct(
    track_rows=ti.i32,
    n_u=ti.i32,
    u_offset=ti.i32,
    n_j=ti.i32,
    min_cm=ti.i32,
    max_cm=ti.i32,
    min_fm=ti.i32,
    max_fm=ti.i32,
    min_ft=ti.i32,
    min_ff=ti.i32,
    threshold=ti.f32,
    c_pp=ti.f32,
    margin=ti.f32,
    w_ov_minus_ff=ti.f32,
    w_ov_minus_ft=ti.f32,
    w_ov_minus_ff_pos=ti.f32,
    w_ov_minus_ft_pos=ti.f32,
    do_sub=ti.i32,
    need_pre=ti.i32,
    stride=ti.i32,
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
def _scatter_results(n_genomes: ti.i32, min_floor: ti.i32):
    for g in range(n_genomes):
        rep = fields.ga_exact_eval_rep_idx[g]
        if rep != g:
            for i in ti.static(range(GA_WINNER_COLS)):
                fields.chunk_best_results[g, i] = fields.chunk_best_results[rep, i]
        if g < fields.ga_eval_dirty_count[0]:
            slot = fields.ga_eval_dirty_slots[g]
            owner = fields.ga_eval_cache_owner[slot]
            if owner < n_genomes and (min_floor == 0 or fields.chunk_best_results[owner, 0] - 1 >= min_floor):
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
    _scatter_results(n_genomes, min_floor)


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


# --- Unified contention-free GPU Voronoi + 8x8 sub-box + FG Pincer scanner ------------------------------------


@ti.func
def _fg_base_dominates(
    phi_e_safe: ti.f32,
    bp_safe: ti.f32,
    b_lo: ti.f32,
    b_hi: ti.f32,
    cost: ti.f32,
    c_pp_psi_safe: ti.f32,
    margin: ti.f32,
) -> ti.i32:
    dk = phi_e_safe - bp_safe
    b_use = b_hi if dk > 0.0 else b_lo
    return ti.i32(1) if (dk * b_use + bp_safe * cost - c_pp_psi_safe + margin <= 0.0) else ti.i32(0)


@ti.kernel
def pincer_base_dp_init_kernel():
    """Populate step-0 Base witness surfaces across the 161x161 (FT, FF) grid directly from resident GPU VRAM."""
    c160 = fields.ref_cm_field[MAX_STAT]
    f160 = fields.ref_fm_field[MAX_STAT]
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        off = fields.grid_frontier_offset[ft, ff]
        cnt = fields.grid_frontier_count[ft, ff]
        best_v = ti.f32(-1.0)
        best_sh = ti.Vector([0.0, 0.0, 0.0, 0.0])
        for k in range(off, off + cnt):
            sh = fields.grid_frontier_shape_pool[k]
            v = shape_value(sh, c160, f160)
            if v > best_v:
                best_v = v
                best_sh = sh
        fields.vor_base_up[ft, ff] = best_sh


@ti.kernel
def pincer_base_dp_build_kernel():
    """Build 1D FT/FF Step-Down witnesses, O(1) Step-Down/Step-Up envelopes, and per-k Step-Up witnesses in one launch."""
    c160 = fields.ref_cm_field[MAX_STAT]
    f160 = fields.ref_fm_field[MAX_STAT]
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        best_ft = fields.vor_base_up[ft, ff]
        best_ft_v = shape_value(best_ft, c160, f160)
        fields.vor_base_ft[ft, ff, 0] = best_ft
        ub_ft = best_ft
        for k in range(1, VORONOI_PINCER_K + 1):
            sh = fields.vor_base_up[ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * k), ff]
            v = shape_value(sh, c160, f160)
            if v > best_ft_v:
                best_ft_v, best_ft = v, sh
            fields.vor_base_ft[ft, ff, k] = best_ft
            ub_ft = ti.max(ub_ft, best_ft)
        fields.vor_base_ft_ub[ft, ff] = ub_ft
        fields.vor_sd_ff_ub[ft, ff] = ub_ft
        fields.vor_su_ub[ft, ff] = ub_ft

        best_ff = fields.vor_base_up[ft, ff]
        best_ff_v = shape_value(best_ff, c160, f160)
        fields.vor_base_ff[ft, ff, 0] = best_ff
        ub_ff = best_ff
        for k in range(1, VORONOI_PINCER_K + 1):
            sh = fields.vor_base_up[ft, ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * k)]
            v = shape_value(sh, c160, f160)
            if v > best_ff_v:
                best_ff_v, best_ff = v, sh
            fields.vor_base_ff[ft, ff, k] = best_ff
            ub_ff = ti.max(ub_ff, best_ff)
        fields.vor_base_ff_ub[ft, ff] = ub_ff
        fields.vor_sd_ft_ub[ft, ff] = ub_ff

        # Per-k 2D Step-Up envelope (component-wise max) + single real (a*, b*) witness for O(K) lossless Step-Up.
        for k in range(1, VORONOI_PINCER_K + 1):
            k_ub = ti.Vector([0.0, 0.0, 0.0, 0.0])
            k_win = ti.Vector([0.0, 0.0, 0.0, 0.0])
            k_win_v = ti.f32(-1.0)
            k_a = ti.i32(0)
            for a in range(k + 1):
                b = k - a
                sh = fields.vor_base_up[
                    ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * a),
                    ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b),
                ]
                k_ub = ti.max(k_ub, sh)
                v = shape_value(sh, c160, f160)
                if v > k_win_v:
                    k_win_v, k_win, k_a = v, sh, a
            fields.vor_su_k_ub[ft, ff, k] = k_ub
            fields.vor_su_k_win[ft, ff, k] = k_win
            fields.vor_su_k_a[ft, ff, k] = k_a
    for ft in range(GRID_SIZE):
        cur = fields.vor_sd_ff_ub[ft, 0]
        for ff in range(1, GRID_SIZE):
            cur = ti.max(cur, fields.vor_sd_ff_ub[ft, ff])
            fields.vor_sd_ff_ub[ft, ff] = cur
        # In-place ascending `ff` scan reads only unmodified `ff + 3*b >= ff` entries: race-free 2D Step-Up envelope.
        for ff in range(GRID_SIZE):
            su = fields.vor_su_ub[ft, ff]
            for b in range(1, VORONOI_PINCER_K + 1):
                su = ti.max(su, fields.vor_su_ub[ft, ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b)])
            fields.vor_su_ub[ft, ff] = su
    for ff in range(GRID_SIZE):
        cur = fields.vor_sd_ft_ub[0, ff]
        for ft in range(1, GRID_SIZE):
            cur = ti.max(cur, fields.vor_sd_ft_ub[ft, ff])
            fields.vor_sd_ft_ub[ft, ff] = cur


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
        fields.vor_u_alive[u] = 0
        if has_great != 0:
            fields.vor_great[u] = ti.Vector([great_in[u, 0], great_in[u, 1], great_in[u, 2], great_in[u, 3]])


@ti.kernel
def upload_voronoi_vertices_kernel(
    n_u: ti.i32,
    n_j: ti.i32,
    rel_in: ti.types.ndarray(dtype=ti.f32, ndim=2),
    val_in: ti.types.ndarray(dtype=ti.f32, ndim=1),
    p1_in: ti.types.ndarray(dtype=ti.f32, ndim=1),
    p2_in: ti.types.ndarray(dtype=ti.f32, ndim=1),
):
    for u, k in ti.ndrange(n_u, n_j):
        fields.vor_rel[u, k] = rel_in[u, k]
    for k in range(n_j):
        fields.vor_val[k] = val_in[k]
        fields.vor_p1[k] = p1_in[k]
        fields.vor_p2[k] = p2_in[k]


@ti.func
def _reset_voronoi_subboxes(n_j: ti.i32, do_sub: ti.i32, pincer: ti.template()):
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
            if ti.static(pincer):
                fields.vor_b_pmn[b, 0] = MAX_STAT
                fields.vor_b_pmn[b, 1] = MAX_STAT


@ti.kernel
def pincer_prep_kernel(
    meta: ti.types.vector(3, ti.i32),
    lams: ti.types.ndarray(dtype=ti.f32, ndim=2),
    mus: ti.types.ndarray(dtype=ti.f32, ndim=2),
    v_elem: ti.types.ndarray(dtype=ti.f32, ndim=2),
    v_free: ti.types.ndarray(dtype=ti.f32, ndim=2),
    cost_e: ti.types.ndarray(dtype=ti.f32, ndim=2),
    cost_f: ti.types.ndarray(dtype=ti.f32, ndim=2),
):
    """Reset Voronoi output tables and upload FG Pincer 10-price dual tables in one GPU launch."""
    n_j, do_sub, do_timing = meta[0], meta[1], meta[2]
    for m in range(n_j):
        fields.vor_v_wsl[m] = VORONOI_NEG_INF
        fields.vor_v_wpt[m] = ti.Vector([0, 0, 0])
        fields.vor_v_wpre[m] = ti.Vector([0, 0])
        fields.vor_v_wk[m] = ti.Vector([GEM_BUDGET, GEM_BUDGET])
        fields.vor_p1[m] = lams[m, 1]
        fields.vor_p2[m] = lams[m, 2]
        fields.vor_p3[m] = lams[m, 3]
        fields.vor_p4[m] = lams[m, 4]
        fields.vor_m3[m] = mus[m, 3]
        fields.vor_m4[m] = mus[m, 4]
    _reset_voronoi_subboxes(n_j, do_sub, True)
    if do_timing != 0:
        for cell, d in ti.ndrange(GRID_SIZE * GRID_SIZE, 6):
            fields.vor_timing_cells[cell, d] = MAX_STAT + 1 if d < 4 else 0
    for j, k in ti.ndrange(n_j, GEM_BUDGET + 1):
        fields.vor_v_elem[j, k] = v_elem[j, k]
        fields.vor_v_free[j, k] = v_free[j, k]
    for ax, k in ti.ndrange(VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1):
        fields.vor_cost_e[ax, k] = cost_e[ax, k]
        fields.vor_cost_f[ax, k] = cost_f[ax, k]
    for k in range(VORONOI_PINCER_K + 1):
        mn_c = ti.f32(1.0e18)
        for a in range(k + 1):
            b = k - a
            mn_c = ti.min(mn_c, ti.min(cost_e[a, b], cost_f[a, b]))
        fields.vor_min_cost_e[k] = mn_c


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
    _reset_voronoi_subboxes(n_j, do_sub, False)


_WITNESS_SCAN = 0
_WITNESS_TIEBREAK = 1
_WITNESS_EXTRACT = 2


@ti.func
def _reset_chunk_witnesses(n_j: ti.i32):
    """Reset per-chunk witness scratch for vertices 0..n_j-1."""
    for m in range(n_j):
        fields.vor_c_wsl[m] = -2147483647
        fields.vor_c_wtid[m] = 2147483647
        fields.vor_c_wtie[m] = -2147483647
        fields.vor_c_need[m] = 0
    for _ in range(1):
        fields.vor_c_any_need[0] = 0
        fields.vor_c_min_sl[0] = 2147483647


@ti.func
def _record_chunk_witness(m: ti.i32, tid: ti.i32, sl_m_i: ti.i32):
    """Track chunk-local max slack and winning tid for vertex m, flagging exact ties."""
    if sl_m_i > fields.vor_v_wsl[m] and sl_m_i >= fields.vor_c_wsl[m]:
        prev = ti.atomic_max(fields.vor_c_wsl[m], sl_m_i)
        if sl_m_i > prev:
            fields.vor_c_wtid[m] = tid
        elif sl_m_i == prev and sl_m_i > fields.vor_c_wtie[m]:
            ti.atomic_max(fields.vor_c_wtie[m], sl_m_i)


@ti.func
def _flag_witness_tiebreak(m: ti.i32, c_sl: ti.i32):
    """Schedule vertex m for deterministic minimum-tid tie-breaking and track minimum tied slack."""
    fields.vor_c_wtid[m] = 2147483647
    fields.vor_c_need[m] = 1
    ti.atomic_max(fields.vor_c_any_need[0], 1)
    ti.atomic_min(fields.vor_c_min_sl[0], c_sl)


@ti.func
def _update_scan_box(u: ti.i32, cm0: ti.i32, cm1: ti.i32, row_fm_lo: ti.i32, row_fm_hi: ti.i32):
    """Mark surface u alive and expand the surviving (CM, FM) bounding box."""
    fields.vor_u_alive[u] = 1
    if cm0 < fields.vor_box[0]:
        ti.atomic_min(fields.vor_box[0], cm0)
    if cm1 > fields.vor_box[1]:
        ti.atomic_max(fields.vor_box[1], cm1)
    if row_fm_lo < fields.vor_box[2]:
        ti.atomic_min(fields.vor_box[2], row_fm_lo)
    if row_fm_hi > fields.vor_box[3]:
        ti.atomic_max(fields.vor_box[3], row_fm_hi)


@ti.func
def _record_base_point(
    spec: VoronoiScanSpec,
    m_star: ti.i32,
    u: ti.i32,
    cm: ti.i32,
    fm: ti.i32,
    mm: ti.types.vector(4, ti.i32),
    req: ti.f32,
):
    """Update Base Voronoi piece and optional 8x8 sub-box bounds for one surviving point."""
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
    cm_f, fm_f = ti.cast(cm, ti.f32), ti.cast(fm, ti.f32)
    for j in range(spec.n_j):
        bv = fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * fm_f
        sl_i = ti.cast(ti.min(2.0e9, (bv - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
        if sl_i > fields.vor_v_sl[m_star, j]:
            ti.atomic_max(fields.vor_v_sl[m_star, j], sl_i)
        if spec.do_sub != 0 and sl_i > fields.vor_b_sl[bid, j]:
            ti.atomic_max(fields.vor_b_sl[bid, j], sl_i)


@ti.func
def _voronoi_scan_row(
    spec: VoronoiScanSpec,
    tid: ti.i32,
    mode: ti.template(),
    target_m: ti.i32,
    target_sl: ti.i32,
) -> ti.i32:
    """Evaluate one Base (u, cm) row in scan, tie-break, or witness-extract mode."""
    n_cm = spec.max_cm - spec.min_cm + 1
    u = tid // n_cm
    cm = spec.min_cm + (tid - u * n_cm)
    cm_f = ti.cast(cm, ti.f32)
    found = ti.i32(0)
    row_ok = ti.i32(1)
    sl_floor = ti.f32(0.0)
    if ti.static(mode == _WITNESS_TIEBREAK):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, fields.vor_c_min_sl[0]) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
        if fields.vor_u_alive[u] == 0 or cm < fields.vor_box[0] or cm > fields.vor_box[1]:
            row_ok = 0
    elif ti.static(mode == _WITNESS_EXTRACT):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, target_sl) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
    sh = fields.vor_eff[u]
    cv = fields.ref_cm_field[cm]
    al, be = sh[0] * cv + sh[2], sh[1] * cv + sh[3]
    if row_ok != 0:
        req_row = spec.threshold / (al * fields.ref_fm_field[spec.max_fm] + be) - 0.05 + sl_floor
        min_fm_f = ti.cast(spec.min_fm, ti.f32)
        for j in range(spec.n_j):
            if fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * min_fm_f < req_row:
                row_ok = 0
                break
    if row_ok != 0:
        mm = fields.vor_mm[u]
        row_fm_lo, row_fm_hi = MAX_STAT, -1
        prev_m, prev_sl = ti.i32(-1), ti.i32(-1)
        fm0 = spec.min_fm
        while fm0 <= spec.max_fm and found == 0:
            fm1 = ti.min(fm0 + 7, spec.max_fm)
            t_ok = ti.i32(1)
            if ti.static(mode == _WITNESS_TIEBREAK):
                if fm1 < fields.vor_box[2] or fm0 > fields.vor_box[3]:
                    t_ok = 0
            if t_ok != 0:
                req_t = spec.threshold / (al * fields.ref_fm_field[fm1] + be) - 0.05 + sl_floor
                fm0_f = ti.cast(fm0, ti.f32)
                for j in range(spec.n_j):
                    if fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * fm0_f < req_t:
                        t_ok = 0
                        break
            if t_ok != 0:
                for fm in range(fm0, fm1 + 1):
                    if found != 0:
                        break
                    req = spec.threshold / (al * fields.ref_fm_field[fm] + be) - 0.05
                    req_cut = req + sl_floor
                    fm_f = ti.cast(fm, ti.f32)
                    m_star, b_min, ok = ti.i32(0), ti.f32(1.0e18), ti.i32(1)
                    for jj in range(spec.n_j):
                        j = spec.n_j - 1 - jj
                        bv = fields.vor_val[j] + fields.vor_rel[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * fm_f
                        if bv < req_cut:
                            ok = 0
                            break
                        if bv < b_min:
                            b_min, m_star = bv, j
                    if ok == 0:
                        continue
                    sl_m_i = ti.cast(ti.min(2.0e9, (b_min - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
                    if ti.static(mode == _WITNESS_SCAN):
                        if fm < row_fm_lo:
                            row_fm_lo = fm
                        if fm > row_fm_hi:
                            row_fm_hi = fm
                        if m_star != prev_m or sl_m_i != prev_sl:
                            _record_chunk_witness(m_star, tid, sl_m_i)
                            prev_m, prev_sl = m_star, sl_m_i
                        _record_base_point(spec, m_star, u, cm, fm, mm, req)
                    elif ti.static(mode == _WITNESS_TIEBREAK):
                        if fields.vor_c_need[m_star] != 0 and sl_m_i == fields.vor_c_wsl[m_star]:
                            if tid < fields.vor_c_wtid[m_star]:
                                ti.atomic_min(fields.vor_c_wtid[m_star], tid)
                    else:
                        if m_star == target_m and sl_m_i == target_sl:
                            fields.vor_v_wsl[target_m] = target_sl
                            fields.vor_v_wpt[target_m] = ti.Vector([spec.u_offset + u, cm, fm])
                            found = 1
            fm0 += 8
        if ti.static(mode == _WITNESS_SCAN):
            if row_fm_hi >= 0:
                _update_scan_box(u, cm, cm, row_fm_lo, row_fm_hi)
    return found


@ti.kernel
def voronoi_scan_chunk_kernel(spec: VoronoiScanSpec):
    """Scan Base surfaces over [min_cm..max_cm] x [min_fm..max_fm] with deterministic minimum-(u, cm, fm) witnesses."""
    n_cm = spec.max_cm - spec.min_cm + 1
    n_tid = spec.n_u * n_cm
    _reset_chunk_witnesses(spec.n_j)
    for tid in range(n_tid):
        _voronoi_scan_row(spec, tid, _WITNESS_SCAN, 0, 0)
    for m in range(spec.n_j):
        c_sl = fields.vor_c_wsl[m]
        if c_sl > fields.vor_v_wsl[m]:
            w_tid = fields.vor_c_wtid[m]
            if fields.vor_c_wtie[m] < c_sl and w_tid < n_tid:
                if _voronoi_scan_row(spec, w_tid, _WITNESS_EXTRACT, m, c_sl) == 0:
                    _flag_witness_tiebreak(m, c_sl)
            else:
                _flag_witness_tiebreak(m, c_sl)
    for tid in range(n_tid * fields.vor_c_any_need[0]):
        _voronoi_scan_row(spec, tid, _WITNESS_TIEBREAK, 0, 0)
    for m in range(spec.n_j * fields.vor_c_any_need[0]):
        if fields.vor_c_need[m] != 0:
            w_tid = fields.vor_c_wtid[m]
            if w_tid < n_tid:
                _voronoi_scan_row(spec, w_tid, _WITNESS_EXTRACT, m, fields.vor_c_wsl[m])

@ti.func
def _pincer_tile_v_ok(j: ti.i32, tile: ti.types.vector(4, ti.i32), ft: ti.i32, ff: ti.i32) -> ti.i32:
    """True iff signed lambda[j] is sound across tile [cm0..cm1] x [fm0..fm1] at (ft, ff)."""
    ok = ti.i32(1)
    if (tile[0] <= 0 or tile[1] >= MAX_STAT) and fields.vor_p1[j] < 0.0:
        ok = 0
    if (tile[2] <= 0 or tile[3] >= MAX_STAT) and fields.vor_p2[j] < 0.0:
        ok = 0
    if (ft <= 0 or ft >= MAX_STAT) and fields.vor_p3[j] < 0.0:
        ok = 0
    if (ff <= 0 or ff >= MAX_STAT) and fields.vor_p4[j] < 0.0:
        ok = 0
    return ok


@ti.func
def _pincer_dual_sub(
    j: ti.i32, tile: ti.types.vector(4, ti.i32), ft: ti.i32, ff: ti.i32, pre_ft: ti.i32, pre_ff: ti.i32
) -> ti.f32:
    """Conservative 6-term dual subtraction over tile [cm0..cm1] x [fm0..fm1] at (ft, ff, pre_ft, pre_ff)."""
    cm_s = ti.cast(tile[0] if fields.vor_p1[j] >= 0.0 else tile[1], ti.f32)
    fm_s = ti.cast(tile[2] if fields.vor_p2[j] >= 0.0 else tile[3], ti.f32)
    return (
        fields.vor_p1[j] * cm_s + fields.vor_p2[j] * fm_s
        + fields.vor_p3[j] * ti.cast(ft, ti.f32) + fields.vor_p4[j] * ti.cast(ff, ti.f32)
        + fields.vor_m3[j] * ti.cast(pre_ft, ti.f32) + fields.vor_m4[j] * ti.cast(pre_ff, ti.f32)
    )

@ti.func
def _pincer_step_up(
    coords: ti.types.vector(4, ti.i32),  # ft, ff, cm, fm
    b0_vec: ti.types.vector(4, ti.f32),
    vals: ti.types.vector(6, ti.f32),  # cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s
    margin: ti.f32,
    g_ov_min: ti.i32,
) -> ti.types.vector(3, ti.i32):  # [pruned, ke_cap, kf_cap]
    """Exact 2D `(a FT, b FF)` + pure CM/FM Step-Up Base dominance over `a + b = k_st = 1..VORONOI_PINCER_K`."""
    ft, ff, cm, fm = coords[0], coords[1], coords[2], coords[3]
    cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s = vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
    ke_cap, kf_cap, pruned = ti.i32(GEM_BUDGET), ti.i32(GEM_BUDGET), ti.i32(0)
    cm_row, fm_row = VORONOI_PINCER_K + 1, VORONOI_PINCER_K + 2
    a_cap = (
        ti.min(VORONOI_PINCER_K, (MAX_STAT - ft + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER)
        if fields.vor_cost_e[1, 0] >= 0.0
        else VORONOI_PINCER_K
    )
    b_cap = (
        ti.min(VORONOI_PINCER_K, (MAX_STAT - ff + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER)
        if fields.vor_cost_e[0, 1] >= 0.0
        else VORONOI_PINCER_K
    )
    # O(1) sound upper-bound skip for each Step-Up axis (since cost_f >= cost_e >= 0 and b_lo_s >= 0).
    bp_su_ub = shape_value(fields.vor_su_ub[ft, ff], cv, fv) * 1.00001
    do_ab = ti.i32(1) if (
        (a_cap > 0 or b_cap > 0)
        and bp_su_ub > 0.0
        and _fg_base_dominates(phi_s, bp_su_ub, b_lo_s, b_hi_s, 0.0, c_psi_s, margin) != 0
    ) else ti.i32(0)
    bp_cm_ub = shape_value(b0_vec, fields.ref_cm_field[ti.min(MAX_STAT, cm + STAT_GEM_GAIN_NORMAL * VORONOI_PINCER_K)], fv) * 1.00001
    do_cm = ti.i32(1) if (
        cm < MAX_STAT
        and bp_cm_ub > 0.0
        and _fg_base_dominates(phi_s, bp_cm_ub, b_lo_s, b_hi_s, 0.0, c_psi_s, margin) != 0
    ) else ti.i32(0)
    bp_fm_ub = shape_value(b0_vec, cv, fields.ref_fm_field[ti.min(MAX_STAT, fm + STAT_GEM_GAIN_FEVER * VORONOI_PINCER_K)]) * 1.00001
    do_fm = ti.i32(1) if (
        fm < MAX_STAT
        and bp_fm_ub > 0.0
        and _fg_base_dominates(phi_s, bp_fm_ub, b_lo_s, b_hi_s, 0.0, c_psi_s, margin) != 0
    ) else ti.i32(0)
    if do_ab != 0 or do_cm != 0 or do_fm != 0:
        for k_st in range(1, VORONOI_PINCER_K + 1):
            if k_st - 1 >= ke_cap and k_st - 1 >= kf_cap:
                break
            if do_ab != 0:
                bp_k_ub = shape_value(fields.vor_su_k_ub[ft, ff, k_st], cv, fv) * 1.00001
                if bp_k_ub > 0.0 and _fg_base_dominates(
                    phi_s, bp_k_ub, b_lo_s, b_hi_s, fields.vor_min_cost_e[k_st], c_psi_s, margin
                ) != 0:
                    a_lo = ti.max(0, k_st - b_cap)
                    a_hi = ti.min(k_st, a_cap)
                    # O(1) real (a*, b*) witness short-circuit; falls back to exact a-scan only if needed.
                    a_w = fields.vor_su_k_a[ft, ff, k_st]
                    tested_w = ti.i32(-1)
                    if a_lo <= a_w <= a_hi:
                        tested_w = a_w
                        b_w = k_st - a_w
                        bp_w = shape_value(fields.vor_su_k_win[ft, ff, k_st], cv, fv) * 0.99999
                        if bp_w > 0.0:
                            if k_st - 1 < ke_cap and _fg_base_dominates(
                                phi_s, bp_w, b_lo_s, b_hi_s, fields.vor_cost_e[a_w, b_w], c_psi_s, margin
                            ) != 0:
                                if k_st <= g_ov_min:
                                    pruned = 1
                                ke_cap = k_st - 1
                            if k_st - 1 < kf_cap and _fg_base_dominates(
                                phi_s, bp_w, b_lo_s, b_hi_s, fields.vor_cost_f[a_w, b_w], c_psi_s, margin
                            ) != 0:
                                kf_cap = k_st - 1
                    if pruned == 0 and (k_st - 1 < ke_cap or k_st - 1 < kf_cap):
                        for a in range(a_lo, a_hi + 1):
                            if a == tested_w:
                                continue
                            b = k_st - a
                            nft = ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * a)
                            nff = ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b)
                            bpk = shape_value(fields.vor_base_up[nft, nff], cv, fv) * 0.99999
                            if bpk > 0.0:
                                if k_st - 1 < ke_cap and _fg_base_dominates(
                                    phi_s, bpk, b_lo_s, b_hi_s, fields.vor_cost_e[a, b], c_psi_s, margin
                                ) != 0:
                                    if k_st <= g_ov_min:
                                        pruned = 1
                                    ke_cap = k_st - 1
                                if k_st - 1 < kf_cap and _fg_base_dominates(
                                    phi_s, bpk, b_lo_s, b_hi_s, fields.vor_cost_f[a, b], c_psi_s, margin
                                ) != 0:
                                    kf_cap = k_st - 1
                            if pruned != 0 or (k_st - 1 >= ke_cap and k_st - 1 >= kf_cap):
                                break
            if pruned != 0:
                break
            if do_cm != 0:
                ncm = ti.min(MAX_STAT, cm + STAT_GEM_GAIN_NORMAL * k_st)
                bp_cm = shape_value(b0_vec, fields.ref_cm_field[ncm], fv) * 0.99999
                if bp_cm > 0.0:
                    if k_st - 1 < ke_cap and _fg_base_dominates(
                        phi_s, bp_cm, b_lo_s, b_hi_s, fields.vor_cost_e[cm_row, k_st], c_psi_s, margin
                    ) != 0:
                        if k_st <= g_ov_min:
                            pruned = 1
                        ke_cap = k_st - 1
                    if k_st - 1 < kf_cap and _fg_base_dominates(
                        phi_s, bp_cm, b_lo_s, b_hi_s, fields.vor_cost_f[cm_row, k_st], c_psi_s, margin
                    ) != 0:
                        kf_cap = k_st - 1
            if pruned == 0 and do_fm != 0:
                nfm = ti.min(MAX_STAT, fm + STAT_GEM_GAIN_FEVER * k_st)
                bp_fm = shape_value(b0_vec, cv, fields.ref_fm_field[nfm]) * 0.99999
                if bp_fm > 0.0:
                    if k_st - 1 < ke_cap and _fg_base_dominates(
                        phi_s, bp_fm, b_lo_s, b_hi_s, fields.vor_cost_e[fm_row, k_st], c_psi_s, margin
                    ) != 0:
                        if k_st <= g_ov_min:
                            pruned = 1
                        ke_cap = k_st - 1
                    if k_st - 1 < kf_cap and _fg_base_dominates(
                        phi_s, bp_fm, b_lo_s, b_hi_s, fields.vor_cost_f[fm_row, k_st], c_psi_s, margin
                    ) != 0:
                        kf_cap = k_st - 1
            if pruned != 0:
                break
    return ti.Vector([pruned, ke_cap, kf_cap])


@ti.func
def _step_down_d_start(
    ub_vec: ti.types.vector(4, ti.f32),
    vals: ti.types.vector(6, ti.f32),  # cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s
    margin: ti.f32,
    w_gain: ti.f32,
    lim: ti.i32,
) -> ti.i32:
    """O(1) sound lower bound on the first Step-Down step `d >= 1` able to dominate FG (returns `lim + 1` if impossible)."""
    d_start = ti.i32(1)
    if w_gain >= 0.0 and lim >= 1:
        bp_ub = shape_value(ub_vec, vals[0], vals[1]) * 1.00001
        b_use = vals[4] if vals[2] > bp_ub else vals[3]
        lhs0 = (vals[2] - bp_ub) * b_use - vals[5] + margin
        if lhs0 > 0.0:
            denom = bp_ub * w_gain
            if denom <= 0.0 or lhs0 > denom * ti.cast(lim, ti.f32) + 1.0e-2:
                d_start = lim + 1
            else:
                d_start = ti.max(1, ti.cast(lhs0 / denom, ti.i32))
                if d_start > 1 and lhs0 - denom * ti.cast(d_start - 1, ti.f32) <= 1.0e-2:
                    d_start -= 1
    return d_start


@ti.func
def _sd_cell_dominates(
    axis: ti.template(),
    ft_q: ti.i32,
    ff_q: ti.i32,
    r_lim: ti.i32,
    d_gain: ti.f32,
    r_cost: ti.f32,
    vals: ti.types.vector(6, ti.f32),
    margin: ti.f32,
) -> ti.i32:
    """O(1)-screened Step-Down check at `(ft_q, ff_q)` across `r = 0..r_lim` (uses `vor_base_{ft,ff}_ub` to skip `r>=1`)."""
    cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s = vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
    dom = ti.i32(0)
    sh0 = fields.vor_base_ft[ft_q, ff_q, 0] if ti.static(axis == 0) else fields.vor_base_ff[ft_q, ff_q, 0]
    bp0 = shape_value(sh0, cv, fv) * 0.99999
    if bp0 > 0.0 and _fg_base_dominates(phi_s, bp0, b_lo_s, b_hi_s, -d_gain, c_psi_s, margin) != 0:
        dom = 1
    elif r_lim >= 1:
        ub = fields.vor_base_ft_ub[ft_q, ff_q] if ti.static(axis == 0) else fields.vor_base_ff_ub[ft_q, ff_q]
        bp_ub = shape_value(ub, cv, fv) * 1.00001
        if bp_ub > 0.0 and _fg_base_dominates(phi_s, bp_ub, b_lo_s, b_hi_s, -(d_gain - r_cost), c_psi_s, margin) != 0:
            prev_sh = sh0
            for r in range(1, r_lim + 1):
                sh = fields.vor_base_ft[ft_q, ff_q, r] if ti.static(axis == 0) else fields.vor_base_ff[ft_q, ff_q, r]
                if sh[0] == prev_sh[0] and sh[1] == prev_sh[1] and sh[2] == prev_sh[2] and sh[3] == prev_sh[3]:
                    continue
                prev_sh = sh
                bpd = shape_value(sh, cv, fv) * 0.99999
                if bpd > 0.0 and _fg_base_dominates(
                    phi_s, bpd, b_lo_s, b_hi_s, -(d_gain - ti.cast(r, ti.f32) * r_cost), c_psi_s, margin
                ) != 0:
                    dom = 1
                    break
    return dom


@ti.func
def _pincer_step_down(
    coords: ti.types.vector(4, ti.i32),  # ft, ff, min_ft, min_ff
    vals: ti.types.vector(6, ti.f32),  # cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s
    gains: ti.types.vector(5, ti.f32),  # margin, w_ov_m_ff, w_ov_m_ft, w_ov_m_ff_pos, w_ov_m_ft_pos
    g_ov_min: ti.i32,
    axis_mask: ti.i32,  # bit 0: ft, bit 1: ff
) -> ti.types.vector(2, ti.i32):
    """Exact Step-Down + Reallocate Base dominance on active `axis_mask` axes (including `MAX_STAT = 160` via modular
    3-residue dominance), with O(1) upper-bound start skip and O(1) per-cell `r>=1` skip."""
    ft, ff, min_ft, min_ff = coords[0], coords[1], coords[2], coords[3]
    margin, w_ov_m_ff, w_ov_m_ft, w_ov_m_ff_pos, w_ov_m_ft_pos = gains[0], gains[1], gains[2], gains[3], gains[4]
    r_ft_cap = (MAX_STAT - ft + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
    r_ff_cap = (MAX_STAT - ff + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER

    pre_ff = min_ff
    b_lim = (ff - min_ff) // STAT_GEM_GAIN_FEVER
    if (axis_mask & 2) != 0 and b_lim >= 1 and (ff < MAX_STAT or w_ov_m_ff >= 0.0):
        d_ff0 = _step_down_d_start(fields.vor_sd_ff_ub[ft, ff], vals, margin, w_ov_m_ff, b_lim)
        if ff < MAX_STAT:
            for d_ff in range(d_ff0, b_lim + 1):
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ff + g_ov_min, r_ft_cap))
                if _sd_cell_dominates(
                    0, ft, ff - STAT_GEM_GAIN_FEVER * d_ff, r_lim,
                    ti.cast(d_ff, ti.f32) * w_ov_m_ff, w_ov_m_ft_pos, vals, margin,
                ) != 0:
                    pre_ff = ti.max(pre_ff, ff - STAT_GEM_GAIN_FEVER * (d_ff - 1))
                    break
        else:
            for d_ff in range(d_ff0, b_lim + 1):
                ff_t = MAX_STAT - STAT_GEM_GAIN_FEVER * d_ff
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ff + g_ov_min, r_ft_cap))
                all_r = ti.i32(1)
                for off in range(STAT_GEM_GAIN_FEVER):
                    if _sd_cell_dominates(
                        0, ft, ff_t + off, r_lim,
                        ti.cast(d_ff, ti.f32) * w_ov_m_ff, w_ov_m_ft_pos, vals, margin,
                    ) == 0:
                        all_r = 0
                        break
                if all_r != 0:
                    pre_ff = ti.max(pre_ff, ff_t + 1)
                    break

    pre_ft = min_ft
    a_lim = (ft - min_ft) // STAT_GEM_GAIN_FEVER
    if (axis_mask & 1) != 0 and a_lim >= 1 and (ft < MAX_STAT or w_ov_m_ft >= 0.0):
        d_ft0 = _step_down_d_start(fields.vor_sd_ft_ub[ft, ff], vals, margin, w_ov_m_ft, a_lim)
        if ft < MAX_STAT:
            for d_ft in range(d_ft0, a_lim + 1):
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ft + g_ov_min, r_ff_cap))
                if _sd_cell_dominates(
                    1, ft - STAT_GEM_GAIN_FEVER * d_ft, ff, r_lim,
                    ti.cast(d_ft, ti.f32) * w_ov_m_ft, w_ov_m_ff_pos, vals, margin,
                ) != 0:
                    pre_ft = ti.max(pre_ft, ft - STAT_GEM_GAIN_FEVER * (d_ft - 1))
                    break
        else:
            for d_ft in range(d_ft0, a_lim + 1):
                ft_t = MAX_STAT - STAT_GEM_GAIN_FEVER * d_ft
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ft + g_ov_min, r_ff_cap))
                all_r = ti.i32(1)
                for off in range(STAT_GEM_GAIN_FEVER):
                    if _sd_cell_dominates(
                        1, ft_t + off, ff, r_lim,
                        ti.cast(d_ft, ti.f32) * w_ov_m_ft, w_ov_m_ff_pos, vals, margin,
                    ) == 0:
                        all_r = 0
                        break
                if all_r != 0:
                    pre_ft = ti.max(pre_ft, ft_t + 1)
                    break
    return ti.Vector([pre_ft, pre_ff])


@ti.func
def _pincer_tile_dual_k0(
    spec: VoronoiPincerSpec,
    is_point: ti.template(),
    ft: ti.i32,
    ff: ti.i32,
    row_lin: ti.types.vector(6, ti.f32),  # al, be, ga_r, gb_r, b0_a, b0_b
    tile: ti.types.vector(4, ti.i32),
    sl_floor: ti.f32,
) -> ti.types.vector(7, ti.f32):
    """Sound Dual + k=0 Base screen over tile [cm0..cm1] x [fm0..fm1]; returns [alive, b_hi, g_ov_min, req, phi_hi, c_psi_lo, fv0]."""
    fv0 = fields.ref_fm_field[tile[2]]
    fv1 = fv0
    fg = fv0
    if ti.static(not is_point):
        fv1 = fields.ref_fm_field[tile[3]]
        fg = fv0 if spec.c_pp >= 0.0 else fv1
    phi_hi = row_lin[0] * fv1 + row_lin[1]
    c_psi_lo = spec.c_pp * (row_lin[2] * fg + row_lin[3])
    req_t = (spec.threshold + c_psi_lo) / phi_hi - 0.05
    req_cut = req_t + sl_floor
    req_m = req_t - 0.05
    ft_f, ff_f = ti.cast(ft, ti.f32), ti.cast(ff, ti.f32)
    mft_f, mff_f = ti.cast(spec.min_ft, ti.f32), ti.cast(spec.min_ff, ti.f32)
    cm0_f = ti.cast(tile[0], ti.f32)
    cm1_f = cm0_f
    fm0_f = ti.cast(tile[2], ti.f32)
    fm1_f = fm0_f
    if ti.static(not is_point):
        cm1_f = ti.cast(tile[1], ti.f32)
        fm1_f = ti.cast(tile[3], ti.f32)
    cm_bd = ti.i32(1) if (tile[0] <= 0 or tile[1] >= MAX_STAT) else ti.i32(0)
    fm_bd = ti.i32(1) if (tile[2] <= 0 or tile[3] >= MAX_STAT) else ti.i32(0)
    ft_bd = ti.i32(1) if (ft <= 0 or ft >= MAX_STAT) else ti.i32(0)
    ff_bd = ti.i32(1) if (ff <= 0 or ff >= MAX_STAT) else ti.i32(0)
    alive, b_hi, g_ov_min = ti.f32(1.0), ti.f32(1.0e18), ti.i32(0)
    for jj in range(spec.n_j):
        j = spec.n_j - 1 - jj
        p1, p2, p3, p4 = fields.vor_p1[j], fields.vor_p2[j], fields.vor_p3[j], fields.vor_p4[j]
        if (cm_bd != 0 and p1 < 0.0) or (fm_bd != 0 and p2 < 0.0) or (ft_bd != 0 and p3 < 0.0) or (ff_bd != 0 and p4 < 0.0):
            continue
        cm_s, fm_s = cm0_f, fm0_f
        if ti.static(not is_point):
            if p1 < 0.0:
                cm_s = cm1_f
            if p2 < 0.0:
                fm_s = fm1_f
        sub_j = p1 * cm_s + p2 * fm_s + p3 * ft_f + p4 * ff_f + fields.vor_m3[j] * mft_f + fields.vor_m4[j] * mff_f
        v90 = fields.vor_v_elem[j, GEM_BUDGET]
        bv = v90 - sub_j
        if bv < req_cut:
            alive = 0.0
            break
        if bv < b_hi:
            b_hi = bv
        if req_t > 0.05:
            v0 = fields.vor_v_elem[j, 0]
            bv0 = v0 - sub_j
            if bv0 < req_m:
                slope = (v90 - v0) * ti.f32(1.0 / GEM_BUDGET)
                k_est = ti.min(
                    VORONOI_PINCER_K,
                    ti.cast((req_m - bv0) / ti.max(slope, ti.f32(1.0e-6)), ti.i32) + 1,
                )
                while k_est > 0 and (fields.vor_v_elem[j, k_est - 1] - sub_j) >= req_m:
                    k_est -= 1
                if k_est > g_ov_min:
                    g_ov_min = k_est
    if alive > 0.5:
        phi_s = phi_hi * 1.00001
        c_psi_s = c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001)
        b_lo_s, b_hi_s = ti.max(ti.f32(0.0), req_t - 0.1), b_hi + 0.1
        bp0 = (row_lin[4] * fv0 + row_lin[5]) * 0.99999
        if bp0 > 0.0 and _fg_base_dominates(phi_s, bp0, b_lo_s, b_hi_s, 0.0, c_psi_s, spec.margin) != 0:
            alive = 0.0
    return ti.Vector([alive, b_hi, ti.cast(g_ov_min, ti.f32), req_t, phi_hi, c_psi_lo, fv0])


@ti.func
def _pincer_tile_step_up(
    spec: VoronoiPincerSpec,
    ft: ti.i32,
    ff: ti.i32,
    b0_vec: ti.types.vector(4, ti.f32),
    tile: ti.types.vector(4, ti.i32),
    tinfo: ti.types.vector(7, ti.f32),
) -> ti.i32:
    """Sound tile-level Step-Up + `(ke_cap, kf_cap)` check, reusing `tinfo` from `_pincer_tile_dual_k0`."""
    b_hi, g_ov_min, req_t, phi_hi, c_psi_lo = tinfo[1], ti.cast(tinfo[2], ti.i32), tinfo[3], tinfo[4], tinfo[5]
    t_vals = ti.Vector([
        fields.ref_cm_field[tile[0]], fields.ref_fm_field[tile[2]], phi_hi * 1.00001,
        ti.max(ti.f32(0.0), req_t - 0.1), b_hi + 0.1, c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001),
    ])
    step_res = _pincer_step_up(ti.Vector([ft, ff, tile[0], tile[2]]), b0_vec, t_vals, spec.margin, g_ov_min)
    alive = ti.i32(1)
    if step_res[0] != 0:
        alive = 0
    else:
        ke_cap, kf_cap = step_res[1], step_res[2]
        for jj in range(spec.n_j):
            j = spec.n_j - 1 - jj
            if _pincer_tile_v_ok(j, tile, ft, ff) == 0:
                continue
            sub_j = _pincer_dual_sub(j, tile, ft, ff, spec.min_ft, spec.min_ff)
            if ti.min(fields.vor_v_elem[j, ke_cap], fields.vor_v_free[j, kf_cap]) - sub_j < req_t:
                alive = 0
                break
    return alive


@ti.func
def _record_pincer_subboxes(
    spec: VoronoiPincerSpec,
    do_timing: ti.template(),
    m_star: ti.i32,
    tile: ti.types.vector(4, ti.i32),
    cell_i: ti.types.vector(6, ti.i32),
    req: ti.f32,
):
    """Record sound sub-box slacks/caps/mins for tile `[cm0..cm1] x [fm0..fm1]` (`read_pincer_kernel` reduces `b -> v`)."""
    cm0, cm1, fm0, fm1 = tile[0], tile[1], tile[2], tile[3]
    ft, ff, pre_ft, pre_ff, ke_cap, kf_cap = cell_i[0], cell_i[1], cell_i[2], cell_i[3], cell_i[4], cell_i[5]
    if ti.static(do_timing):
        timing = ft * GRID_SIZE + ff
        lower, upper = ti.Vector([pre_ft, pre_ff, cm0, fm0]), ti.Vector([cm1, fm1])
        for d in ti.static(range(4)):
            if lower[d] < fields.vor_timing_cells[timing, d]:
                ti.atomic_min(fields.vor_timing_cells[timing, d], lower[d])
        for d in ti.static(range(2)):
            if upper[d] > fields.vor_timing_cells[timing, d + 4]:
                ti.atomic_max(fields.vor_timing_cells[timing, d + 4], upper[d])
    cb0 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (cm0 - spec.cm_lo) // spec.cm_step))
    cb1 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (cm1 - spec.cm_lo) // spec.cm_step))
    fb0 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (fm0 - spec.fm_lo) // spec.fm_step))
    fb1 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (fm1 - spec.fm_lo) // spec.fm_step))
    for cb in range(cb0, cb1 + 1):
        for fb in range(fb0, fb1 + 1):
            bid = m_star * VORONOI_SUB_BINS + cb * VORONOI_SUB_SIDE + fb
            if cm1 > fields.vor_b_cp[bid, 1]:
                ti.atomic_max(fields.vor_b_cp[bid, 1], cm1)
            if fm1 > fields.vor_b_cp[bid, 2]:
                ti.atomic_max(fields.vor_b_cp[bid, 2], fm1)
            if ft > fields.vor_b_cp[bid, 3]:
                ti.atomic_max(fields.vor_b_cp[bid, 3], ft)
            if ff > fields.vor_b_cp[bid, 4]:
                ti.atomic_max(fields.vor_b_cp[bid, 4], ff)
            if cm0 < fields.vor_b_mn[bid, 0]:
                ti.atomic_min(fields.vor_b_mn[bid, 0], cm0)
            if fm0 < fields.vor_b_mn[bid, 1]:
                ti.atomic_min(fields.vor_b_mn[bid, 1], fm0)
            if ft < fields.vor_b_mn[bid, 2]:
                ti.atomic_min(fields.vor_b_mn[bid, 2], ft)
            if ff < fields.vor_b_mn[bid, 3]:
                ti.atomic_min(fields.vor_b_mn[bid, 3], ff)
            if pre_ft < fields.vor_b_pmn[bid, 0]:
                ti.atomic_min(fields.vor_b_pmn[bid, 0], pre_ft)
            if pre_ff < fields.vor_b_pmn[bid, 1]:
                ti.atomic_min(fields.vor_b_pmn[bid, 1], pre_ff)
            for j in range(spec.n_j):
                sl_i = ti.i32(VORONOI_POS_INF)
                if _pincer_tile_v_ok(j, tile, ft, ff) != 0:
                    v_top = ti.min(fields.vor_v_elem[j, ke_cap], fields.vor_v_free[j, kf_cap])
                    bv = v_top - _pincer_dual_sub(j, tile, ft, ff, pre_ft, pre_ff)
                    sl_i = ti.cast(ti.min(1.9e9, (bv - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
                if sl_i > fields.vor_b_sl[bid, j]:
                    ti.atomic_max(fields.vor_b_sl[bid, j], sl_i)


@ti.func
def _pincer_eval_tile(
    spec: VoronoiPincerSpec,
    do_timing: ti.template(),
    is_point: ti.template(),
    mode: ti.template(),
    tid: ti.i32,
    u: ti.i32,
    ft: ti.i32,
    ff: ti.i32,
    tile: ti.types.vector(4, ti.i32),
    cv0: ti.f32,
    b0_vec: ti.types.vector(4, ti.f32),
    tinfo: ti.types.vector(7, ti.f32),
    sd_gains: ti.types.vector(5, ti.f32),
    sl_floor: ti.f32,
    target_m: ti.i32,
    target_sl: ti.i32,
) -> ti.types.vector(4, ti.i32):
    """Evaluate a 1x1 point or coarse sub-tile via Step-Up, Step-Down, and vertex minimization; returns `[pt_alive, found, m_star, sl_m_i]`."""
    b_hi, g_ov_min, req, phi_hi, c_psi_lo, fv0 = tinfo[1], ti.cast(tinfo[2], ti.i32), tinfo[3], tinfo[4], tinfo[5], tinfo[6]
    vals = ti.Vector([
        cv0, fv0, phi_hi * 1.00001,
        ti.max(ti.f32(0.0), req - 0.1), b_hi + 0.1, c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001),
    ])
    pt_alive, found, out_m, out_sl = ti.i32(0), ti.i32(0), ti.i32(-1), ti.i32(-1)
    step_res = _pincer_step_up(ti.Vector([ft, ff, tile[0], tile[2]]), b0_vec, vals, spec.margin, g_ov_min)
    if step_res[0] == 0:
        ke_cap, kf_cap = step_res[1], step_res[2]
        pre_ft, pre_ff = spec.min_ft, spec.min_ff
        if spec.need_pre != 0:
            pre_pair = _pincer_step_down(
                ti.Vector([ft, ff, spec.min_ft, spec.min_ff]), vals, sd_gains, g_ov_min, spec.need_pre
            )
            pre_ft, pre_ff = pre_pair[0], pre_pair[1]
        ft_f, ff_f = ti.cast(ft, ti.f32), ti.cast(ff, ti.f32)
        pft_f, pff_f = ti.cast(pre_ft, ti.f32), ti.cast(pre_ff, ti.f32)
        cm0_f = ti.cast(tile[0], ti.f32)
        cm1_f = cm0_f
        fm0_f = ti.cast(tile[2], ti.f32)
        fm1_f = fm0_f
        if ti.static(not is_point):
            cm1_f = ti.cast(tile[1], ti.f32)
            fm1_f = ti.cast(tile[3], ti.f32)
        cm_bd = ti.i32(1) if (tile[0] <= 0 or tile[1] >= MAX_STAT) else ti.i32(0)
        fm_bd = ti.i32(1) if (tile[2] <= 0 or tile[3] >= MAX_STAT) else ti.i32(0)
        ft_bd = ti.i32(1) if (ft <= 0 or ft >= MAX_STAT) else ti.i32(0)
        ff_bd = ti.i32(1) if (ff <= 0 or ff >= MAX_STAT) else ti.i32(0)
        req_cut = req + sl_floor
        m_star, b_min, ok2 = ti.i32(0), ti.f32(1.0e18), ti.i32(1)
        for jj in range(spec.n_j):
            j = spec.n_j - 1 - jj
            p1, p2, p3, p4 = fields.vor_p1[j], fields.vor_p2[j], fields.vor_p3[j], fields.vor_p4[j]
            if (cm_bd != 0 and p1 < 0.0) or (fm_bd != 0 and p2 < 0.0) or (ft_bd != 0 and p3 < 0.0) or (ff_bd != 0 and p4 < 0.0):
                continue
            cm_s, fm_s = cm0_f, fm0_f
            if ti.static(not is_point):
                if p1 < 0.0:
                    cm_s = cm1_f
                if p2 < 0.0:
                    fm_s = fm1_f
            sub_j = p1 * cm_s + p2 * fm_s + p3 * ft_f + p4 * ff_f + fields.vor_m3[j] * pft_f + fields.vor_m4[j] * pff_f
            v_top = ti.min(fields.vor_v_elem[j, ke_cap], fields.vor_v_free[j, kf_cap])
            bv = v_top - sub_j
            if bv < req_cut:
                ok2 = 0
                break
            if bv < b_min:
                b_min, m_star = bv, j
        if ok2 != 0:
            pt_alive = 1
            sl_m_i = ti.cast(ti.min(1.9e9, (b_min - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
            out_m, out_sl = m_star, sl_m_i
            if ti.static(mode == _WITNESS_SCAN):
                if spec.do_sub != 0:
                    _record_pincer_subboxes(
                        spec, do_timing, m_star, tile, ti.Vector([ft, ff, pre_ft, pre_ff, ke_cap, kf_cap]), req
                    )
            elif ti.static(mode == _WITNESS_TIEBREAK):
                if fields.vor_c_need[m_star] != 0 and sl_m_i == fields.vor_c_wsl[m_star]:
                    if tid < fields.vor_c_wtid[m_star]:
                        ti.atomic_min(fields.vor_c_wtid[m_star], tid)
            else:
                if m_star == target_m and sl_m_i == target_sl:
                    w_pft, w_pff = pre_ft, pre_ff
                    if spec.need_pre != 3:
                        wp_pair = _pincer_step_down(
                            ti.Vector([ft, ff, spec.min_ft, spec.min_ff]),
                            vals, sd_gains, g_ov_min, 3 - spec.need_pre,
                        )
                        w_pft = ti.max(w_pft, wp_pair[0])
                        w_pff = ti.max(w_pff, wp_pair[1])
                    fields.vor_v_wsl[target_m] = target_sl
                    fields.vor_v_wpt[target_m] = ti.Vector([spec.u_offset + u, tile[1], tile[3]])
                    fields.vor_v_wpre[target_m] = ti.Vector([w_pft, w_pff])
                    fields.vor_v_wk[target_m] = ti.Vector([ke_cap, kf_cap])
                    found = 1
    return ti.Vector([pt_alive, found, out_m, out_sl])


@ti.func
def _pincer_scan_row(
    spec: VoronoiPincerSpec,
    do_timing: ti.template(),
    is_unit_stride: ti.template(),
    tid: ti.i32,
    mode: ti.template(),
    target_m: ti.i32,
    target_sl: ti.i32,
    spans: ti.types.ndarray(dtype=ti.i32, ndim=2),
) -> ti.i32:
    """Evaluate one Pincer (u, cm-strip) row in scan, tie-break, or witness-extract mode."""
    stride = ti.i32(1)
    n_cm = spec.max_cm - spec.min_cm + 1
    tile_span = ti.i32(8)
    if ti.static(not is_unit_stride):
        stride = spec.stride
        n_cm = (spec.max_cm - spec.min_cm) // stride + 1
        tile_span = 8 * stride
    f_min, f_max = fields.ref_fm_field[spec.min_fm], fields.ref_fm_field[spec.max_fm]
    pos_c = ti.i32(1) if spec.c_pp >= 0.0 else ti.i32(0)
    sd_gains = ti.Vector([
        spec.margin, spec.w_ov_minus_ff, spec.w_ov_minus_ft, spec.w_ov_minus_ff_pos, spec.w_ov_minus_ft_pos,
    ])
    u = tid // n_cm
    cm0 = spec.min_cm + (tid - u * n_cm) * stride
    cm1 = cm0
    if ti.static(not is_unit_stride):
        cm1 = ti.min(cm0 + stride - 1, spec.max_cm)
    found, row_ok = ti.i32(0), ti.i32(1)
    fm_start, fm_end = spec.min_fm, spec.max_fm
    if ti.static(not is_unit_stride and mode == _WITNESS_SCAN):
        if spec.track_rows:
            span = spans[spec.u_offset + u, tid % n_cm]
            fm_start = ti.max(fm_start, span >> 8)
            fm_end = ti.min(fm_end, span & 255)
            if fm_start > fm_end:
                row_ok = 0
    sl_floor = ti.f32(0.0)
    if ti.static(mode == _WITNESS_TIEBREAK):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, fields.vor_c_min_sl[0]) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
        if fields.vor_u_alive[u] == 0 or cm1 < fields.vor_box[0] or cm0 > fields.vor_box[1]:
            row_ok = 0
    elif ti.static(mode == _WITNESS_EXTRACT):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, target_sl) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
    mm = fields.vor_mm[u]
    ft, ff = mm[0], mm[2]
    sh, sg = fields.vor_eff[u], fields.vor_great[u]
    cv0 = fields.ref_cm_field[cm0]
    cv1 = cv0
    cv_g = cv0
    if ti.static(not is_unit_stride):
        cv1 = fields.ref_cm_field[cm1]
        cv_g = cv0 if pos_c != 0 else cv1
    al, be = sh[0] * cv1 + sh[2], sh[1] * cv1 + sh[3]
    ga_r, gb_r = sg[0] * cv_g + sg[2], sg[1] * cv_g + sg[3]
    if row_ok != 0:
        row_tile = ti.Vector([cm0, cm1, spec.min_fm, spec.max_fm])
        req_row = (spec.threshold + spec.c_pp * (ga_r * (f_min if pos_c != 0 else f_max) + gb_r)) / (al * f_max + be) - 0.05 + sl_floor
        for j in range(spec.n_j):
            if _pincer_tile_v_ok(j, row_tile, ft, ff) == 0:
                continue
            if fields.vor_v_elem[j, GEM_BUDGET] - _pincer_dual_sub(j, row_tile, ft, ff, spec.min_ft, spec.min_ff) < req_row:
                row_ok = 0
                break
    if row_ok != 0:
        b0_vec = fields.vor_base_up[ft, ff]
        b0_a, b0_b = b0_vec[0] * cv0 + b0_vec[2], b0_vec[1] * cv0 + b0_vec[3]
        row_lin = ti.Vector([al, be, ga_r, gb_r, b0_a, b0_b])
        corner_lin = row_lin
        if ti.static(not is_unit_stride):
            if spec.do_sub == 0:
                corner_lin = ti.Vector([
                    al, be, sg[0] * cv1 + sg[2], sg[1] * cv1 + sg[3],
                    b0_vec[0] * cv1 + b0_vec[2], b0_vec[1] * cv1 + b0_vec[3],
                ])
        row_fm_lo, row_fm_hi = MAX_STAT, -1
        prev_m, prev_sl = ti.i32(-1), ti.i32(-1)
        fm0 = spec.min_fm + ((fm_start - spec.min_fm) // tile_span) * tile_span
        while fm0 <= fm_end and found == 0:
            fm1 = ti.min(fm0 + tile_span - 1, spec.max_fm)
            t_ok = ti.i32(1)
            if ti.static(mode == _WITNESS_TIEBREAK):
                if fm1 < fields.vor_box[2] or fm0 > fields.vor_box[3]:
                    t_ok = 0
            if t_ok != 0:
                ff0_v, ff1_v = fields.ref_fm_field[fm0], fields.ref_fm_field[fm1]
                phi_t_hi = al * ff1_v + be
                c_psi_t_lo = spec.c_pp * (ga_r * (ff0_v if pos_c != 0 else ff1_v) + gb_r)
                req_t = (spec.threshold + c_psi_t_lo) / phi_t_hi - 0.05
                req_t_cut = req_t + sl_floor
                blk_tile = ti.Vector([cm0, cm1, fm0, fm1])
                t_b_hi = ti.f32(1.0e18)
                for j in range(spec.n_j):
                    if _pincer_tile_v_ok(j, blk_tile, ft, ff) == 0:
                        continue
                    bv_t = fields.vor_v_elem[j, GEM_BUDGET] - _pincer_dual_sub(j, blk_tile, ft, ff, spec.min_ft, spec.min_ff)
                    if bv_t < req_t_cut:
                        t_ok = 0
                        break
                    if bv_t < t_b_hi:
                        t_b_hi = bv_t
                if t_ok != 0:
                    bp0_t_lo = (b0_a * ff0_v + b0_b) * 0.99999
                    c_psi_t_s = c_psi_t_lo * (0.99999 if c_psi_t_lo >= 0.0 else 1.00001)
                    if bp0_t_lo > 0.0 and _fg_base_dominates(
                        phi_t_hi * 1.00001, bp0_t_lo, ti.max(ti.f32(0.0), req_t - 0.1), t_b_hi + 0.1, 0.0, c_psi_t_s, spec.margin
                    ) != 0:
                        t_ok = 0
            if t_ok != 0:
                fm_a = ti.max(fm0, fm_start)
                while fm_a <= ti.min(fm1, fm_end) and found == 0:
                    fm_b = fm_a
                    if ti.static(not is_unit_stride):
                        fm_b = ti.min(fm_a + stride - 1, fm1)
                    tile = ti.Vector([cm0, cm1, fm_a, fm_b])
                    tinfo = _pincer_tile_dual_k0(spec, is_unit_stride, ft, ff, row_lin, tile, sl_floor)
                    if tinfo[0] >= 0.5:
                        res = ti.Vector([0, 0, -1, -1])
                        if ti.static(is_unit_stride):
                            res = _pincer_eval_tile(
                                spec, do_timing, True, mode, tid, u, ft, ff, tile, cv0, b0_vec, tinfo, sd_gains, sl_floor, target_m, target_sl
                            )
                        else:
                            if spec.do_sub == 0:
                                c_tile = ti.Vector([cm1, cm1, fm_b, fm_b])
                                c_tinfo = _pincer_tile_dual_k0(spec, True, ft, ff, corner_lin, c_tile, sl_floor)
                                if c_tinfo[0] >= 0.5:
                                    res = _pincer_eval_tile(
                                        spec, do_timing, True, mode, tid, u, ft, ff, c_tile, cv1, b0_vec, c_tinfo, sd_gains, sl_floor, target_m, target_sl
                                    )
                            else:
                                res = _pincer_eval_tile(
                                    spec, do_timing, False, mode, tid, u, ft, ff, tile, cv0, b0_vec, tinfo, sd_gains, sl_floor, target_m, target_sl
                                )
                        if res[1] != 0:
                            found = 1
                        if ti.static(mode == _WITNESS_SCAN):
                            pt_alive = res[0]
                            if pt_alive != 0:
                                if res[2] != prev_m or res[3] != prev_sl:
                                    _record_chunk_witness(res[2], tid, res[3])
                                    prev_m, prev_sl = res[2], res[3]
                            else:
                                if ti.static(not is_unit_stride):
                                    if spec.do_sub == 0:
                                        pt_alive = _pincer_tile_step_up(spec, ft, ff, b0_vec, tile, tinfo)
                            if pt_alive != 0:
                                if fm_a < row_fm_lo:
                                    row_fm_lo = fm_a
                                if fm_b > row_fm_hi:
                                    row_fm_hi = fm_b
                    fm_a += stride
            fm0 += tile_span
        if ti.static(mode == _WITNESS_SCAN):
            if row_fm_hi >= 0:
                _update_scan_box(u, cm0, cm1, row_fm_lo, row_fm_hi)
            if ti.static(not is_unit_stride):
                if spec.track_rows:
                    spans[spec.u_offset + u, tid % n_cm] = (row_fm_lo << 8) | ti.max(0, row_fm_hi)
    return found


@ti.kernel
def voronoi_pincer_chunk_kernel(
    spec: VoronoiPincerSpec, do_timing: ti.template(), is_unit_stride: ti.template(), spans: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Exact point-wise (`stride=1`) or sound tile-compacting (`stride>1`) GPU FG Pincer scan with deterministic witnesses."""
    n_cm = spec.max_cm - spec.min_cm + 1
    if ti.static(not is_unit_stride):
        n_cm = (spec.max_cm - spec.min_cm) // spec.stride + 1
    n_tid = spec.n_u * n_cm
    _reset_chunk_witnesses(spec.n_j)
    for tid in range(n_tid):
        _pincer_scan_row(spec, do_timing, is_unit_stride, tid, _WITNESS_SCAN, 0, 0, spans)
    for m in range(spec.n_j):
        c_sl = fields.vor_c_wsl[m]
        if c_sl > fields.vor_v_wsl[m]:
            w_tid = fields.vor_c_wtid[m]
            if fields.vor_c_wtie[m] < c_sl and w_tid < n_tid:
                if _pincer_scan_row(spec, do_timing, is_unit_stride, w_tid, _WITNESS_EXTRACT, m, c_sl, spans) == 0:
                    _flag_witness_tiebreak(m, c_sl)
            else:
                _flag_witness_tiebreak(m, c_sl)
    for tid in range(n_tid * fields.vor_c_any_need[0]):
        _pincer_scan_row(spec, do_timing, is_unit_stride, tid, _WITNESS_TIEBREAK, 0, 0, spans)
    for m in range(spec.n_j * fields.vor_c_any_need[0]):
        if fields.vor_c_need[m] != 0:
            w_tid = fields.vor_c_wtid[m]
            if w_tid < n_tid:
                _pincer_scan_row(spec, do_timing, is_unit_stride, w_tid, _WITNESS_EXTRACT, m, fields.vor_c_wsl[m], spans)

@ti.kernel
def read_voronoi_alive_kernel(cnt: ti.i32, alive_out: ti.types.ndarray(dtype=ti.i32, ndim=1)):
    for u in range(cnt):
        alive_out[u] = fields.vor_u_alive[u]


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


@ti.kernel
def read_pincer_kernel(
    meta: ti.types.vector(4, ti.i32),  # [n_j, do_sub, alive_cnt, do_timing]
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    v_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),  # [wpt(3), wpre(2), wk(2), cp(5), v_pmn(2)]
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),  # [b_cp(5), b_mn(4), b_pmn(2)]
    alive_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    timing_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Read back all FG Pincer Voronoi pieces, optional 8x8 sub-boxes, and final-chunk alive flags in one sync."""
    n_j, do_sub, alive_cnt = meta[0], meta[1], meta[2]
    for m, j in ti.ndrange(n_j, n_j):
        if do_sub != 0:
            mx = ti.i32(VORONOI_NEG_INF)
            b0 = m * VORONOI_SUB_BINS
            for k in range(VORONOI_SUB_BINS):
                v = fields.vor_b_sl[b0 + k, j]
                if v > mx:
                    mx = v
            sl_out[m, j] = mx
        else:
            sl_out[m, j] = fields.vor_v_wsl[m] if m == j else VORONOI_NEG_INF
    for m in range(n_j):
        pt, wp, wk = fields.vor_v_wpt[m], fields.vor_v_wpre[m], fields.vor_v_wk[m]
        v_meta_out[m, 0], v_meta_out[m, 1], v_meta_out[m, 2] = pt[0], pt[1], pt[2]
        v_meta_out[m, 3], v_meta_out[m, 4] = wp[0], wp[1]
        v_meta_out[m, 5], v_meta_out[m, 6] = wk[0], wk[1]
        if do_sub != 0:
            c1, c2, c3, c4 = ti.i32(0), ti.i32(0), ti.i32(0), ti.i32(0)
            p0, p1 = ti.i32(MAX_STAT), ti.i32(MAX_STAT)
            b0 = m * VORONOI_SUB_BINS
            for k in range(VORONOI_SUB_BINS):
                b = b0 + k
                c1 = ti.max(c1, fields.vor_b_cp[b, 1])
                c2 = ti.max(c2, fields.vor_b_cp[b, 2])
                c3 = ti.max(c3, fields.vor_b_cp[b, 3])
                c4 = ti.max(c4, fields.vor_b_cp[b, 4])
                p0 = ti.min(p0, fields.vor_b_pmn[b, 0])
                p1 = ti.min(p1, fields.vor_b_pmn[b, 1])
            v_meta_out[m, 7], v_meta_out[m, 8], v_meta_out[m, 9], v_meta_out[m, 10], v_meta_out[m, 11] = MAX_STAT, c1, c2, c3, c4
            v_meta_out[m, 12], v_meta_out[m, 13] = p0, p1
        else:
            v_meta_out[m, 7] = MAX_STAT
            for d in ti.static(range(1, 5)):
                v_meta_out[m, 7 + d] = 0
            v_meta_out[m, 12], v_meta_out[m, 13] = MAX_STAT, MAX_STAT
    for d in ti.static(range(4)):
        box_out[d] = fields.vor_box[d]
    tot_b = n_j * VORONOI_SUB_BINS if do_sub != 0 else 0
    for b, j in ti.ndrange(tot_b, n_j):
        b_sl_out[b, j] = fields.vor_b_sl[b, j]
    for b in range(tot_b):
        for d in ti.static(range(5)):
            b_meta_out[b, d] = fields.vor_b_cp[b, d]
        for d in ti.static(range(4)):
            b_meta_out[b, 5 + d] = fields.vor_b_mn[b, d]
        b_meta_out[b, 9], b_meta_out[b, 10] = fields.vor_b_pmn[b, 0], fields.vor_b_pmn[b, 1]
    for u in range(alive_cnt):
        alive_out[u] = fields.vor_u_alive[u]
    if meta[3] != 0:
        for row, d in ti.ndrange(timing_out.shape[0], 6):
            timing_out[row, d + 1] = fields.vor_timing_cells[timing_out[row, 0], d]
