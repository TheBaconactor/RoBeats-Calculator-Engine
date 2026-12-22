"""Exact Base gem search and device memoization."""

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
from .upload_kernels import _COMBOS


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
def _prepare_evals():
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
def _scan_best_surface(flags: GpuColorFlags, combos: _COMBOS, at_pair: ti.template()):
    weights = gem_weights(flags)
    w_ov: ti.i32 = weights[3]
    ref_lanes = ti.static(GA_REF_LANES)
    for tid in range(fields.ga_rep_count[0] * ref_lanes):
        r = tid // ref_lanes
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
            option = _combo_option(ti.cast(combos[span_start + k], ti.i32), stats, flags)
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
def _build_reference(flags: GpuColorFlags):
    w_ov: ti.i32 = gem_weights(flags)[3]
    for r in range(fields.ga_rep_count[0]):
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
def _set_incumbent(flags: GpuColorFlags, min_floor: ti.i32):
    for r in range(fields.ga_rep_count[0]):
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
def _filter_survivors(flags: GpuColorFlags, combos: _COMBOS):
    w_ov: ti.i32 = gem_weights(flags)[3]
    ref_lanes = ti.static(GA_REF_LANES)
    lanes = ti.static(GA_FTFF_LANES)
    for tid in range(fields.ga_rep_count[0] * ref_lanes):
        r = tid // ref_lanes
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
def _search_combos(flags: GpuColorFlags, combos: _COMBOS):
    lanes = ti.static(GA_FTFF_LANES)
    for slot in range(fields.ga_search_count[0]):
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
def _evaluate_range(n_genomes: ti.i32, flags: GpuColorFlags, combos: _COMBOS, min_floor: ti.i32):
    _prepare_evals()
    _aggregate_and_lookup(n_genomes, flags)
    _resolve_representatives(n_genomes)
    _scan_best_surface(flags, combos, False)
    _build_reference(flags)
    _scan_best_surface(flags, combos, True)
    _set_incumbent(flags, min_floor)
    _filter_survivors(flags, combos)
    _search_combos(flags, combos)
    _finish_lanes(n_genomes)
    _scatter_results(n_genomes, min_floor)


@ti.kernel
def evaluate_kernel(n_genomes: ti.i32, flags: GpuColorFlags, combos: _COMBOS, min_floor: ti.i32):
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
