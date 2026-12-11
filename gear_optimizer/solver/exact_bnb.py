"""Capless Exact Voronoi Multi-Vertex Dual-Ceiling Branch-and-Cut solver for Base and Force Greats (FG).

Both Base and FG exhaust the entire dual-feasible gear space without any candidate cap abort:
- Base uses GPU 5-price Voronoi scanning, hierarchical `(ft, ff, cm, fm)` piece splitting when 32 global vertices
  saturate, and resumable chunked DFS with online `T_k` bound raising.
- FG uses GPU point-wise Pincer Voronoi scanning (coupled `g_ov`/`g_pp+g_ov` Step-Up + Step-Down Base dominance)
  with 10-price `(lambda, mu)` pre-gem dual cuts, hard `S >= pre_min` and `S <= cap < 160` pruning, hierarchical
  splitting, and resumable chunked DFS with online `T_k` raising.
Because no cap abort exists, finishing the solver proves `#1..#limit` exactness by theorem.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from math import comb
from typing import Any

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from .exact_dual import (
    DualPool,
    _PINCER_K_MAX,
    _SUBGRAD_STEPS,
    _build_priced_space,
    _cell_relief,
    _clip_cmfm_box,
    _eval_10p_caps_batch,
    _eval_vertex,
    _extract_base_surfaces,
    _fg_dual_ceiling_jit,
    _initial_dual,
    _optimize_10p_at,
    _optimize_vertex_at,
    _precompute_pincer_costs,
    _reduce_dual_space,
    _row_worth,
    _worst_cell_target,
)
from .loadout_selection import LoadoutSelection, select_top_effective
from .search_inputs import SearchInputs

_MIN_CUT_GAIN = 0.05
_SUB_SIDE = 8
_SUB_BINS = _SUB_SIDE * _SUB_SIDE
_MAX_VERTICES = 32
_PROBE_CHUNK = 8_192
_BASE_STREAM_CHUNK = 32_768
_FG_STREAM_CHUNK = 16_384
_MAX_SPLIT_DEPTH = 4
_NO_TIMING = (np.empty((0, 8), dtype=np.int32), np.empty((0, 0, 5), dtype=np.int16))

BatchEvaluator = Callable[[np.ndarray, int, Callable[[], None] | None], tuple[np.ndarray, np.ndarray]]
FgBatchEvaluator = Callable[[np.ndarray, np.ndarray | None], dict[tuple[int, ...], Any]]
SeedPolishEvaluator = Callable[
    [np.ndarray, tuple[np.ndarray, np.ndarray], Callable[[], None] | None], tuple[np.ndarray, np.ndarray, np.ndarray]
]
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
PincerScanner = Callable[
    [
        tuple[tuple | None, Any],
        tuple[np.ndarray, np.ndarray, np.ndarray],
        tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray],
        tuple[int, int, int, int],
        tuple[float, float, float, int, int, float, float, bool, bool, int, bool],
    ],
    tuple,
]
FgPincerExtractor = Callable[
    [
        tuple[FgResponseFrontierScoringBundle, tuple[tuple | None, Any]],
        Any,
        tuple[int, int],
        tuple[int, int, int, int, int, int, int, int],
        tuple[np.ndarray, np.ndarray],
        tuple[float, float],
    ],
    tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]],
]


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


# --- 1. Resumable Chunked Multi-Vertex DFS (Base & FG Pincer) ------------------------------------------------


@jit(nopython=True, cache=True)
def _piece_bounds(items, starts, tot_prices):
    n_items, n_j = items.shape[0], tot_prices.shape[0]
    worth = np.empty((n_items, n_j), dtype=np.float64)
    for i in range(n_items):
        for j in range(n_j):
            worth[i, j] = _row_worth(items[i], tot_prices[j])

    m0, m1 = starts[6], starts[7]
    gear_max = np.empty((6, n_j), dtype=np.float64)
    for s in range(6):
        s0, s1 = starts[s], starts[s + 1]
        for j in range(n_j):
            gear_max[s, j] = worth[s0:s1, j].max()

    mini_best = np.empty((n_j, 3), dtype=np.float64)
    mini_idx = np.empty((n_j, 3), dtype=np.int64)
    for j in range(n_j):
        f1 = f2 = f3 = -1.0e18
        i1 = i2 = i3 = -1
        for i in range(m0, m1):
            v = worth[i, j]
            if v > f1:
                f3, i3, f2, i2, f1, i1 = f2, i2, f1, i1, v, i
            elif v > f2:
                f3, i3, f2, i2 = f2, i2, v, i
            elif v > f3:
                f3, i3 = v, i
        mini_best[j, 0], mini_best[j, 1], mini_best[j, 2] = f1, f2, f3
        mini_idx[j, 0], mini_idx[j, 1], mini_idx[j, 2] = i1, i2, i3

    return worth, gear_max, mini_best, mini_idx


@jit(nopython=True, cache=True)
def _active_piece_items(starts, bounds, slacks):
    worth, gear_max, mini_best, mini_idx = bounds
    lim = slacks + 1.0e-7
    n_j = lim.size
    order = np.empty(worth.shape[0], dtype=np.int64)
    compact = np.zeros_like(starts)
    w = 0
    for s in range(6):
        for i in range(starts[s], starts[s + 1]):
            for j in range(n_j):
                if gear_max[s, j] - worth[i, j] > lim[j]:
                    break
            else:
                order[w] = i
                w += 1
        if w == compact[s]:
            return None
        compact[s + 1] = w

    mini_top3 = np.empty(n_j, dtype=np.float64)
    for j in range(n_j):
        mini_top3[j] = mini_best[j, 0] + mini_best[j, 1] + mini_best[j, 2]
    for i in range(starts[6], starts[7]):
        for j in range(n_j):
            f1, f2, f3 = mini_best[j]
            i1, i2 = mini_idx[j, 0], mini_idx[j, 1]
            # Sum in descending worth order, as in the full piece ceiling.
            v = worth[i, j]
            best = (v + f2) + f3 if i == i1 else (f1 + v) + f3 if i == i2 else (f1 + f2) + v
            if mini_top3[j] - best > lim[j]:
                break
        else:
            order[w] = i
            w += 1
    if w - compact[6] < 3:
        return None
    compact[7] = w
    return compact, order[:w], mini_top3


@jit(nopython=True, cache=True)
def _prep_piece_tables(items, starts, orig_ids, mini_sigs, bounds, primary_j, slacks):
    """Compact a piece's eligible items and build suffix lookahead over them."""
    active = _active_piece_items(starts, bounds, slacks)
    if active is None:
        return None
    starts, order, mini_top3 = active
    worth, gear_max, _, _ = bounds
    n_j = worth.shape[1]
    m0, m1 = starts[6], starts[7]
    n_mini = m1 - m0
    for s in range(6):
        s0, s1 = starts[s], starts[s + 1]
        slot = order[s0:s1]
        order[s0:s1] = slot[np.argsort(-worth[slot, primary_j])]

    m_order = order[m0:m1]
    for a in range(1, n_mini):
        cur = m_order[a]
        cw, cs, cid = worth[cur, primary_j], mini_sigs[orig_ids[cur]], orig_ids[cur]
        b = a - 1
        while b >= 0:
            prev = m_order[b]
            pw, ps, pid = worth[prev, primary_j], mini_sigs[orig_ids[prev]], orig_ids[prev]
            if pw < cw - 1e-12 or (abs(pw - cw) <= 1e-12 and (ps > cs or (ps == cs and pid > cid))):
                m_order[b + 1] = prev
                b -= 1
            else:
                break
        m_order[b + 1] = cur

    gear_short = np.empty((m0, n_j), dtype=np.float64)
    gear_oid = np.empty(m0, dtype=np.int32)
    gear_st = np.empty((m0, 5), dtype=np.int32)
    for s in range(6):
        for pos in range(starts[s], starts[s + 1]):
            it = order[pos]
            gear_oid[pos], gear_st[pos] = orig_ids[it], items[it, :5]
            for j in range(n_j):
                d_v = gear_max[s, j] - worth[it, j]
                gear_short[pos, j] = d_v if d_v > 0.0 else 0.0

    mini_w = np.empty((n_mini, n_j), dtype=np.float64)
    mini_sig = np.empty(n_mini, dtype=np.int32)
    mini_oid = np.empty(n_mini, dtype=np.int32)
    mini_st = np.empty((n_mini, 5), dtype=np.int32)
    for k in range(n_mini):
        it = order[m0 + k]
        mini_oid[k], mini_sig[k] = orig_ids[it], mini_sigs[orig_ids[it]]
        mini_st[k], mini_w[k] = items[it, :5], worth[it]

    suf1 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    suf2 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    for j in range(n_j):
        b1 = b2 = -1.0e18
        for k in range(n_mini - 1, -1, -1):
            v = mini_w[k, j]
            if v > b1:
                b2, b1 = b1, v
            elif v > b2:
                b2 = v
            suf1[k, j], suf2[k, j] = b1, b1 + b2

    suf_min = np.zeros((7, 5), dtype=np.int32)
    suf_max = np.zeros((7, 5), dtype=np.int32)
    msuf1 = np.empty((n_mini + 1, 5), dtype=np.int32)
    msuf2 = np.empty((n_mini + 1, 5), dtype=np.int32)
    msuf1_hi = np.empty((n_mini + 1, 5), dtype=np.int32)
    msuf2_hi = np.empty((n_mini + 1, 5), dtype=np.int32)
    for d in range(5):
        a = b = c = 1 << 30
        ha = hb = hc = -(1 << 30)
        msuf1[n_mini, d], msuf2[n_mini, d] = a, b
        msuf1_hi[n_mini, d], msuf2_hi[n_mini, d] = ha, hb
        for k in range(n_mini - 1, -1, -1):
            v = mini_st[k, d]
            if v < a:
                c, b, a = b, a, v
            elif v < b:
                c, b = b, v
            elif v < c:
                c = v
            if v > ha:
                hc, hb, ha = hb, ha, v
            elif v > hb:
                hc, hb = hb, v
            elif v > hc:
                hc = v
            msuf1[k, d], msuf2[k, d] = a, a + b
            msuf1_hi[k, d], msuf2_hi[k, d] = ha, ha + hb
        suf_min[6, d], suf_max[6, d] = a + b + c, ha + hb + hc
        for s in range(5, -1, -1):
            col = gear_st[starts[s] : starts[s + 1], d]
            suf_min[s, d] = suf_min[s + 1, d] + col.min()
            suf_max[s, d] = suf_max[s + 1, d] + col.max()

    return (
        starts,
        (gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid),
        (gear_st, mini_st, suf_min, suf_max, msuf1, msuf2, msuf1_hi, msuf2_hi),
    )


@jit(inline="always")
def _pen5(prices, j, ov):
    s = 0.0
    for d in range(5):
        if prices[j, d] > 0.0 and ov[d] > 0.0:
            s += prices[j, d] * ov[d]
    return s


@jit(inline="always")
def _fever_gems_to_cell(raw, post):
    gain = STAT_GEM_GAIN_FEVER
    if post == MAX_STAT:
        return (post - raw + gain - 1) // gain
    if post == 0 and raw <= 0:
        return 0
    delta = post - raw
    return delta // gain if delta >= 0 and delta % gain == 0 else GEM_BUDGET + 1


@jit(nopython=True, cache=True)
def _timing_ok(stats, timing):
    cells, memo = timing
    gain = STAT_GEM_GAIN_FEVER
    # A negative representative of the same residue can only save gems. Above the cap, timing is unchanged.
    ft = stats[3] % gain - gain if stats[3] < 0 else min(stats[3], MAX_STAT)
    ff = stats[4] % gain - gain if stats[4] < 0 else min(stats[4], MAX_STAT)
    row = memo[ft + gain, ff + gain]
    if row[0] < 0:
        cost, cm_lo, fm_lo, cm_hi, fm_hi = GEM_BUDGET + 1, MAX_STAT, MAX_STAT, 0, 0
        for post_ft, post_ff, pre_ft, pre_ff, low_cm, low_fm, high_cm, high_fm in cells:
            if ft < pre_ft or ff < pre_ff:
                continue
            need = _fever_gems_to_cell(ft, post_ft) + _fever_gems_to_cell(ff, post_ff)
            if need <= GEM_BUDGET:
                cost = min(cost, need)
                cm_lo, fm_lo = min(cm_lo, low_cm), min(fm_lo, low_fm)
                cm_hi, fm_hi = max(cm_hi, high_cm), max(fm_hi, high_fm)
        row[0], row[1], row[2], row[3], row[4] = cost, cm_lo, fm_lo, cm_hi, fm_hi
    if (row[3] < MAX_STAT and stats[1] > row[3]) or (row[4] < MAX_STAT and stats[2] > row[4]):
        return False
    need_cm = (max(0, row[1] - stats[1]) + STAT_GEM_GAIN_NORMAL - 1) // STAT_GEM_GAIN_NORMAL
    need_fm = (max(0, row[2] - stats[2]) + gain - 1) // gain
    return row[0] + need_cm + need_fm <= GEM_BUDGET


