"""The GPU's fields, in one table. Their shapes never change: Taichi bakes them into the compiled kernels, so one offline
kernel cache serves every search size. allocate_fields sets each name of the table on this module, where the kernels
read it."""

from gear_optimizer.frontier.timeline_producer import GRID_SIZE
from gear_optimizer.gamedata import COMBO_RAMP_NOTES
from gear_optimizer.rules import GEM_BUDGET

from .runtime import ti

GPU_SLOTS = 3  # Concurrent resident song contexts per GPU process (slot 0 is the single-song default).
MAX_GENOMES = 7040  # Batch capacity for exact GPU gem evaluation and on-device 1-swap polish.
MAX_SLOTS = 9  # 6 gear + 3 minis
MAX_ITEMS = 65536  # Items per song (id 0 is the empty slot).
ITEM_STAT_DIM = 10  # PP, CM, FM, FT, FF, Beat, Vibe, Rush, Flow, Chill
MAX_FTFF_COMBOS = (GEM_BUDGET + 1) * (GEM_BUDGET + 2) // 2
GA_FTFF_LANES = 16  # A genome's search threads: one per listed combo, each a stride of its shortlist past that.
GA_REF_LANES = 16  # Parallel shortlist-scan lanes per compacted uncached genome (reference, incumbent, survivor filter).
GA_EVAL_CACHE_SIZE = 65536  # Device memo of evaluations; full stats verify every hit.
GA_WINNER_COLS = 6  # score + 1 (0: none), FT/FF combo, PP, CM, FM and element gems
GA_RESULT_COLS = 7  # score, FT, FF, PP, CM, FM and element gems

# Dual-ceiling Voronoi + 8x8 sub-box + FG Pincer scan tables (Base and FG).
MAX_VORONOI_SURFACES = 16384
MAX_PINCER_SURFACES = 131072
MAX_VORONOI_VERTICES = 32
VORONOI_CAND_CAP = 1024
VORONOI_SUB_SIDE = 8
VORONOI_SUB_BINS = VORONOI_SUB_SIDE * VORONOI_SUB_SIDE
VORONOI_SLACK_SCALE = 1000.0
VORONOI_NEG_INF = -2000000000
VORONOI_POS_INF = 2000000000
VORONOI_PINCER_K = 12
VORONOI_PINCER_COST_ROWS = VORONOI_PINCER_K + 3  # rows 0..K: exact 2D (a, b); K+1: CM; K+2: FM
MAX_SWAP_CENTERS = 16
# GPU exact Force Greats (FG) batch gem scorer dimensions.
FG_MAX_BATCH = 4096
FG_CELL_LANES = 32
FG_SURF_CHUNK = 16
FG_MAX_WORK = 262144

# A row's reference (kernels._build_reference, scoring.reference_bound): `base` is its surface's base value without
# (CM, FM) gems, `scale` what it reaches at most over its value at the corners of those multipliers (low or high combo,
# low or high fever), and the inverses those of its lowest and highest base value.
GemReference = ti.types.struct(
    base=ti.f32,
    scale=ti.types.vector(4, ti.f32),
    combo_lo=ti.f32,
    combo_hi=ti.f32,
    fever_lo=ti.f32,
    fever_hi=ti.f32,
    inverse_base_lo=ti.f32,
    inverse_base_hi=ti.f32,
)