@jit(inline="always")
def _subbox_ok(f_st, leaf_sh, tot_prices, sub_lim, sub_cp, sub_mn, sub_pmn, hard_ftff):
    n_sub, n_j = sub_lim.shape[0], leaf_sh.shape[0]
    if n_sub == 0:
        return True
    f0, f1, f2, f3, f4 = f_st[0], f_st[1], f_st[2], f_st[3], f_st[4]
    for sb in range(n_sub):
        if f3 < sub_pmn[sb, 0] or f4 < sub_pmn[sb, 1]:
            continue
        if (sub_cp[sb, 1] < MAX_STAT and f1 > sub_cp[sb, 1]) or (sub_cp[sb, 2] < MAX_STAT and f2 > sub_cp[sb, 2]):
            continue
        if hard_ftff and ((sub_cp[sb, 3] < MAX_STAT and f3 > sub_cp[sb, 3]) or (sub_cp[sb, 4] < MAX_STAT and f4 > sub_cp[sb, 4])):
            continue
        need = 0
        if f1 < sub_mn[sb, 0]:
            need += (sub_mn[sb, 0] - f1 + STAT_GEM_GAIN_NORMAL - 1) // STAT_GEM_GAIN_NORMAL
        if f2 < sub_mn[sb, 1]:
            need += (sub_mn[sb, 1] - f2 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if f3 < sub_mn[sb, 2]:
            need += (sub_mn[sb, 2] - f3 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if f4 < sub_mn[sb, 3]:
            need += (sub_mn[sb, 3] - f4 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if need > GEM_BUDGET:
            continue
        o0 = float(f0 - sub_cp[sb, 0]) if f0 > sub_cp[sb, 0] else 0.0
        o1 = float(f1 - sub_cp[sb, 1]) if f1 > sub_cp[sb, 1] else 0.0
        o2 = float(f2 - sub_cp[sb, 2]) if f2 > sub_cp[sb, 2] else 0.0
        o3 = float(f3 - sub_cp[sb, 3]) if f3 > sub_cp[sb, 3] else 0.0
        o4 = float(f4 - sub_cp[sb, 4]) if f4 > sub_cp[sb, 4] else 0.0
        ok = True
        for j in range(n_j):
            p0 = tot_prices[j, 0] if tot_prices[j, 0] > 0.0 else 0.0
            p1 = tot_prices[j, 1] if tot_prices[j, 1] > 0.0 else 0.0
            p2 = tot_prices[j, 2] if tot_prices[j, 2] > 0.0 else 0.0
            p3 = tot_prices[j, 3] if tot_prices[j, 3] > 0.0 else 0.0
            p4 = tot_prices[j, 4] if tot_prices[j, 4] > 0.0 else 0.0
            if leaf_sh[j] + p0 * o0 + p1 * o1 + p2 * o2 + p3 * o3 + p4 * o4 > sub_lim[sb, j]:
                ok = False
                break
        if ok:
            return True
    return False


def _init_dfs_state(starts: np.ndarray, fixed5: np.ndarray, n_j: int) -> tuple:
    depth_a = np.zeros(1, dtype=np.int64)
    pos = np.empty(6, dtype=np.int64)
    pos[0] = starts[0]
    mini_cur = np.array([0, 1, 2], dtype=np.int64)
    chosen = np.empty(6, dtype=np.int32)
    used = np.zeros((7, n_j), dtype=np.float64)
    cur_s = np.zeros((7, 5), dtype=np.int32)
    cur_s[0] = fixed5
    return depth_a, pos, mini_cur, chosen, used, cur_s


@jit(nopython=True, cache=True)
def _dfs_piece_chunk(starts, tables, stat_tables, piece_ctx, sub_ctx, state, out_genomes):
    """Resumable chunked multi-vertex DFS with hard pre-gem bounds, overflow penalties, and 8x8 sub-box filtering."""
    gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid = tables
    gear_st, mini_st, suf_min, suf_max, msuf1, msuf2, msuf1_hi, msuf2_hi = stat_tables
    tot_prices, slacks, v_cap, v_pmn, primary_j, hard_ftff, timing = piece_ctx
    sub_sl, sub_cp, sub_mn, sub_pmn = sub_ctx
    depth_a, pos, mini_cur, chosen, used, cur_s = state

    depth = depth_a[0]
    if depth < 0:
        return 0, True
    n_j, n_mini, cap = slacks.shape[0], mini_w.shape[0], out_genomes.shape[0]
    lim, sub_lim = slacks + 1.0e-7, sub_sl + 1.0e-7
    p_lim = lim[primary_j]
    if p_lim < 0.0:
        depth_a[0] = -1
        return 0, True

    written, m_top3_p = 0, mini_top3[primary_j]
    pm3, pm4 = v_pmn[0], v_pmn[1]
    ov, leaf_sh = np.empty(5, dtype=np.float64), np.empty(n_j, dtype=np.float64)
    t_st, u_st, f_st = np.empty(5, dtype=np.int32), np.empty(5, dtype=np.int32), np.empty(5, dtype=np.int32)
    resuming_mini = depth == 6

    while True:
        if depth == 6:
            rem_p = p_lim - used[6, primary_j]
            i0_start = mini_cur[0] if resuming_mini else 0
            for i0 in range(i0_start, n_mini - 2):
                if m_top3_p - (mini_w[i0, primary_j] + mini_w[i0 + 1, primary_j] + mini_w[i0 + 2, primary_j]) > rem_p:
                    break
                if i0 > 0 and mini_sig[i0] == mini_sig[i0 - 1]:
                    resuming_mini = False
                    continue
                hard_ok0 = True
                for d in range(5):
                    t_st[d] = cur_s[6, d] + mini_st[i0, d]
                    ex = t_st[d] + msuf2[i0 + 1, d] - v_cap[d]
                    if ((d == 1 or d == 2) or (hard_ftff and d >= 3)) and v_cap[d] < MAX_STAT and ex > 0:
                        hard_ok0 = False
                        break
                    ov[d] = float(ex) if ex > 0 else 0.0
                if not hard_ok0 or t_st[3] + msuf2_hi[i0 + 1, 3] < pm3 or t_st[4] + msuf2_hi[i0 + 1, 4] < pm4:
                    resuming_mini = False
                    continue
                ok0 = True
                for j in range(n_j):
                    if used[6, j] + _pen5(tot_prices, j, ov) + (mini_top3[j] - mini_w[i0, j] - suf2[i0 + 1, j]) > lim[j]:
                        ok0 = False
                        break
                if not ok0:
                    resuming_mini = False
                    continue
                w0_p = mini_w[i0, primary_j]
                i1_start = mini_cur[1] if resuming_mini else i0 + 1
                for i1 in range(i1_start, n_mini - 1):
                    if m_top3_p - (w0_p + mini_w[i1, primary_j] + mini_w[i1 + 1, primary_j]) > rem_p:
                        break
                    if i1 > i0 + 1 and mini_sig[i1] == mini_sig[i1 - 1]:
                        resuming_mini = False
                        continue
                    hard_ok1 = True
                    for d in range(5):
                        u_st[d] = t_st[d] + mini_st[i1, d]
                        ex = u_st[d] + msuf1[i1 + 1, d] - v_cap[d]
                        if ((d == 1 or d == 2) or (hard_ftff and d >= 3)) and v_cap[d] < MAX_STAT and ex > 0:
                            hard_ok1 = False
                            break
                        ov[d] = float(ex) if ex > 0 else 0.0
                    if not hard_ok1 or u_st[3] + msuf1_hi[i1 + 1, 3] < pm3 or u_st[4] + msuf1_hi[i1 + 1, 4] < pm4:
                        resuming_mini = False
                        continue
                    ok1 = True
                    for j in range(n_j):
                        if used[6, j] + _pen5(tot_prices, j, ov) + (mini_top3[j] - mini_w[i0, j] - mini_w[i1, j] - suf1[i1 + 1, j]) > lim[j]:
                            ok1 = False
                            break
                    if not ok1:
                        resuming_mini = False
                        continue
                    w01_p = w0_p + mini_w[i1, primary_j]
                    i2_start = mini_cur[2] if resuming_mini else i1 + 1
                    resuming_mini = False
                    for i2 in range(i2_start, n_mini):
                        if m_top3_p - (w01_p + mini_w[i2, primary_j]) > rem_p:
                            break
                        if i2 > i1 + 1 and mini_sig[i2] == mini_sig[i2 - 1]:
                            continue
                        hard_ok2 = True
                        for d in range(5):
                            f_st[d] = u_st[d] + mini_st[i2, d]
                            ex = f_st[d] - v_cap[d]
                            if ((d == 1 or d == 2) or (hard_ftff and d >= 3)) and v_cap[d] < MAX_STAT and ex > 0:
                                hard_ok2 = False
                                break
                            ov[d] = float(ex) if ex > 0 else 0.0
                        if not hard_ok2 or f_st[3] < pm3 or f_st[4] < pm4:
                            continue
                        ok2 = True
                        for j in range(n_j):
                            sh = used[6, j] + (mini_top3[j] - mini_w[i0, j] - mini_w[i1, j] - mini_w[i2, j])
                            leaf_sh[j] = sh
                            if sh + _pen5(tot_prices, j, ov) > lim[j]:
                                ok2 = False
                                break
                        if not ok2 or not _subbox_ok(f_st, leaf_sh, tot_prices, sub_lim, sub_cp, sub_mn, sub_pmn, hard_ftff):
                            continue
                        if timing[1].size != 0 and not _timing_ok(f_st, timing):
                            continue
                        if written >= cap:
                            depth_a[0] = 6
                            mini_cur[0], mini_cur[1], mini_cur[2] = i0, i1, i2
                            return written, False
                        out_genomes[written, :6] = chosen
                        a, b, c = mini_oid[i0], mini_oid[i1], mini_oid[i2]
                        if b < a:
                            a, b = b, a
                        if c < b:
                            b, c = c, b
                        if b < a:
                            a, b = b, a
                        out_genomes[written, 6], out_genomes[written, 7], out_genomes[written, 8] = a, b, c
                        written += 1
            resuming_mini = False
            depth = 5
            continue

        at = pos[depth]
        if at >= starts[depth + 1] or used[depth, primary_j] + gear_short[at, primary_j] > p_lim:
            if depth == 0:
                depth_a[0] = -1
                return written, True
            depth -= 1
            continue
        pos[depth] = at + 1
        nd = depth + 1
        hard_ok = True
        for d in range(5):
            ns = cur_s[depth, d] + gear_st[at, d]
            cur_s[nd, d] = ns
            ex = ns + suf_min[nd, d] - v_cap[d]
            if ((d == 1 or d == 2) or (hard_ftff and d >= 3)) and v_cap[d] < MAX_STAT and ex > 0:
                hard_ok = False
                break
            ov[d] = float(ex) if ex > 0 else 0.0
        if not hard_ok or cur_s[nd, 3] + suf_max[nd, 3] < pm3 or cur_s[nd, 4] + suf_max[nd, 4] < pm4:
            continue
        ok = True
        for j in range(n_j):
            nv = used[depth, j] + gear_short[at, j]
            if nv + _pen5(tot_prices, j, ov) > lim[j]:
                ok = False
                break
            used[nd, j] = nv
        if not ok:
            continue
        chosen[depth] = gear_oid[at]
        depth = nd
        if depth < 6:
            pos[depth] = starts[depth]


# --- 2. Shared Helpers: Cutting Planes, Region Splitting, Capless Streaming ----------------------------------


def _eff_key(genome: list[int] | tuple[int, ...], gear_rank: np.ndarray, mini_sig: np.ndarray) -> tuple[int, ...]:
    return (*sorted(gear_rank[list(genome[:6])].tolist()), *sorted(mini_sig[list(genome[6:9])].tolist()))


@jit(nopython=True, cache=True)
def _one_swap_batch(centers, starts, item_ids):
    """Generate all valid 1-swap neighbors of `centers` with sorted mini triples."""
    n_c = centers.shape[0]
    m0_start, m_end = starts[6], starts[7]
    per = m0_start + 3 * (m_end - m0_start)
    out = np.empty((n_c * per, 9), dtype=np.int32)
    w = 0
    for ci in range(n_c):
        c0, c1, c2, c3, c4, c5 = centers[ci, 0], centers[ci, 1], centers[ci, 2], centers[ci, 3], centers[ci, 4], centers[ci, 5]
        m0, m1, m2 = centers[ci, 6], centers[ci, 7], centers[ci, 8]
        if m1 < m0:
            m0, m1 = m1, m0
        if m2 < m1:
            m1, m2 = m2, m1
        if m1 < m0:
            m0, m1 = m1, m0
        for s in range(6):
            cur = centers[ci, s]
            for k in range(starts[s], starts[s + 1]):
                item_id = item_ids[k]
                if item_id != cur:
                    out[w, 0], out[w, 1], out[w, 2] = c0, c1, c2
                    out[w, 3], out[w, 4], out[w, 5] = c3, c4, c5
                    out[w, s] = item_id
                    out[w, 6], out[w, 7], out[w, 8] = m0, m1, m2
                    w += 1
        for k in range(m0_start, m_end):
            item_id = item_ids[k]
            if item_id != m0 and item_id != m1 and item_id != m2:
                for rep in range(3):
                    a = item_id if rep == 0 else m0
                    b = item_id if rep == 1 else m1
                    d = item_id if rep == 2 else m2
                    if b < a:
                        a, b = b, a
                    if d < b:
                        b, d = d, b
                    if b < a:
                        a, b = b, a
                    out[w, 0], out[w, 1], out[w, 2] = c0, c1, c2
                    out[w, 3], out[w, 4], out[w, 5] = c3, c4, c5
                    out[w, 6], out[w, 7], out[w, 8] = a, b, d
                    w += 1
    return out[:w]


def _expand_neighbors(
    centers: list[tuple[int, ...]] | np.ndarray, seen: set[tuple[int, ...]], neighbors: tuple[np.ndarray, np.ndarray]
) -> np.ndarray:
    c_arr = np.asarray(centers, dtype=np.int32)
    if c_arr.shape[0] == 0:
        return np.empty((0, 9), dtype=np.int32)
    raw = _one_swap_batch(c_arr, *neighbors)
    keep: list[int] = []
    for idx, key in enumerate(map(tuple, raw.tolist())):
        if key not in seen:
            seen.add(key)
            keep.append(idx)
    return raw[keep] if keep else np.empty((0, 9), dtype=np.int32)


def _add_base_cuts(
    space: tuple, curves: StatCurves, pp_box: tuple[int, int], cells_csr: tuple,
    dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    scan_res: tuple[np.ndarray, np.ndarray], max_cuts: int, cut_cells: set[tuple[int, int, int]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    values, prices, relief = dual
    v_sl, v_wpt = scan_res
    diag = np.diag(v_sl)
    act = np.flatnonzero(diag > -1.0e17)
    if act.size == 0:
        return values, prices, relief, 0
    points = curves.f64["Perfect Points"]
    used, win = np.zeros(5, dtype=np.float64), np.empty(9, dtype=np.int64)
    cell_start, cells_ft, cells_ff = cells_csr
    add_v, add_p, add_r = [], [], []
    for m in act[np.argsort(-diag[act])].tolist():
        if len(add_v) >= max_cuts or values.shape[0] + len(add_v) >= _MAX_VERTICES:
            break
        bu, bcm, bfm = v_wpt[m].tolist()
        ck = (bu, bcm, bfm)
        if ck in cut_cells:
            continue
        cut_cells.add(ck)
        target = _worst_cell_target(bu, bcm, bfm, cells_csr, values, prices)
        _nv, np_vec = _optimize_vertex_at(space, points, pp_box, target, prices[m], _SUBGRAD_STEPS)
        nv = _eval_vertex(space, points, pp_box, np_vec, used, win)
        new_rel = _cell_relief(cell_start, cells_ft, cells_ff, np_vec[None, :])
        old_b = float(values[m] + relief[bu, m] - prices[m, 1] * bcm - prices[m, 2] * bfm)
        new_b = float(nv + new_rel[bu, 0] - np_vec[1] * bcm - np_vec[2] * bfm)
        if new_b < old_b - _MIN_CUT_GAIN:
            add_v.append(nv)
            add_p.append(np_vec)
            add_r.append(new_rel)
    if not add_v:
        return values, prices, relief, 0
    return (
        np.concatenate((values, np.asarray(add_v, dtype=np.float64))),
        np.vstack((prices, np.vstack(add_p))),
        np.hstack((relief, np.hstack(add_r))),
        len(add_v),
    )


def _add_pincer_cuts(
    space: tuple, orig_ids: np.ndarray, curves: StatCurves, pp_box: tuple[int, int],
    u_mm: np.ndarray, pincer_dual: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    scan_res: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray], cut_cfg: tuple[int, int, set],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[tuple[int, ...]], int]:
    """Optimize up to `max_cuts` signed 10-price `(lam, mu)` cuts under exact `(ke, kf)` caps; also return primal winners."""
    lams, mus, v_elem, v_free = pincer_dual
    v_sl, v_wpt, v_wpre, v_wk = scan_res
    max_cuts, max_pre_pp, cut_keys = cut_cfg
    diag = np.diag(v_sl)
    act = np.flatnonzero(diag > -1.0e17)
    if act.size == 0:
        return lams, mus, v_elem, v_free, [], 0
    points = curves.f64["Perfect Points"]
    cuts, winners = [], []
    for m in act[np.argsort(-diag[act])].tolist():
        if len(cuts) >= max_cuts or lams.shape[0] + len(cuts) >= _MAX_VERTICES:
            break
        bu, bcm, bfm = v_wpt[m].tolist()
        pft, pff = v_wpre[m].tolist()
        ke, kf = v_wk[m].tolist()
        ft, ff = int(u_mm[bu, 0]), int(u_mm[bu, 2])
        ck = (ft, ff, bcm, bfm, pft, pff, ke, kf)
        if ck in cut_keys:
            continue
        cut_keys.add(ck)
        t_post = np.array([0.0, float(bcm), float(bfm), float(ft), float(ff)], dtype=np.float64)
        p_lo = np.array([0.0, 0.0, 0.0, float(pft), float(pff)], dtype=np.float64)
        nl, nm, win = _optimize_10p_at(space, points, pp_box, max_pre_pp, t_post, p_lo, (ke, kf), lams[m])
        ids = orig_ids[win].tolist()
        g_ids = (*ids[:6], *sorted(ids[6:9]))
        if g_ids not in winners:
            winners.append(g_ids)
        old_b = float(
            min(v_elem[m, ke], v_free[m, kf])
            - lams[m, 1] * bcm - lams[m, 2] * bfm - lams[m, 3] * ft - lams[m, 4] * ff
            - mus[m, 3] * pft - mus[m, 4] * pff
        )
        n_ve, n_vf = _eval_10p_caps_batch(space, points, pp_box, max_pre_pp, nl[None, :], nm[None, :])
        new_b = float(
            min(n_ve[0, ke], n_vf[0, kf])
            - nl[1] * bcm - nl[2] * bfm - nl[3] * ft - nl[4] * ff
            - nm[3] * pft - nm[4] * pff
        )
        if new_b < old_b - _MIN_CUT_GAIN:
            cuts.append((nl, nm, n_ve[0], n_vf[0]))
    if not cuts:
        return lams, mus, v_elem, v_free, winners, 0
    new_lams, new_mus, new_elem, new_free = zip(*cuts)
    return (
        np.vstack((lams, *new_lams)),
        np.vstack((mus, *new_mus)),
        np.vstack((v_elem, *new_elem)),
        np.vstack((v_free, *new_free)),
        winners,
        len(cuts),
    )


def _split_base_surfaces(
    shapes: np.ndarray, cells_csr: tuple[np.ndarray, np.ndarray, np.ndarray], axis: int, mid: int
) -> tuple[tuple, tuple]:
    """Partition Base surface cells cleanly into disjoint Left (`coord <= mid`) and Right (`coord > mid`) sub-packs."""
    cstart, cft, cff = cells_csr
    coords = cft if axis == 0 else cff
    out = []
    for want_left in (True, False):
        keep_u, c_ft_l, c_ff_l, c_cnt = [], [], [], []
        for u in range(shapes.shape[0]):
            c0, c1 = int(cstart[u]), int(cstart[u + 1])
            mask = (coords[c0:c1] <= mid) if want_left else (coords[c0:c1] > mid)
            if np.any(mask):
                keep_u.append(u)
                c_ft_l.append(cft[c0:c1][mask])
                c_ff_l.append(cff[c0:c1][mask])
                c_cnt.append(int(mask.sum()))
        if not keep_u:
            out.append(None)
            continue
        k_arr = np.asarray(keep_u, dtype=np.int32)
        cs = np.empty(len(keep_u) + 1, dtype=np.int32)
        cs[0] = 0
        np.cumsum(c_cnt, out=cs[1:])
        ft_a, ff_a = np.concatenate(c_ft_l), np.concatenate(c_ff_l)
        mm_a = np.empty((len(keep_u), 4), dtype=np.int32)
        for idx in range(len(keep_u)):
            s0, s1 = int(cs[idx]), int(cs[idx + 1])
            mm_a[idx, 0], mm_a[idx, 1] = int(ft_a[s0:s1].min()), int(ft_a[s0:s1].max())
            mm_a[idx, 2], mm_a[idx, 3] = int(ff_a[s0:s1].min()), int(ff_a[s0:s1].max())
        out.append((shapes[k_arr], (cs, ft_a, ff_a), mm_a))
    return out[0], out[1]


def _probe_all_pieces(
    space: tuple, orig_ids: np.ndarray, mini_sig: np.ndarray, tot_prices: np.ndarray,
    vor_pieces: tuple, hard_ftff: bool, probe_cap: int,
) -> tuple[np.ndarray, bool]:
    """Fast probe across all active Voronoi pieces; returns `(unique_genomes, True)` iff total leaves <= `probe_cap`."""
    v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing = vor_pieces
    items6, starts, _gems6, fixed6 = space
    fixed5 = fixed6[:5].astype(np.int32)
    buf = np.empty((probe_cap, 9), dtype=np.int32)
    written = 0
    bounds = None
    for m in range(tot_prices.shape[0]):
        if v_sl[m, m] <= -1.0e17:
            continue
        b0, b1 = m * _SUB_BINS, (m + 1) * _SUB_BINS
        act_b = np.flatnonzero(b_sl[b0:b1, m] > -1.0e17)
        if act_b.size == 0:
            continue
        if bounds is None:
            bounds = _piece_bounds(items6, starts, tot_prices)
        m_sl = v_sl[m]
        prepared = _prep_piece_tables(items6, starts, orig_ids, mini_sig, bounds, m, m_sl)
        if prepared is None:
            continue
        compact, tables, stat_tables = prepared
        state = _init_dfs_state(compact, fixed5, tot_prices.shape[0])
        w, done = _dfs_piece_chunk(
            compact, tables, stat_tables,
            (tot_prices, v_sl[m], v_cp[m], v_pmn[m], m, hard_ftff, timing),
            (b_sl[b0 + act_b], b_cp[b0 + act_b], b_mn[b0 + act_b], b_pmn[b0 + act_b]),
            state, buf[written:],
        )
        written += w
        if not done:
            return np.empty((0, 9), dtype=np.int32), False
    return (np.empty((0, 9), dtype=np.int32), True) if written == 0 else (buf[:written].copy(), True)


def _stream_all_pieces(
    space: tuple, orig_ids: np.ndarray, mini_sig: np.ndarray, tot_prices: np.ndarray,
    vor_pieces: tuple, hard_ftff: bool, chunk_size: int, on_chunk: Callable[[np.ndarray], float],
) -> None:
    """Capless resumable chunked DFS across every active piece; `on_chunk(chunk)` evaluates and returns slack shrink."""
    v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing = vor_pieces
    items6, starts, _gems6, fixed6 = space
    fixed5 = fixed6[:5].astype(np.int32)
    buf = np.empty((chunk_size, 9), dtype=np.int32)
    slack_drop = 0.0
    bounds = None
    for m in range(tot_prices.shape[0]):
        if v_sl[m, m] - slack_drop <= -1.0e17:
            continue
        b0, b1 = m * _SUB_BINS, (m + 1) * _SUB_BINS
        act_b = np.flatnonzero(b_sl[b0:b1, m] > -1.0e17)
        if act_b.size == 0:
            continue
        if bounds is None:
            bounds = _piece_bounds(items6, starts, tot_prices)
        m_sl = v_sl[m] - slack_drop
        prepared = _prep_piece_tables(items6, starts, orig_ids, mini_sig, bounds, m, m_sl)
        if prepared is None:
            continue
        compact, tables, stat_tables = prepared
        state = _init_dfs_state(compact, fixed5, tot_prices.shape[0])
        m_bsl = b_sl[b0 + act_b] - slack_drop
        m_bcp, m_bmn, m_bpm = b_cp[b0 + act_b], b_mn[b0 + act_b], b_pmn[b0 + act_b]
        while True:
            w, done = _dfs_piece_chunk(
                compact, tables, stat_tables,
                (tot_prices, m_sl, v_cp[m], v_pmn[m], m, hard_ftff, timing),
                (m_bsl, m_bcp, m_bmn, m_bpm),
                state, buf,
            )
            if w > 0:
                delta = on_chunk(buf[:w])
                if delta > 0.0:
                    slack_drop += delta
                    m_sl = m_sl - delta
                    m_bsl = m_bsl - delta
            if done:
                break


# --- 3. Public Entry Point: Exact Base Search ----------------------------------------------------------------


def _max_base_phi(shapes: np.ndarray, box: tuple[int, int, int, int], curves: StatCurves) -> float:
    if shapes.shape[0] == 0 or box[0] > box[1]:
        return 1.0
    c_hi = float(curves.f64["Combo Multiplier"][box[1]])
    f_hi = float(curves.f64["Fever Multiplier"][box[3]])
    return float(((shapes[:, 0] * c_hi + shapes[:, 2]) * f_hi + (shapes[:, 1] * c_hi + shapes[:, 3])).max())


def solve_base_exact(
    inputs: SearchInputs,
    payload: TimelineFrontierGridPayload,
    effective: tuple[np.ndarray, np.ndarray],
    evaluate_batch: BatchEvaluator,
    *,
    limit: int,
    on_submitted: Callable[[], None] | None = None,
    callbacks: ExactCallbacks,
    stream_chunk: int = _BASE_STREAM_CHUNK,
) -> ExactBaseSolve:
    """Find provably optimal `#1..#limit` Base loadouts via capless GPU Voronoi Branch-and-Cut."""
    gear_rank, mini_sig = effective
    space, orig_ids, min_s, max_s, max_pre_pp = _build_priced_space(inputs)
    nn = _reduce_dual_space(space, orig_ids, signed=False)
    mn, mx = min_s.tolist(), max_s.tolist()
    used_n = int(payload.frontier_pool_used)
    pool_arrays = (
        payload.grid_frontier_body_fever_pool[0, :used_n],
        payload.grid_frontier_body_normal_pool[0, :used_n],
        payload.grid_frontier_head_coeffs_pool[0, :used_n],
    )
    surface_pack = _extract_base_surfaces(
        payload.grid_frontier_offset[0], payload.grid_frontier_count[0], pool_arrays, (mn[3], mx[3], mn[4], mx[4])
    )
    shapes0, cstart0, cft0, cff0, mm0 = surface_pack
    pp_box, cmfm_box = (mn[0], mx[0]), (mn[1], mx[1], mn[2], mx[2])
    init_vals, init_prcs, init_rel, winners = _initial_dual(nn.space, nn.orig_ids, inputs.curves, surface_pack, (pp_box, cmfm_box))

    all_g, all_r, all_s = callbacks.seed_and_polish(np.asarray(winners, dtype=np.int32), nn.neighbors, on_submitted)
    n_eval = all_g.shape[0]
    sel = select_top_effective(all_g, all_r, all_s, gear_rank, mini_sig, limit)
    seen_g: set[tuple[int, ...]] = {tuple(row) for row in all_g.tolist()}
    scanner = callbacks.voronoi_scan
    zero_pmn_cache: dict[int, tuple[np.ndarray, np.ndarray]] = {}

    def zero_pmn(n_j: int) -> tuple[np.ndarray, np.ndarray]:
        z = zero_pmn_cache.get(n_j)
        if z is None:
            z = (np.zeros((n_j, 2), dtype=np.int32), np.zeros((n_j * _SUB_BINS, 2), dtype=np.int32))
            zero_pmn_cache[n_j] = z
        return z

    def current_tk() -> float:
        return float(sel.scores[-1]) - 1.0e-3 if sel.scores.shape[0] >= limit else 0.0

    def eval_fresh(genomes: np.ndarray, max_phi: float) -> float:
        nonlocal sel, n_eval
        fresh: list[list[int]] = []
        for row in genomes.tolist():
            key = tuple(row)
            if key not in seen_g:
                seen_g.add(key)
                fresh.append(row)
        if not fresh:
            return 0.0
        old_tk = current_tk()
        f_arr = np.asarray(fresh, dtype=np.int32)
        eval_floor = int(sel.scores[-1]) if sel.scores.shape[0] >= limit else 0
        f_r, f_s = evaluate_batch(f_arr, eval_floor, None)
        n_eval += f_arr.shape[0]
        sel = select_top_effective(
            np.vstack([sel.genomes, f_arr]), np.vstack([sel.results, f_r]), np.vstack([sel.base_stats, f_s]),
            gear_rank, mini_sig, limit,
        )
        new_tk = current_tk()
        return max(0.0, (new_tk - old_tk) / max_phi) if new_tk > old_tk and max_phi > 0.0 else 0.0

    def solve_region(shapes, cells_csr, mm_arr, box, depth: int) -> None:
        tk = current_tk()
        rel = init_rel if depth == 0 else _cell_relief(cells_csr[0], cells_csr[1], cells_csr[2], init_prcs)
        vals, prcs = init_vals.copy(), init_prcs.copy()
        cur_box = _clip_cmfm_box(shapes, (vals, prcs, rel), box, inputs.curves, tk)
        if cur_box[0] > cur_box[1]:
            return
        cut_cells: set[tuple[int, int, int]] = set()
        # Initial cut round + Voronoi sub-box scan
        v_sl, v_wpt, _v_cp, next_box, _ = scanner((shapes, mm_arr), rel, (vals, prcs), cur_box, (tk, False))
        if next_box[0] > next_box[1]:
            return
        cur_box = next_box
        vals, prcs, rel, _ = _add_base_cuts(nn.space, inputs.curves, pp_box, cells_csr, (vals, prcs, rel), (v_sl, v_wpt), 6, cut_cells)
        vor = scanner((shapes, mm_arr), rel, (vals, prcs), cur_box, (tk, True))
        if vor[3][0] > vor[3][1]:
            return
        if float(np.diag(vor[0]).max()) > 70.0 and vals.shape[0] < _MAX_VERTICES:
            vals, prcs, rel, added = _add_base_cuts(nn.space, inputs.curves, pp_box, cells_csr, (vals, prcs, rel), (vor[0], vor[1]), 6, cut_cells)
            if added > 0:
                vor = scanner((shapes, mm_arr), rel, (vals, prcs), vor[3], (tk, True))
                if vor[3][0] > vor[3][1]:
                    return

        probe_lim = min(_PROBE_CHUNK, stream_chunk)
        while True:
            v_pmn, b_pmn = zero_pmn(prcs.shape[0])
            v_pieces = (vor[0], vor[2], v_pmn, *vor[4], b_pmn, _NO_TIMING)
            surv, ok = _probe_all_pieces(space, orig_ids, mini_sig, prcs, v_pieces, False, probe_lim)
            if ok:
                if surv.shape[0] > 0:
                    eval_fresh(surv, _max_base_phi(shapes, vor[3], inputs.curves))
                return
            if vals.shape[0] < _MAX_VERTICES:
                vals, prcs, rel, added = _add_base_cuts(nn.space, inputs.curves, pp_box, cells_csr, (vals, prcs, rel), (vor[0], vor[1]), 6, cut_cells)
                if added > 0:
                    vor = scanner((shapes, mm_arr), rel, (vals, prcs), vor[3], (current_tk(), True))
                    if vor[3][0] > vor[3][1]:
                        return
                    continue
            break

        # Saturated 32 vertices with > probe_lim leaves: hierarchically split along widest axis, else stream caplessly.
        sbox = vor[3]
        if depth < _MAX_SPLIT_DEPTH:
            cm_span, fm_span = sbox[1] - sbox[0], sbox[3] - sbox[2]
            ft_lo, ft_hi = int(mm_arr[:, 0].min()), int(mm_arr[:, 1].max())
            ff_lo, ff_hi = int(mm_arr[:, 2].min()), int(mm_arr[:, 3].max())
            ft_span, ff_span = ft_hi - ft_lo, ff_hi - ff_lo
            best_span = max(cm_span, fm_span, ft_span, ff_span)
            if best_span >= 4:
                if ft_span == best_span or ff_span == best_span:
                    axis, mid = (0, (ft_lo + ft_hi) // 2) if ft_span >= ff_span else (1, (ff_lo + ff_hi) // 2)
                    left, right = _split_base_surfaces(shapes, cells_csr, axis, mid)
                    if left is not None and right is not None:
                        solve_region(*left, sbox, depth + 1)
                        solve_region(*right, sbox, depth + 1)
                        return
                if cm_span >= fm_span and cm_span >= 2:
                    mid = (sbox[0] + sbox[1]) // 2
                    solve_region(shapes, cells_csr, mm_arr, (sbox[0], mid, sbox[2], sbox[3]), depth + 1)
                    solve_region(shapes, cells_csr, mm_arr, (mid + 1, sbox[1], sbox[2], sbox[3]), depth + 1)
                    return
                if fm_span >= 2:
                    mid = (sbox[2] + sbox[3]) // 2
                    solve_region(shapes, cells_csr, mm_arr, (sbox[0], sbox[1], sbox[2], mid), depth + 1)
                    solve_region(shapes, cells_csr, mm_arr, (sbox[0], sbox[1], mid + 1, sbox[3]), depth + 1)
                    return

        max_phi = _max_base_phi(shapes, sbox, inputs.curves)
        v_pmn, b_pmn = zero_pmn(prcs.shape[0])
        v_pieces = (vor[0], vor[2], v_pmn, *vor[4], b_pmn, _NO_TIMING)
        _stream_all_pieces(space, orig_ids, mini_sig, prcs, v_pieces, False, stream_chunk, lambda chunk: eval_fresh(chunk, max_phi))

    solve_region(shapes0, (cstart0, cft0, cff0), mm0, cmfm_box, 0)
    signed = _reduce_dual_space(space, orig_ids, signed=True)
    dual = DualState(space, orig_ids, signed, gear_rank, mini_sig, min_s, max_s, max_pre_pp, init_vals, init_prcs, (all_g, all_r, all_s))
    return ExactBaseSolve(sel, dual, n_eval)


# --- 4. Public Entry Point: Exact FG Pincer Search -----------------------------------------------------------


def _eff_keys_batch(genomes: np.ndarray, gear_rank: np.ndarray, mini_sig: np.ndarray) -> np.ndarray:
    """Canonical sorted `(gear_rank(6), mini_sig(3))` effective keys matching `_eff_key` and `select_top_effective`."""
    return np.column_stack((np.sort(gear_rank[genomes[:, :6]], axis=1), np.sort(mini_sig[genomes[:, 6:9]], axis=1)))


def _fresh_eff_with_keys(
    genomes: np.ndarray, gear_rank: np.ndarray, mini_sig: np.ndarray, scored_eff: set[tuple[int, ...]]
) -> tuple[list[int], list[tuple[int, ...]]]:
    """Return `(indices, eff_keys)` for first-occurrence rows whose effective key is not in `scored_eff`."""
    if genomes.shape[0] == 0:
        return [], []
    eks = _eff_keys_batch(genomes, gear_rank, mini_sig)
    keep_idx: list[int] = []
    keep_ek: list[tuple[int, ...]] = []
    batch_seen: set[tuple[int, ...]] = set()
    for idx, ek in enumerate(map(tuple, eks.tolist())):
        if ek not in scored_eff and ek not in batch_seen:
            batch_seen.add(ek)
            keep_idx.append(idx)
            keep_ek.append(ek)
    return keep_idx, keep_ek


def _refresh_tk(elig: dict, tk_box: list[float], limit: int) -> None:
    if len(elig) >= limit:
        tk_box[0] = float(sorted((v[0] for v in elig.values()), reverse=True)[limit - 1]) - 1.0e-3


def _score_and_record_precomputed(
    batch: tuple[np.ndarray, np.ndarray, np.ndarray],
    evaluate_fg: FgBatchEvaluator,
    eff_tables: tuple[np.ndarray, np.ndarray],
    state: tuple[dict, dict, set, dict, list[float]],
    min_fg_floor: int,
    limit: int,
    pre_eks: list[tuple[int, ...]] | None = None,
) -> None:
    """Score eligible-floored FG on genomes with precomputed Base `(b_res, b_st)` and update `elig` + cached `tk`."""
    genomes, b_res, b_st = batch
    if genomes.shape[0] == 0:
        return
    gear_rank, mini_sig = eff_tables
    elig, all_fg, scored_eff, checked_floor, tk_box = state
    b_scores = b_res[:, 0].tolist()
    st_keys = [tuple(row) for row in b_st.tolist()]
    fresh_idx: list[int] = []
    fresh_floors: list[int] = []
    batch_min_floor: dict[tuple[int, ...], int] = {}
    for idx, (bsc, key) in enumerate(zip(b_scores, st_keys, strict=True)):
        if key in all_fg:
            continue
        req = max(min_fg_floor, bsc + 1)
        if checked_floor.get(key, 1 << 60) <= req:
            continue
        prev = batch_min_floor.get(key)
        if prev is None or req < prev:
            batch_min_floor[key] = req
            fresh_idx.append(idx)
            fresh_floors.append(req)
    if fresh_idx:
        extra = evaluate_fg(
            np.ascontiguousarray(b_st[fresh_idx], dtype=np.int32),
            np.asarray(fresh_floors, dtype=np.int64),
        )
        all_fg.update(extra)
        for key, req in batch_min_floor.items():
            if key not in all_fg and req < checked_floor.get(key, 1 << 60):
                checked_floor[key] = req
    eks_iter = pre_eks if pre_eks is not None else map(tuple, _eff_keys_batch(genomes, gear_rank, mini_sig).tolist())
    # Skip dominated rows strictly below the current #limit cutoff (keeping all ties at #limit for deterministic hashing).
    cutoff = int(tk_box[0] + 0.5) if len(elig) >= limit else 0
    changed = False
    for idx, (ek, bsc, key) in enumerate(zip(eks_iter, b_scores, st_keys, strict=True)):
        scored_eff.add(ek)
        winner = all_fg.get(key)
        if winner is None:
            continue
        fsc = int(winner.inner_row[0])
        if fsc > bsc and fsc >= cutoff and (ek not in elig or fsc > elig[ek][0]):
            elig[ek] = (fsc, key, tuple(genomes[idx].tolist()), b_res[idx].copy(), b_st[idx].copy())
            changed = True
    if changed:
        _refresh_tk(elig, tk_box, limit)


def _genomes_base_stats7(genomes: np.ndarray, inputs: SearchInputs) -> np.ndarray:
    """Compute exact pre-gem `[PP, CM, FM, primary, secondary, FT, FF]` for `(N, 9)` genomes on CPU."""
    st = inputs.base_fixed_stats_arr[None, :] + inputs.item_stats[genomes].sum(axis=1)
    cf = inputs.color_flags
    p_w = np.array([cf["is_p_ft"], cf["is_p_ff"], cf["is_p_fm"], cf["is_p_cm"], cf["is_p_pp"]], dtype=np.int32)
    s_w = np.array([cf["is_s_ft"], cf["is_s_ff"], cf["is_s_fm"], cf["is_s_cm"], cf["is_s_pp"]], dtype=np.int32)
    out = np.empty((genomes.shape[0], 7), dtype=np.int32)
    out[:, :3] = st[:, :3]
    out[:, 3] = st[:, 5:10] @ p_w
    out[:, 4] = st[:, 5:10] @ s_w
    out[:, 5:7] = st[:, 3:5]
    return out


def _score_and_record_fg(
    genomes: np.ndarray,
    evaluators: tuple[BatchEvaluator, FgBatchEvaluator],
    eff_tables: tuple[np.ndarray, np.ndarray],
    state: tuple[dict, dict, set, dict, list[float]],
    min_fg_floor: int,
    limit: int,
    pre_eks: list[tuple[int, ...]] | None = None,
    inputs: SearchInputs | None = None,
) -> None:
    """Evaluate exact Base and eligible-floored FG scores for `genomes`, recording all `FG > Base` winners.

    When `min_fg_floor > 0` and `inputs` is supplied, scores floored FG first on CPU-summed `base_stats` and calls GPU
    Base evaluation ONLY on loadouts whose exact FG score reaches `min_fg_floor` (eliminating ~90% of Base GPU work).
    """
    if genomes.shape[0] == 0:
        return
    evaluate_batch, evaluate_fg = evaluators
    if min_fg_floor > 0 and inputs is not None:
        gear_rank, mini_sig = eff_tables
        elig, all_fg, scored_eff, checked_floor, tk_box = state
        b_st = _genomes_base_stats7(genomes, inputs)
        st_keys = [tuple(row) for row in b_st.tolist()]
        fresh_idx: list[int] = []
        batch_seen_k: set[tuple[int, ...]] = set()
        for idx, key in enumerate(st_keys):
            if key in all_fg or key in batch_seen_k or checked_floor.get(key, 1 << 60) <= min_fg_floor:
                continue
            batch_seen_k.add(key)
            fresh_idx.append(idx)
        if fresh_idx:
            extra = evaluate_fg(
                np.ascontiguousarray(b_st[fresh_idx], dtype=np.int32),
                np.full(len(fresh_idx), min_fg_floor, dtype=np.int64),
            )
            all_fg.update(extra)
            for key in batch_seen_k:
                if key not in all_fg and min_fg_floor < checked_floor.get(key, 1 << 60):
                    checked_floor[key] = min_fg_floor
        eks_list = pre_eks if pre_eks is not None else list(map(tuple, _eff_keys_batch(genomes, gear_rank, mini_sig).tolist()))
        cutoff = max(min_fg_floor, int(tk_box[0] + 0.5) if len(elig) >= limit else 0)
        cand_idx: list[int] = []
        for idx, (ek, key) in enumerate(zip(eks_list, st_keys, strict=True)):
            scored_eff.add(ek)
            w = all_fg.get(key)
            if w is not None and int(w.inner_row[0]) >= cutoff:
                cand_idx.append(idx)
        if not cand_idx:
            return
        sub_g = genomes[cand_idx]
        sub_r, sub_s = evaluate_batch(sub_g, 0, None)
        changed = False
        for li, idx in enumerate(cand_idx):
            ek, key = eks_list[idx], st_keys[idx]
            fsc = int(all_fg[key].inner_row[0])
            if fsc > int(sub_r[li, 0]) and (ek not in elig or fsc > elig[ek][0]):
                elig[ek] = (fsc, key, tuple(sub_g[li].tolist()), sub_r[li].copy(), sub_s[li].copy())
                changed = True
        if changed:
            _refresh_tk(elig, tk_box, limit)
        return
    b_res, b_st = evaluate_batch(genomes, 0, None)
    _score_and_record_precomputed((genomes, b_res, b_st), evaluate_fg, eff_tables, state, min_fg_floor, limit, pre_eks)


def _seed_fg_eligible(
    inputs: SearchInputs,
    selection: LoadoutSelection,
    evaluators: tuple[BatchEvaluator, FgBatchEvaluator],
    eff_tables: tuple[np.ndarray, np.ndarray],
    state: tuple[dict, dict, set, dict, list[float]],
    limit: int,
    max_rounds: int = 3,
    n_centers: int = 10,
    *,
    neighbors: tuple[np.ndarray, np.ndarray],
) -> None:
    """Fast 1-swap FG-guided seeding to establish initial `FG > Base` incumbents."""
    elig, _all_fg, scored_eff, _checked, tk_box = state
    gear_rank, mini_sig = eff_tables
    seen_g: set[tuple[int, ...]] = {(*row[:6], *sorted(row[6:9])) for row in selection.genomes.tolist()}
    centers: list[tuple[int, ...]] = [v[2] for v in sorted(elig.values(), key=lambda x: -x[0])[:n_centers]]
    if len(centers) < n_centers:
        for row in selection.genomes[:n_centers].tolist():
            key = (*row[:6], *sorted(row[6:9]))
            if key not in centers:
                centers.append(key)
                if len(centers) >= n_centers:
                    break
    for _ in range(max_rounds):
        nb = _expand_neighbors(centers, seen_g, neighbors)
        keep_idx, keep_ek = _fresh_eff_with_keys(nb, gear_rank, mini_sig, scored_eff)
        if not keep_idx:
            break
        old_tk = tk_box[0]
        floor_i = int(old_tk + 0.5) if len(elig) >= limit else 0
        _score_and_record_fg(nb[keep_idx], evaluators, eff_tables, state, floor_i, limit, keep_ek, inputs)
        if len(elig) >= limit and tk_box[0] <= old_tk + 0.5:
            break
        centers = [v[2] for v in sorted(elig.values(), key=lambda x: -x[0])[:n_centers]]
        if not centers:
            break


def _max_fg_phi(sh_e: np.ndarray, box: tuple[int, int, int, int], curves: StatCurves) -> float:
    if sh_e.shape[0] == 0 or box[0] > box[1]:
        return 1.0
    c_hi = float(curves.f64["Combo Multiplier"][box[1]])
    f_hi = float(curves.f64["Fever Multiplier"][box[3]])
    return float(((sh_e[:, 0] * c_hi + sh_e[:, 2]) * f_hi + (sh_e[:, 1] * c_hi + sh_e[:, 3])).max())


def _remap_wpt(v_wpt: np.ndarray, alive: np.ndarray) -> None:
    """Remap active worst-point surface indices in-place after boolean compaction `arr = arr[alive]`."""
    old_to_new = np.cumsum(alive, dtype=np.int32) - 1
    in_bounds = (v_wpt[:, 0] >= 0) & (v_wpt[:, 0] < alive.shape[0])
    v_wpt[in_bounds, 0] = old_to_new[v_wpt[in_bounds, 0]]


def _pincer_pieces(vor_out: tuple, do_timing: bool) -> tuple:
    # This memo belongs to the region and floor of the scan that supplied the cells.
    b_sl, b_cp, b_mn, b_pmn, cells = vor_out[8]
    size = MAX_STAT + STAT_GEM_GAIN_FEVER + 1
    timing = (cells, np.full((size, size, 5), -1, dtype=np.int16)) if do_timing else _NO_TIMING
    return vor_out[0], vor_out[4], vor_out[5], b_sl, b_cp, b_mn, b_pmn, timing


def _fg_dual_seed_chunk(
    dual: DualState, mini_sig: np.ndarray, tot_p: np.ndarray, vor_out: tuple, eval_fn: Callable[[np.ndarray], float]
) -> None:
    """Evaluate the first 2,048 leaves from the highest-slack Pincer piece to lift `tk` if 1-swap missed the FG cluster."""
    v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing = _pincer_pieces(vor_out, False)
    diag = np.diag(v_sl)
    act_m = np.flatnonzero(diag > -1.0e17)
    if act_m.size == 0:
        return
    wm = int(act_m[np.argmax(diag[act_m])])
    b0, b1 = wm * _SUB_BINS, (wm + 1) * _SUB_BINS
    act_b = np.flatnonzero(b_sl[b0:b1, wm] > -1.0e17)
    if act_b.size == 0:
        return
    items6, starts, _g6, fixed6 = dual.space
    bounds = _piece_bounds(items6, starts, tot_p)
    prepared = _prep_piece_tables(items6, starts, dual.orig_ids, mini_sig, bounds, wm, v_sl[wm])
    if prepared is None:
        return
    compact, tables, stat_tables = prepared
    st0 = _init_dfs_state(compact, fixed6[:5].astype(np.int32), tot_p.shape[0])
    seed_buf = np.empty((2048, 9), dtype=np.int32)
    w_s, _ = _dfs_piece_chunk(
        compact, tables, stat_tables,
        (tot_p, v_sl[wm], v_cp[wm], v_pmn[wm], wm, True, timing),
        (b_sl[b0 + act_b], b_cp[b0 + act_b], b_mn[b0 + act_b], b_pmn[b0 + act_b]),
        st0, seed_buf,
    )
    if w_s > 0:
        eval_fn(seed_buf[:w_s])


def _pool_cardinality(slot_count: np.ndarray) -> int:
    n = 1
    for s in range(6):
        c = int(slot_count[s])
        if c > 1:
            n *= c
    m = int(slot_count[6])
    return n * comb(m, 3)


def _pincer_dual_seed(
    base1: float,
    zero_pack: tuple,
    scan_at: Callable[[tuple, tuple[int, int, int, int], float], tuple],
    dual: DualState,
    points: np.ndarray,
    pp_box: tuple[int, int],
    base_lams: np.ndarray,
    seed_hooks: tuple[Callable[[np.ndarray], None], Callable[[], None], Callable[[], int], int],
) -> None:
    """When Base 1-swap finds `< limit` eligible FG loadouts, descend Pincer thresholds to jump straight into the top FG cluster."""
    score_wins, expand_1swap, elig_count, limit = seed_hooks
    if base1 <= 0.0:
        return
    sh_e, sh_g, u_mm, fg_box = zero_pack
    if sh_e.shape[0] == 0:
        return
    for frac in (0.99, 0.96, 0.92, 0.87, 0.80, 0.72, 0.60, 0.45, 0.25):
        if elig_count() >= limit:
            return
        t_try = base1 * frac
        v_sl, v_wpt, v_wpre, v_wk = scan_at((sh_e, sh_g, u_mm), fg_box, t_try)[:4]
        act = np.flatnonzero(np.diag(v_sl) > -1.0e17)
        if act.size == 0:
            continue
        wins: list[tuple[int, ...]] = []
        for m in act.tolist():
            bu, bcm, bfm = v_wpt[m].tolist()
            pft, pff = v_wpre[m].tolist()
            ke, kf = v_wk[m].tolist()
            ft, ff = int(u_mm[bu, 0]), int(u_mm[bu, 2])
            t_post = np.array([0.0, float(bcm), float(bfm), float(ft), float(ff)], dtype=np.float64)
            p_lo = np.array([0.0, 0.0, 0.0, float(pft), float(pff)], dtype=np.float64)
            _, _, win = _optimize_10p_at(dual.signed.space, points, pp_box, dual.max_pre_pp, t_post, p_lo, (ke, kf), base_lams[m])
            ids = dual.signed.orig_ids[win].tolist()
            g_ids = (*ids[:6], *sorted(ids[6:9]))
            if g_ids not in wins:
                wins.append(g_ids)
        if wins:
            before = elig_count()
            score_wins(np.asarray(wins, dtype=np.int32))
            if elig_count() > before:
                expand_1swap()


def _pick_violated_split(
    dual: DualState,
    tot_p: np.ndarray,
    cur_box: tuple[int, int, int, int],
    u_mm: np.ndarray,
    wpt: tuple[int, int, int],
) -> tuple[int, int] | None:
    """General integer-programming violated-item branching: find `(axis, mid)` (`axis` in 1=CM, 2=FM, 3=FT, 4=FF)
    where a dual-winning item `i` forces `min_stat_d(i) > target_d`, so splitting `coord <= mid` vs `coord > mid`
    provably eliminates `i` in the left child via `_filter_fg_dual` and removes the fake worst point from the right."""
    items6, starts, _gems6, fixed6 = dual.space
    slot_mins = np.empty((7, 5), dtype=np.int64)
    for s in range(6):
        slot_mins[s] = items6[starts[s] : starts[s + 1], :5].min(axis=0)
    m_sorted = np.sort(items6[starts[6] : starts[7], :5], axis=0)
    slot_mins[6] = m_sorted[0] + m_sorted[1] + m_sorted[2]
    m_two = m_sorted[0] + m_sorted[1]
    tot_min = fixed6[:5] + slot_mins.sum(axis=0)

    worths = items6[:, 5].astype(np.float64) + items6[:, :5] @ tot_p
    win: list[tuple[int, int]] = []
    for s in range(6):
        s0, s1 = int(starts[s]), int(starts[s + 1])
        win.append((s, s0 + int(np.argmax(worths[s0:s1]))))
    m0, m1 = int(starts[6]), int(starts[7])
    top3 = np.argpartition(-worths[m0:m1], min(2, m1 - m0 - 1))[:3]
    for k in top3.tolist():
        win.append((6, m0 + k))

    bu, bcm, bfm = wpt
    t_vals = (bcm, bfm, int(u_mm[bu, 0]), int(u_mm[bu, 2]))
    lo_hi = (
        (cur_box[0], cur_box[1]),
        (cur_box[2], cur_box[3]),
        (int(u_mm[:, 0].min()), int(u_mm[:, 0].max())),
        (int(u_mm[:, 2].min()), int(u_mm[:, 2].max())),
    )
    best_score, best_split = 0.0, None
    for s, idx in win:
        other = (tot_min - slot_mins[6] + m_two) if s == 6 else (tot_min - slot_mins[s])
        req = other + items6[idx, :5]
        item_gain = max(1.0, float(items6[idx, 5]))
        for d in range(1, 5):
            lo_d, hi_d = lo_hi[d - 1]
            t_d = t_vals[d - 1]
            sv = min(MAX_STAT, int(req[d]))
            if lo_d < sv <= hi_d and sv > t_d:
                sc = item_gain * float(sv - t_d)
                if sc > best_score:
                    best_score = sc
                    best_split = (d, sv - 1)
    return best_split


def _split_fg_children(
    sh_e: np.ndarray,
    sh_g: np.ndarray,
    u_mm: np.ndarray,
    cur_box: tuple[int, int, int, int],
    dual: DualState,
    tot_p: np.ndarray,
    wpt: tuple[int, int, int],
) -> tuple[tuple, tuple] | None:
    """Partition an FG region into two disjoint, exhaustive children (violated-item split first, else widest axis)."""
    vsplit = _pick_violated_split(dual, tot_p, cur_box, u_mm, wpt)
    if vsplit is not None:
        axis, mid = vsplit
        if axis in (3, 4):
            col = 0 if axis == 3 else 2
            lm = u_mm[:, col] <= mid
            rm = ~lm
            if np.any(lm) and np.any(rm):
                return (sh_e[lm], sh_g[lm], u_mm[lm], cur_box), (sh_e[rm], sh_g[rm], u_mm[rm], cur_box)
        elif axis == 1:
            return (
                (sh_e, sh_g, u_mm, (cur_box[0], mid, cur_box[2], cur_box[3])),
                (sh_e, sh_g, u_mm, (mid + 1, cur_box[1], cur_box[2], cur_box[3])),
            )
        else:
            return (
                (sh_e, sh_g, u_mm, (cur_box[0], cur_box[1], cur_box[2], mid)),
                (sh_e, sh_g, u_mm, (cur_box[0], cur_box[1], mid + 1, cur_box[3])),
            )
    cm_span, fm_span = cur_box[1] - cur_box[0], cur_box[3] - cur_box[2]
    ft_lo, ft_hi = int(u_mm[:, 0].min()), int(u_mm[:, 0].max())
    ff_lo, ff_hi = int(u_mm[:, 2].min()), int(u_mm[:, 2].max())
    ft_span, ff_span = ft_hi - ft_lo, ff_hi - ff_lo
    best_span = max(cm_span, fm_span, ft_span, ff_span)
    if best_span < 4:
        return None
    if ft_span == best_span or ff_span == best_span:
        col, mid = (0, (ft_lo + ft_hi) // 2) if ft_span >= ff_span else (2, (ff_lo + ff_hi) // 2)
        lm = u_mm[:, col] <= mid
        rm = ~lm
        if np.any(lm) and np.any(rm):
            return (sh_e[lm], sh_g[lm], u_mm[lm], cur_box), (sh_e[rm], sh_g[rm], u_mm[rm], cur_box)
    if cm_span >= fm_span and cm_span >= 2:
        mid = (cur_box[0] + cur_box[1]) // 2
        return (
            (sh_e, sh_g, u_mm, (cur_box[0], mid, cur_box[2], cur_box[3])),
            (sh_e, sh_g, u_mm, (mid + 1, cur_box[1], cur_box[2], cur_box[3])),
        )
    if fm_span >= 2:
        mid = (cur_box[2] + cur_box[3]) // 2
        return (
            (sh_e, sh_g, u_mm, (cur_box[0], cur_box[1], cur_box[2], mid)),
            (sh_e, sh_g, u_mm, (cur_box[0], cur_box[1], mid + 1, cur_box[3])),
        )
    return None


def _cut_stride(box: tuple[int, int, int, int], n_u: int = 0) -> int:
    cm_s, fm_s = box[1] - box[0], box[3] - box[2]
    if n_u > 16384 and cm_s >= 64 and fm_s >= 64:
        return 8
    if cm_s >= 24 and fm_s >= 24:
        return 4
    if cm_s >= 8 and fm_s >= 8:
        return 2
    return 1


def _inherit_pincer_cuts(
    base_n: int,
    pincer: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    v_sl: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Keep the base vertices plus up to 12 active learned parent cuts so split children do not restart from scratch."""
    lams, mus, ve, vf = pincer
    n_j = lams.shape[0]
    if n_j <= base_n:
        return pincer
    diag = np.diag(v_sl)
    extra = np.arange(base_n, n_j)
    act = extra[diag[extra] > -1.0e17]
    pick = act[np.argsort(-diag[act])][:12] if act.size > 0 else extra[-min(8, extra.size) :]
    keep = np.concatenate((np.arange(base_n), pick))
    return lams[keep], mus[keep], ve[keep], vf[keep]


def _probe_stride(box: tuple[int, int, int, int]) -> int:
    return 2 if (box[1] - box[0] >= 4 and box[3] - box[2] >= 4) else 1


def _scan_and_compact(
    run_pincer: Callable,
    surfaces: tuple[np.ndarray, np.ndarray, np.ndarray],
    dual4: tuple,
    box: tuple[int, int, int, int],
    flags: tuple[bool, int],
    d_bounds: tuple[float, int, int],
    *,
    do_timing: bool = False,
) -> tuple | None:
    """Run one GPU Pincer scan and compact surviving surfaces + remapped worst-point indices; returns None if empty."""
    sh_e, sh_g, u_mm = surfaces
    do_sub, stride = flags
    p_out = run_pincer((sh_e, sh_g, u_mm), dual4, box, (do_sub, True, stride, do_timing), d_bounds)
    cur_box, alive = p_out[6], p_out[7]
    if cur_box[0] > cur_box[1] or not np.any(alive):
        return None
    _remap_wpt(p_out[1], alive)
    return p_out, (sh_e[alive], sh_g[alive], u_mm[alive]), cur_box, stride > 1


def _solve_fg_region(
    region: tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]],
    dual: DualState,
    base_pincer: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    curves: StatCurves,
    pp_box: tuple[int, int],
    ops: tuple[Callable, Callable[[], float], Callable[[np.ndarray, float], float]],
    stream_chunk: int,
    depth: int,
) -> None:
    """Hierarchical GPU Pincer Branch-and-Cut + split domain propagation + capless resumable chunked DFS."""
    sh_e, sh_g, u_mm, box = region
    run_pincer, current_tk, eval_fg_fresh = ops
    points = curves.f64["Perfect Points"]
    if depth > 0:
        filtered = _filter_fg_dual(dual, u_mm, box)
        if filtered is None:
            return
        if filtered is not dual:
            dual = filtered
            pp_box = (int(dual.min_s[0]), int(dual.max_s[0]))
            b_ve, b_vf = _eval_10p_caps_batch(dual.signed.space, points, pp_box, dual.max_pre_pp, base_pincer[0], base_pincer[1])
            base_pincer = (base_pincer[0], base_pincer[1], b_ve, b_vf)
    base_lams, base_mus, base_ve, base_vf = base_pincer
    root_base_n = min(11, base_lams.shape[0])
    d_bounds = ((2.0 / 3.0) * float(points[pp_box[0]]) - 150.0, int(dual.min_s[3]), int(dual.min_s[4]))
    probe_lim = min(_PROBE_CHUNK, stream_chunk)
    lams, mus, ve, vf = base_lams.copy(), base_mus.copy(), base_ve.copy(), base_vf.copy()
    pending_wins: list[tuple[int, ...]] = []
    cur_box, subs, is_coarse = box, None, False

    def flush_wins() -> None:
        if pending_wins:
            eval_fg_fresh(np.asarray(pending_wins, dtype=np.int32), _max_fg_phi(sh_e, cur_box, curves))
            pending_wins.clear()

    def try_probe(p_out_cur: tuple) -> bool:
        v_pieces = _pincer_pieces(p_out_cur, False)
        surv, ok = _probe_all_pieces(dual.space, dual.orig_ids, dual.mini_sig, lams + mus, v_pieces, True, probe_lim)
        if ok and surv.shape[0] > 0:
            eval_fg_fresh(surv, _max_fg_phi(sh_e, cur_box, curves))
        return ok

    for restart in range(3):
        box_area = (box[1] - box[0] + 1) * (box[3] - box[2] + 1)
        init_sub = sh_e.shape[0] <= 2048 and box_area <= 3500
        st0 = _probe_stride(box) if init_sub else _cut_stride(box, sh_e.shape[0])
        res = _scan_and_compact(run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), box, (init_sub, st0), d_bounds)
        if res is None:
            return
        p_out, (sh_e, sh_g, u_mm), cur_box, is_coarse = res
        subs = p_out[8]
        cut_keys: set[tuple[int, ...]] = set()
        prev_max_sl, probed_nj = 1.0e18, 0

        while True:
            diag = np.diag(p_out[0])
            act_sl = diag[diag > -1.0e17]
            if act_sl.size == 0 and not is_coarse:
                return
            max_sl = float(act_sl.max()) if act_sl.size > 0 else 0.0
            if max_sl > 150.0 and max_sl > prev_max_sl * 0.99 and depth < _MAX_SPLIT_DEPTH and current_tk() > 0.0:
                flush_wins()
                break
            prev_max_sl = max_sl
            ready_probe = (
                act_sl.size == 0 or current_tk() <= 0.0 or lams.shape[0] >= _MAX_VERTICES
                or (max_sl <= 55.0 and (probed_nj == 0 or lams.shape[0] >= probed_nj + 6))
            )
            if ready_probe:
                flush_wins()
                if lams.shape[0] >= _MAX_VERTICES and max_sl > 150.0 and depth < _MAX_SPLIT_DEPTH and current_tk() > 0.0:
                    break
                if subs is None or (act_sl.size == 0 and is_coarse):
                    p_st = 1 if (act_sl.size == 0 or lams.shape[0] >= _MAX_VERTICES) else _probe_stride(cur_box)
                    res = _scan_and_compact(run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box, (True, p_st), d_bounds)
                    if res is None:
                        return
                    p_out, (sh_e, sh_g, u_mm), cur_box, is_coarse = res
                    subs = p_out[8]
                if try_probe(p_out):
                    return
                if is_coarse and lams.shape[0] >= _MAX_VERTICES:
                    res = _scan_and_compact(run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box, (True, 1), d_bounds)
                    if res is None:
                        return
                    p_out, (sh_e, sh_g, u_mm), cur_box, is_coarse = res
                    subs = p_out[8]
                    if try_probe(p_out):
                        return
                probed_nj = lams.shape[0]
                if lams.shape[0] >= _MAX_VERTICES:
                    break
            lams, mus, ve, vf, dual_wins, added = _add_pincer_cuts(
                dual.signed.space, dual.signed.orig_ids, curves, pp_box, u_mm,
                (lams, mus, ve, vf), p_out[:4], (8, dual.max_pre_pp, cut_keys),
            )
            if dual_wins:
                pending_wins.extend(dual_wins)
                if len(pending_wins) >= 16 or current_tk() <= 0.0:
                    flush_wins()
            if added == 0:
                flush_wins()
                if max_sl <= 150.0:
                    if subs is None or is_coarse:
                        res = _scan_and_compact(
                            run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box, (True, _probe_stride(cur_box)), d_bounds
                        )
                        if res is None:
                            return
                        p_out, (sh_e, sh_g, u_mm), cur_box, is_coarse = res
                        subs = p_out[8]
                    if try_probe(p_out):
                        return
                break
            res = _scan_and_compact(
                run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box,
                (False, _cut_stride(cur_box, sh_e.shape[0])), d_bounds,
            )
            if res is None:
                return
            p_out, (sh_e, sh_g, u_mm), cur_box, is_coarse = res
            subs = p_out[8]

        flush_wins()
        old_tk = current_tk()
        if restart < 2 and subs is not None and not is_coarse:
            max_phi = _max_fg_phi(sh_e, cur_box, curves)
            _fg_dual_seed_chunk(dual, dual.mini_sig, lams + mus, p_out, lambda arr: eval_fg_fresh(arr, max_phi))
            if current_tk() > old_tk + 1.0:
                lams, mus, ve, vf = _inherit_pincer_cuts(root_base_n, (lams, mus, ve, vf), p_out[0])
                box = cur_box
                continue
        break

    if depth < _MAX_SPLIT_DEPTH:
        if is_coarse and float(np.diag(p_out[0]).max()) <= -1.0e17:
            res = _scan_and_compact(run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box, (False, 1), d_bounds)
            if res is None:
                return
            p_out, (sh_e, sh_g, u_mm), cur_box, is_coarse = res
            subs = p_out[8]
        wm = int(np.argmax(np.diag(p_out[0])))
        children = _split_fg_children(sh_e, sh_g, u_mm, cur_box, dual, lams[wm] + mus[wm], tuple(int(v) for v in p_out[1][wm].tolist()))
        if children is not None:
            child_pincer = _inherit_pincer_cuts(root_base_n, (lams, mus, ve, vf), p_out[0])
            _solve_fg_region(children[0], dual, child_pincer, curves, pp_box, ops, stream_chunk, depth + 1)
            _solve_fg_region(children[1], dual, child_pincer, curves, pp_box, ops, stream_chunk, depth + 1)
            return

    res = _scan_and_compact(
        run_pincer, (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box, (True, 1), d_bounds, do_timing=True,
    )
    if res is None:
        return
    p_out, (sh_e, sh_g, u_mm), cur_box, _ = res
    max_phi = _max_fg_phi(sh_e, cur_box, curves)
    v_pieces = _pincer_pieces(p_out, True)
    _stream_all_pieces(
        dual.space, dual.orig_ids, dual.mini_sig, lams + mus, v_pieces, True, stream_chunk,
        lambda chunk: eval_fg_fresh(chunk, max_phi),
    )


def _filter_fg_dual(dual: DualState, u_mm: np.ndarray, box: tuple[int, int, int, int]) -> DualState | None:
    """Drop items that cannot reach ANY surviving exact FG `(ft, ff)` cell in `u_mm` or `box` (e.g. `stat=999` items when `(160,160)` has `FG == Base`)."""
    if u_mm.shape[0] == 0:
        return None
    items6, starts, gems6, fixed6 = dual.space
    _lo_cm, hi_cm, _lo_fm, hi_fm = box
    neg_inf = -(1 << 30)
    max_ff_at = np.full(MAX_STAT + 1, neg_inf, dtype=np.int64)
    fts, ffs = u_mm[:, 0], u_mm[:, 2]
    eff_ff = np.where(ffs >= MAX_STAT, 1 << 30, ffs).astype(np.int64)
    np.maximum.at(max_ff_at, np.minimum(fts, MAX_STAT), eff_ff)
    for x in range(MAX_STAT - 1, -1, -1):
        if max_ff_at[x + 1] > max_ff_at[x]:
            max_ff_at[x] = max_ff_at[x + 1]

    slot_mins = np.empty((7, 5), dtype=np.int64)
    for s in range(6):
        slot_mins[s] = items6[starts[s] : starts[s + 1], :5].min(axis=0)
    mspan = items6[starts[6] : starts[7], :5]
    m_sorted = np.sort(mspan, axis=0)
    slot_mins[6] = m_sorted[0] + m_sorted[1] + m_sorted[2]
    m_two = m_sorted[0] + m_sorted[1]
    tot_min = fixed6[:5] + slot_mins.sum(axis=0)

    keep_mask = np.ones(items6.shape[0], dtype=bool)
    new_starts = [0]
    for s in range(7):
        s0, s1 = int(starts[s]), int(starts[s + 1])
        other = (tot_min - slot_mins[6] + m_two) if s == 6 else (tot_min - slot_mins[s])
        sub = items6[s0:s1, :5] + other[None, :]
        ok = np.ones(s1 - s0, dtype=bool)
        if hi_cm < MAX_STAT:
            ok &= sub[:, 1] <= hi_cm
        if hi_fm < MAX_STAT:
            ok &= sub[:, 2] <= hi_fm
        idx_ft = np.clip(sub[:, 3], 0, MAX_STAT)
        ok &= sub[:, 4] <= max_ff_at[idx_ft]
        n_ok = int(ok.sum())
        if n_ok < (3 if s == 6 else 1):
            return None
        keep_mask[s0:s1] = ok
        new_starts.append(new_starts[-1] + n_ok)

    if bool(keep_mask.all()):
        return dual
    k_items = items6[keep_mask]
    k_orig = dual.orig_ids[keep_mask]
    k_starts = np.asarray(new_starts, dtype=np.int64)
    min_s, max_s = fixed6[:5].copy(), fixed6[:5].copy()
    for s in range(6):
        sp = k_items[k_starts[s] : k_starts[s + 1], :5]
        min_s += sp.min(axis=0)
        max_s += sp.max(axis=0)
    ms = np.sort(k_items[k_starts[6] : k_starts[7], :5], axis=0)
    min_s += ms[0] + ms[1] + ms[2]
    max_s += ms[-1] + ms[-2] + ms[-3]
    gains = np.array([STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_FEVER], dtype=np.int64)
    space = (k_items, k_starts, gems6, fixed6)
    return DualState(
        space, k_orig, _reduce_dual_space(space, k_orig, signed=True), dual.gear_rank, dual.mini_sig,
        np.clip(min_s, 0, MAX_STAT), np.clip(max_s + GEM_BUDGET * gains, 0, MAX_STAT),
        int(max_s[0]), dual.init_values, dual.init_prices,
    )


def _fg_dual_ceiling(sh_e: np.ndarray, u_mm: np.ndarray, box: tuple[int, int, int, int], base_lams: np.ndarray, base_ve: np.ndarray, curves: StatCurves) -> float:
    """Fast scale-invariant upper bound on FG #1 in the filtered FG space (immune to eliminated custom-item outliers)."""
    if sh_e.shape[0] == 0 or box[0] > box[1]:
        return 0.0
    nn = np.all(base_lams >= 0.0, axis=1)
    return float(
        _fg_dual_ceiling_jit(
            sh_e, u_mm, box, base_lams[nn], base_ve[nn, GEM_BUDGET],
            curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"],
        )
    )


def _init_pincer_dual(dual: DualState, points: np.ndarray, pp_box: tuple[int, int]):
    """Build 5-axis Step-Up costs and initial Pincer vertices (including signed gem-zeroing vertices)."""
    gems6 = dual.space[2]
    cost_e, cost_f, w_ov_m_ff, w_ov_m_ft = _precompute_pincer_costs(points, pp_box[0], gems6, _PINCER_K_MAX)
    z_cm, z_fm = -float(gems6[1, 5]) / STAT_GEM_GAIN_NORMAL, -float(gems6[2, 5]) / STAT_GEM_GAIN_FEVER
    z_ft, z_ff = -float(gems6[3, 5]) / STAT_GEM_GAIN_FEVER, -float(gems6[4, 5]) / STAT_GEM_GAIN_FEVER
    base_lams = np.vstack((
        dual.init_prices,
        np.array([
            [0.0, 0.0, 0.0, 0.0, 0.0],
            [0.8, 1.5, 1.5, 0.8, 0.8],
            [0.8, z_cm, z_fm, 0.0, 0.0],
            [0.8, z_cm, z_fm, z_ft, z_ff],
            [0.0, z_cm, z_fm, z_ft, z_ff],
        ], dtype=np.float64),
    ))
    base_mus = np.zeros_like(base_lams)
    base_ve, base_vf = _eval_10p_caps_batch(dual.signed.space, points, pp_box, dual.max_pre_pp, base_lams, base_mus)
    return (cost_e, cost_f, float(w_ov_m_ff), float(w_ov_m_ft)), (base_lams, base_mus, base_ve, base_vf)


def _seed_elig_from_base(
    selection: LoadoutSelection, all_fg: dict[tuple[int, ...], Any], gear_rank: np.ndarray, mini_sig: np.ndarray
) -> tuple[set[tuple[int, ...]], set[tuple[int, ...]], dict, dict[tuple[int, ...], int]]:
    """Seed eligible FG incumbents and checked-floor memo from Base's already-scored selection."""
    base_eff: set[tuple[int, ...]] = set()
    scored_eff: set[tuple[int, ...]] = set()
    elig: dict[tuple[int, ...], tuple[int, tuple[int, ...], tuple[int, ...], np.ndarray | None, np.ndarray | None]] = {}
    checked_floor: dict[tuple[int, ...], int] = {}
    for g_row, b_sc, st_row in zip(
        selection.genomes.tolist(), selection.scores.tolist(), selection.base_stats.tolist(), strict=True
    ):
        ek = _eff_key(g_row, gear_rank, mini_sig)
        base_eff.add(ek)
        scored_eff.add(ek)
        key = tuple(st_row)
        w = all_fg.get(key)
        if w is None:
            checked_floor[key] = min(checked_floor.get(key, 1 << 60), int(b_sc) + 1)
        else:
            fsc = int(w.inner_row[0])
            if fsc > int(b_sc) and (ek not in elig or fsc > elig[ek][0]):
                elig[ek] = (fsc, key, tuple(g_row), None, None)
    return base_eff, scored_eff, elig, checked_floor


def _pack_outside_fg(
    elig: dict, base_eff: set[tuple[int, ...]], limit: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    outside = sorted((v for ek, v in elig.items() if ek not in base_eff), key=lambda x: -x[0])
    if not outside:
        return np.empty((0, 9), dtype=np.int32), np.empty((0, 7), dtype=np.int32), np.empty((0, 7), dtype=np.int32)
    cutoff = outside[limit - 1][0] if len(outside) >= limit else 0
    kept = [v for v in outside if v[0] >= cutoff]
    return (
        np.asarray([v[2] for v in kept], dtype=np.int32),
        np.asarray([v[3] for v in kept], dtype=np.int32),
        np.asarray([v[4] for v in kept], dtype=np.int32),
    )


def _prepare_fg_seed_state(
    selection: LoadoutSelection,
    dual: DualState,
    evaluate_fg: FgBatchEvaluator,
    limit: int,
) -> tuple[set[tuple[int, ...]], tuple[dict, dict, set, dict, list[float]]]:
    """Score initial `selection` + top-640 Base `seed_pool` in one batched FG call and build mutable FG search state."""
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    eff_tables = (gear_rank, mini_sig)
    top_seed_pool: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    if dual.seed_pool is not None and dual.seed_pool[0].shape[0] > 0:
        sp_g, sp_r, sp_s = dual.seed_pool
        if sp_g.shape[0] > 1024:
            pick = np.argpartition(-sp_r[:, 0], 1024)[:1024]
            top_seed_pool = (sp_g[pick], sp_r[pick], sp_s[pick])
        else:
            top_seed_pool = (sp_g, sp_r, sp_s)
    if top_seed_pool is not None:
        all_fg = evaluate_fg(
            np.vstack((selection.base_stats, top_seed_pool[2])),
            np.concatenate((selection.scores.astype(np.int64) + 1, top_seed_pool[1][:, 0].astype(np.int64) + 1)),
        )
    else:
        all_fg = evaluate_fg(selection.base_stats, selection.scores.astype(np.int64) + 1)
    base_eff, scored_eff, elig, checked_floor = _seed_elig_from_base(selection, all_fg, gear_rank, mini_sig)
    tk_box = [0.0]
    _refresh_tk(elig, tk_box, limit)
    fg_state = (elig, all_fg, scored_eff, checked_floor, tk_box)
    if top_seed_pool is not None:
        sp_g, sp_r, sp_s = top_seed_pool
        keep_idx, keep_ek = _fresh_eff_with_keys(sp_g, gear_rank, mini_sig, scored_eff)
        if keep_idx:
            for bsc, key in zip(sp_r[keep_idx, 0].tolist(), map(tuple, sp_s[keep_idx].tolist()), strict=True):
                if key not in all_fg and bsc + 1 < checked_floor.get(key, 1 << 60):
                    checked_floor[key] = bsc + 1
            _score_and_record_precomputed(
                (sp_g[keep_idx], sp_r[keep_idx], sp_s[keep_idx]), evaluate_fg, eff_tables, fg_state,
                int(tk_box[0]) if tk_box[0] > 0.0 else 0, limit, keep_ek,
            )
    return base_eff, fg_state


def solve_fg_exact(
    inputs: SearchInputs,
    selection: LoadoutSelection,
    frontiers: tuple[FgResponseFrontierScoringBundle, TimelineFrontierGridPayload],
    *,
    limit: int,
    context: tuple[DualState, PincerScanner, FgPincerExtractor, BatchEvaluator, FgBatchEvaluator],
    stream_chunk: int = _FG_STREAM_CHUNK,
) -> ExactFgSolve:
    """Find provably optimal `#1..#limit` eligible Force Greats loadouts (`FG > Base`) via GPU Pincer BnC."""
    bundle, payload = frontiers
    dual, pincer_scan, extract_fg, evaluate_batch, evaluate_fg = context
    timed, curves = inputs.timed_song, inputs.curves
    tl_ctx = (timed.timeline_key, None)
    empty_out = (np.empty((0, 9), dtype=np.int32), np.empty((0, 7), dtype=np.int32), np.empty((0, 7), dtype=np.int32))
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    evaluators, eff_tables = (evaluate_batch, evaluate_fg), (gear_rank, mini_sig)
    base_eff, fg_state = _prepare_fg_seed_state(selection, dual, evaluate_fg, limit)
    elig, all_fg, scored_eff, _checked_floor, tk_box = fg_state

    total_notes = timed.fg_inputs.total_notes
    notes = (min(total_notes, 100), max(0, total_notes - 100))
    margin = float(total_notes) + 4.0
    mn, mx = dual.min_s.tolist(), dual.max_s.tolist()
    pp_box, cmfm_box, ftff_box = (mn[0], mx[0]), (mn[1], mx[1], mn[2], mx[2]), (mn[3], mx[3], mn[4], mx[4])
    points = curves.f64["Perfect Points"]
    c_pp = (2.0 / 3.0) * float(points[pp_box[0]]) - 150.0
    ext_frontiers = (bundle, (timed.timeline_key, payload))

    def extract_at(thresh: float, ext_dual: tuple[np.ndarray, np.ndarray] | None = None) -> tuple:
        d_pair = ext_dual if ext_dual is not None else (dual.init_values, dual.init_prices)
        return extract_fg(ext_frontiers, inputs.ftff_shortlist, notes, (*cmfm_box, *ftff_box), d_pair, (thresh, c_pp))

    cached_zero: tuple | None = None
    if len(elig) == 0:
        cached_zero = extract_at(0.0)
        if cached_zero[0].shape[0] == 0:
            return ExactFgSolve(all_fg, empty_out)
    if len(elig) < limit:
        _seed_fg_eligible(inputs, selection, evaluators, eff_tables, fg_state, limit, neighbors=dual.signed.neighbors)
        if len(elig) < limit and cached_zero is None:
            cached_zero = extract_at(0.0)
            if cached_zero[0].shape[0] == 0:
                return ExactFgSolve(all_fg, _pack_outside_fg(elig, base_eff, limit))

    fg_dual = dual
    if cached_zero is not None:
        filtered = _filter_fg_dual(dual, cached_zero[2], cached_zero[3])
        if filtered is None:
            return ExactFgSolve(all_fg, _pack_outside_fg(elig, base_eff, limit))
        fg_dual = filtered
        mn, mx = fg_dual.min_s.tolist(), fg_dual.max_s.tolist()
        pp_box = (mn[0], mx[0])
        c_pp = (2.0 / 3.0) * float(points[pp_box[0]]) - 150.0

    (cost_e, cost_f, w_ov_m_ff, w_ov_m_ft), base_pincer = _init_pincer_dual(fg_dual, points, pp_box)
    base_lams, base_mus, base_ve, base_vf = base_pincer

    def eval_fg_fresh(genomes: np.ndarray, max_phi: float) -> float:
        keep_idx, keep_ek = _fresh_eff_with_keys(genomes, gear_rank, mini_sig, scored_eff)
        if not keep_idx:
            return 0.0
        old_tk = tk_box[0]
        floor_i = int(old_tk + 0.5) if len(elig) >= limit else 0
        _score_and_record_fg(genomes[keep_idx], evaluators, eff_tables, fg_state, floor_i, limit, keep_ek, inputs)
        new_tk = tk_box[0]
        return max(0.0, (new_tk - old_tk) / max_phi) if new_tk > old_tk and max_phi > 0.0 else 0.0

    large_pool = _pool_cardinality(inputs.slot_count) > min(_PROBE_CHUNK, stream_chunk)
    seed_ref = 0.0
    if len(elig) < limit and large_pool:
        base1 = float(selection.scores[0]) if selection.scores.shape[0] > 0 else 0.0
        seed_ref = _fg_dual_ceiling(cached_zero[0], cached_zero[2], cached_zero[3], base_lams, base_ve, curves) if cached_zero is not None else base1
        seed_ref = seed_ref if seed_ref > 0.0 else base1
        if cached_zero is not None:
            _pincer_dual_seed(
                seed_ref, cached_zero,
                lambda surf, bx, th: pincer_scan(
                    tl_ctx, surf, (base_lams, base_mus, base_ve, base_vf, cost_e, cost_f), bx,
                    (th, c_pp, margin, mn[3], mn[4], w_ov_m_ff, w_ov_m_ft, False, False, 4, False),
                ),
                fg_dual, points, pp_box, base_lams,
                (
                    lambda arr: _score_and_record_fg(arr, evaluators, eff_tables, fg_state, 0, limit),
                    lambda: _seed_fg_eligible(inputs, selection, evaluators, eff_tables, fg_state, limit, neighbors=dual.signed.neighbors),
                    lambda: len(elig), limit,
                ),
            )

    slabs = (
        [tk_box[0]] if (len(elig) >= limit or not large_pool)
        else ([seed_ref * f for f in (0.92, 0.80, 0.65, 0.45, 0.20) if seed_ref > 0.0] + [0.0])
    )
    for slab_t in slabs:
        if len(elig) >= limit and tk_box[0] >= slab_t and slab_t > 0.0 and len(slabs) > 1:
            break
        eff_tk = lambda st=slab_t: max(st, tk_box[0])
        t_start = eff_tk()
        ext_pair = (np.ascontiguousarray(base_ve[:, GEM_BUDGET], dtype=np.float64), base_lams)
        sh_e0, sh_g0, u_mm0, fg_cmfm = cached_zero if (t_start == 0.0 and cached_zero is not None) else extract_at(t_start, ext_pair)
        if sh_e0.shape[0] > 0:
            reg_dual, reg_pincer, reg_pp = fg_dual, base_pincer, pp_box
            reg_costs = (cost_e, cost_f, w_ov_m_ff, w_ov_m_ft)
            if cached_zero is None:
                filtered = _filter_fg_dual(fg_dual, u_mm0, fg_cmfm)
                if filtered is None:
                    continue
                if filtered is not fg_dual:
                    reg_dual = filtered
                    reg_pp = (int(reg_dual.min_s[0]), int(reg_dual.max_s[0]))
                    reg_costs, reg_pincer = _init_pincer_dual(reg_dual, points, reg_pp)
            run_pincer = lambda surf, d4, bx, fl, db, _tk=eff_tk, _c=reg_costs: pincer_scan(
                tl_ctx, surf, (*d4, _c[0], _c[1]), bx, (_tk(), db[0], margin, db[1], db[2], _c[2], _c[3], *fl),
            )
            _solve_fg_region((sh_e0, sh_g0, u_mm0, fg_cmfm), reg_dual, reg_pincer, curves, reg_pp, (run_pincer, eff_tk, eval_fg_fresh), stream_chunk, 0)
        if len(elig) >= limit and tk_box[0] >= slab_t:
            break

    return ExactFgSolve(all_fg, _pack_outside_fg(elig, base_eff, limit), max(0, int(tk_box[0] + 0.5)))