# Name: (type, shape), or (type, shape, vector size).
_FIELDS = {
    # The stat curves, the PP-vs-element prefix argmax of the gem search (by flags, PP stat, gems) and the FT/FF combos.
    "ref_pp_field": (ti.f32, GRID_SIZE),
    "ref_cm_field": (ti.f32, GRID_SIZE),
    "ref_fm_field": (ti.f32, GRID_SIZE),
    "exact_pp_best_gems_prefix": (ti.i16, (16, GRID_SIZE, GEM_BUDGET + 1)),
    "exact_pp_best_extra_prefix": (ti.f32, (16, GRID_SIZE, GEM_BUDGET + 1)),
    # A note's combo multiplier by stat: its head ramp, then at COMBO_RAMP_NOTES the full combo's; for exact scores
    # (scoring.note_score), the game's float64 values too, each as its two 32-bit words: Taichi misaligns 64-bit fields.
    "note_combo": (ti.f32, (GRID_SIZE, COMBO_RAMP_NOTES + 1)),
    "note_combo_bits": (ti.u32, (GRID_SIZE, COMBO_RAMP_NOTES + 1), 2),
    "fever_bits": (ti.u32, GRID_SIZE, 2),
    "ftff_combo_ft": (ti.i32, MAX_FTFF_COMBOS),
    "ftff_combo_ff": (ti.i32, MAX_FTFF_COMBOS),
    # Per-slot song timeline headers & grids (surface pools live in compact grow-only per-slot ndarrays).
    "song_head_len": (ti.i32, GPU_SLOTS),
    "grid_frontier_count": (ti.i32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    "grid_frontier_offset": (ti.i32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    # Per-slot FT/FF shortlist index: per pre-gem (FT, FF) key, its span in the slot's shortlist combos buffer.
    "shortlist_start": (ti.i32, (GPU_SLOTS, GRID_SIZE * GRID_SIZE)),
    "shortlist_count": (ti.i32, (GPU_SLOTS, GRID_SIZE * GRID_SIZE)),
    # Per-slot song item metadata (item stat rows live in compact grow-only per-slot ndarrays).
    "base_fixed_stats": (ti.i32, (GPU_SLOTS, ITEM_STAT_DIM)),
    "slot_start": (ti.i32, (GPU_SLOTS, MAX_SLOTS)),
    "slot_count": (ti.i32, (GPU_SLOTS, MAX_SLOTS)),
    # Active candidate batch + on-device 1-swap neighborhood scratch.
    "population_indices": (ti.i32, (MAX_GENOMES, MAX_SLOTS)),
    "genome_base_stats": (ti.i16, MAX_GENOMES, 7),  # PP, CM, FM, primary, secondary, FT, FF
    "swap_centers": (ti.i32, (MAX_SWAP_CENTERS, MAX_SLOTS)),
    "swap_center_stats": (ti.i16, MAX_SWAP_CENTERS, 7),
    "swap_count": (ti.i32, 4),
    # Evaluation: per-slot memo, unique uncached rows, and each genome's winner.
    "ga_eval_cache_stats": (ti.i16, (GPU_SLOTS, GA_EVAL_CACHE_SIZE), 7),
    "ga_eval_cache_results": (ti.i32, (GPU_SLOTS, GA_EVAL_CACHE_SIZE), GA_WINNER_COLS),
    "ga_eval_cache_owner": (ti.i32, (GPU_SLOTS, GA_EVAL_CACHE_SIZE)),
    "ga_eval_dirty_slots": (ti.i32, MAX_GENOMES),
    "ga_eval_dirty_count": (ti.i32, 1),
    "ga_exact_eval_rep_idx": (ti.i32, MAX_GENOMES),
    # Compacted unique uncached representatives for this batch and their parallel reference-scan scratch.
    "ga_rep_list": (ti.i32, MAX_GENOMES),
    "ga_rep_count": (ti.i32, 1),
    "ga_ref_lane_val": (ti.f32, (MAX_GENOMES, GA_REF_LANES)),
    "ga_ref_lane_top": (ti.i32, (MAX_GENOMES, GA_REF_LANES, 4)),  # pool_idx, budget, base_init, max_budget
    "ga_rep_pair": (ti.i32, (MAX_GENOMES, 2)),
    "ga_eval_incumbent_score": (ti.i32, MAX_GENOMES),
    # Surviving FT/FF shortlist combos and packed search lanes.
    "ga_survivor_count": (ti.i32, MAX_GENOMES),
    "ga_survivors": (ti.i32, (MAX_GENOMES, GA_FTFF_LANES)),
    "ga_search_list": (ti.i32, MAX_GENOMES * GA_FTFF_LANES),
    "ga_search_count": (ti.i32, 1),
    "ga_lane_best_results": (ti.i32, (MAX_GENOMES, GA_FTFF_LANES, GA_WINNER_COLS)),
    "chunk_best_results": (ti.i32, (MAX_GENOMES, GA_WINNER_COLS)),
    # Dual-ceiling Voronoi + 8x8 sub-box + FG Pincer scanner tables (Base & FG).
    "vor_u_alive": (ti.i32, MAX_PINCER_SURFACES),
    "vor_alive_idx": (ti.i32, MAX_PINCER_SURFACES),
    "vor_block_cnt": (ti.i32, (MAX_PINCER_SURFACES + 255) // 256),
    "vor_block_off": (ti.i32, (MAX_PINCER_SURFACES + 255) // 256),
    "vor_compact_meta": (ti.i32, 5),  # n_alive, did_surf, did_spans, new_n_cm, lo_cm
    "vor_val": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_p1": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_p2": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_p3": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_p4": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_m3": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_m4": (ti.f32, MAX_VORONOI_VERTICES),
    "vor_v_elem": (ti.f32, (MAX_VORONOI_VERTICES, GEM_BUDGET + 1)),
    "vor_v_free": (ti.f32, (MAX_VORONOI_VERTICES, GEM_BUDGET + 1)),
    "vor_cost_e": (ti.f32, (VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1)),
    "vor_cost_f": (ti.f32, (VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1)),
    "vor_min_cost_e": (ti.f32, VORONOI_PINCER_K + 1),
    "vor_base_up": (ti.f32, (GRID_SIZE, GRID_SIZE), 4),
    "vor_base_ft": (ti.f32, (GRID_SIZE, GRID_SIZE, VORONOI_PINCER_K + 1), 4),
    "vor_base_ff": (ti.f32, (GRID_SIZE, GRID_SIZE, VORONOI_PINCER_K + 1), 4),
    "vor_base_ft_ub": (ti.f32, (GRID_SIZE, GRID_SIZE), 4),
    "vor_base_ff_ub": (ti.f32, (GRID_SIZE, GRID_SIZE), 4),
    "vor_sd_ff_ub": (ti.f32, (GRID_SIZE, GRID_SIZE), 4),
    "vor_sd_ft_ub": (ti.f32, (GRID_SIZE, GRID_SIZE), 4),
    "vor_su_ub": (ti.f32, (GRID_SIZE, GRID_SIZE), 4),
    "vor_su_k_ub": (ti.f32, (GRID_SIZE, GRID_SIZE, VORONOI_PINCER_K + 1), 4),
    "vor_su_k_win": (ti.f32, (GRID_SIZE, GRID_SIZE, VORONOI_PINCER_K + 1), 4),
    "vor_su_k_a": (ti.i32, (GRID_SIZE, GRID_SIZE, VORONOI_PINCER_K + 1)),
    "vor_v_sl": (ti.i32, (MAX_VORONOI_VERTICES, MAX_VORONOI_VERTICES)),
    "vor_v_wsl": (ti.i32, MAX_VORONOI_VERTICES),
    "vor_v_wpt": (ti.i32, MAX_VORONOI_VERTICES, 3),
    "vor_v_wpre": (ti.i32, MAX_VORONOI_VERTICES, 2),
    "vor_v_wk": (ti.i32, MAX_VORONOI_VERTICES, 2),
    # Per-chunk deterministic witness scratch (516 B total: chunk max slack, winning tid, tie slack, tie-break flags).
    "vor_c_wsl": (ti.i32, MAX_VORONOI_VERTICES),
    "vor_c_wtid": (ti.i32, MAX_VORONOI_VERTICES),
    "vor_c_wtie": (ti.i32, MAX_VORONOI_VERTICES),
    "vor_c_need": (ti.i32, MAX_VORONOI_VERTICES),
    "vor_c_any_need": (ti.i32, 1),
    "vor_c_min_sl": (ti.i32, 1),
    "vor_cand_cnt": (ti.i32, MAX_VORONOI_VERTICES),
    "vor_cand": (ti.i32, (MAX_VORONOI_VERTICES * VORONOI_CAND_CAP, 8)),
    "vor_v_cp": (ti.i32, (MAX_VORONOI_VERTICES, 5)),
    "vor_box": (ti.i32, 4),
    "vor_b_sl": (ti.i32, (MAX_VORONOI_VERTICES * VORONOI_SUB_BINS, MAX_VORONOI_VERTICES)),
    "vor_b_cp": (ti.i32, (MAX_VORONOI_VERTICES * VORONOI_SUB_BINS, 5)),
    "vor_b_mn": (ti.i32, (MAX_VORONOI_VERTICES * VORONOI_SUB_BINS, 4)),
    "vor_b_pmn": (ti.i32, (MAX_VORONOI_VERTICES * VORONOI_SUB_BINS, 2)),
    "vor_timing_cells": (ti.i32, (GRID_SIZE * GRID_SIZE, 6)),  # pre-FT/FF minima, then post-CM/FM minima and maxima
    # Per-slot song-level and shared batch-level GPU FG exact gem scorer tables.
    "fg_meta": (ti.i32, (GPU_SLOTS, 4)),  # head_len, body_total, n_frontiers, n_surfaces
    "fg_song_totals": (ti.f32, (GPU_SLOTS, 2)),  # s_ae, s_fg
    "fg_row_totals": (ti.f32, (GRID_SIZE, 2)),
    "fg_frontier_idx": (ti.i32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    "fg_cell_a": (ti.f32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    "fg_cell_f": (ti.f32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    "fg_pref_a": (ti.f32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    "fg_pref_f": (ti.f32, (GPU_SLOTS, GRID_SIZE, GRID_SIZE)),
    "fg_f_off": (ti.i32, (GPU_SLOTS, GRID_SIZE * GRID_SIZE)),
    "fg_f_len": (ti.i32, (GPU_SLOTS, GRID_SIZE * GRID_SIZE)),
    "fg_f_max_bf": (ti.i32, (GPU_SLOTS, GRID_SIZE * GRID_SIZE)),
    "fg_f_shape": (ti.f32, (GPU_SLOTS, GRID_SIZE * GRID_SIZE), 4),
    "fg_post_mask": (ti.i32, (GRID_SIZE, GRID_SIZE)),
    "fg_ext_count": (ti.i32, 1),
    "fg_ext_row_off": (ti.i32, GRID_SIZE),
    "fg_in_stats": (ti.i32, FG_MAX_BATCH, 7),
    "fg_in_floor": (ti.i32, FG_MAX_BATCH),
    "fg_best_score": (ti.i32, FG_MAX_BATCH),
    "fg_win_tie": (ti.i32, FG_MAX_BATCH),
    "fg_win_row": (ti.i32, FG_MAX_BATCH, 6),
    "fg_in_caps": (ti.i32, FG_MAX_BATCH, 2),
    # score, local surface index, packed gems, FT, FF, frontier
    "fg_seed": (ti.i32, FG_MAX_BATCH, 6),
    "fg_lane_winners": (ti.i32, FG_MAX_BATCH * FG_CELL_LANES, 6),
    # Flat parallel (loadout, cell, surface-chunk) work queue so dense cells spread across all GPU CUs.
    "fg_work_count": (ti.i32, 1),
    "fg_work_items": (ti.i32, FG_MAX_WORK, 5),  # c, a, b, fid, ls_start
    "fg_work_res": (ti.i32, FG_MAX_WORK, 3),  # score, ls, pk
}


def allocate_fields() -> None:
    for name, (dtype, shape, *vector) in _FIELDS.items():
        globals()[name] = (
            ti.Vector.field(vector[0], dtype=dtype, shape=shape) if vector else ti.field(dtype=dtype, shape=shape)
        )
    globals()["ga_gem_reference"] = GemReference.field(shape=MAX_GENOMES)
    globals()["fg_ref"] = GemReference.field(shape=FG_MAX_BATCH)
