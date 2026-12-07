"""Test-only CPU reference callbacks for GPU-free brute-force soundness tests and GPU-vs-CPU Voronoi parity checks.

Production solves always supply GPU callbacks from `gear_optimizer.pipeline.solve`.
"""

from __future__ import annotations

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import MAX_STAT
from gear_optimizer.solver.exact_bnb import BatchEvaluator, SeedPolishEvaluator, VoronoiScanner, _SUB_BINS, _SUB_SIDE
from gear_optimizer.solver.ga_selection import select_top_effective
from gear_optimizer.solver.genetic_pipeline import GaInputs, one_swap_neighborhood


@jit(nopython=True, cache=True)
def _cpu_voronoi_ref(eff_arr, great_arr, mm_arr, relief, dual_vp, multipliers, box, scan_cfg):
    values, prices = dual_vp
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm = box
    threshold, c_pp, has_g, do_sub = scan_cfg
    n_u, n_j = eff_arr.shape[0], values.shape[0]
    cm_step = max(1, (max_cm - min_cm + _SUB_SIDE) // _SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + _SUB_SIDE) // _SUB_SIDE)

    v_sl = np.full((n_j, n_j), -1.0e18, dtype=np.float64)
    v_wpt = np.zeros((n_j, 3), dtype=np.int32)
    v_cp = np.zeros((n_j, 5), dtype=np.int32)
    v_cp[:, 0] = MAX_STAT
    bx = np.array([MAX_STAT, 0, MAX_STAT, 0], dtype=np.int32)

    tot_b = n_j * _SUB_BINS if do_sub else 1
    b_sl = np.full((tot_b, n_j), -1.0e18, dtype=np.float64)
    b_cp = np.zeros((tot_b, 5), dtype=np.int32)
    b_cp[:, 0] = MAX_STAT
    b_mn = np.full((tot_b, 4), MAX_STAT, dtype=np.int32)
    b_buf = np.empty(n_j, dtype=np.float64)
    v_plus_r = np.empty(n_j, dtype=np.float64)

    for u in range(n_u):
        ae, ee, fe, ge = eff_arr[u, 0], eff_arr[u, 1], eff_arr[u, 2], eff_arr[u, 3]
        ag, eg, fg, gg = (great_arr[u, 0], great_arr[u, 1], great_arr[u, 2], great_arr[u, 3]) if has_g else (0.0, 0.0, 0.0, 0.0)
        for j in range(n_j):
            v_plus_r[j] = values[j] + relief[u, j]
        m0, m1, m2, m3 = mm_arr[u, 0], mm_arr[u, 1], mm_arr[u, 2], mm_arr[u, 3]
        for cm in range(min_cm, max_cm + 1):
            cv = combo[cm]
            al, be = ae * cv + fe, ee * cv + ge
            ga, gb = (ag * cv + fg, eg * cv + gg) if has_g else (0.0, 0.0)
            for fm in range(min_fm, max_fm + 1):
                fv = fever[fm]
                req = (threshold + (c_pp * (ga * fv + gb) if has_g else 0.0)) / (al * fv + be)
                m_star, b_min, ok = 0, 1.0e18, True
                for jj in range(n_j - 1, -1, -1):
                    bv = v_plus_r[jj] - prices[jj, 1] * cm - prices[jj, 2] * fm
                    if bv < req:
                        ok = False
                        break
                    b_buf[jj] = bv
                    if bv < b_min:
                        b_min, m_star = bv, jj
                if not ok:
                    continue
                bx[0], bx[1] = min(bx[0], cm), max(bx[1], cm)
                bx[2], bx[3] = min(bx[2], fm), max(bx[3], fm)
                if b_min - req > v_sl[m_star, m_star]:
                    v_wpt[m_star, 0], v_wpt[m_star, 1], v_wpt[m_star, 2] = u, cm, fm
                v_cp[m_star, 1], v_cp[m_star, 2] = max(v_cp[m_star, 1], cm), max(v_cp[m_star, 2], fm)
                v_cp[m_star, 3], v_cp[m_star, 4] = max(v_cp[m_star, 3], m1), max(v_cp[m_star, 4], m3)
                bid = 0
                if do_sub:
                    cb = min(_SUB_SIDE - 1, (cm - min_cm) // cm_step)
                    fb = min(_SUB_SIDE - 1, (fm - min_fm) // fm_step)
                    bid = m_star * _SUB_BINS + cb * _SUB_SIDE + fb
                    b_cp[bid, 1], b_cp[bid, 2] = max(b_cp[bid, 1], cm), max(b_cp[bid, 2], fm)
                    b_cp[bid, 3], b_cp[bid, 4] = max(b_cp[bid, 3], m1), max(b_cp[bid, 4], m3)
                    b_mn[bid, 0], b_mn[bid, 1] = min(b_mn[bid, 0], cm), min(b_mn[bid, 1], fm)
                    b_mn[bid, 2], b_mn[bid, 3] = min(b_mn[bid, 2], m0), min(b_mn[bid, 3], m2)
                for j in range(n_j):
                    sl = b_buf[j] - req
                    if sl > v_sl[m_star, j]:
                        v_sl[m_star, j] = sl
                    if do_sub and sl > b_sl[bid, j]:
                        b_sl[bid, j] = sl
    return v_sl, v_wpt, v_cp, bx, b_sl, b_cp, b_mn


def cpu_voronoi_scanner(curves: StatCurves) -> VoronoiScanner:
    """Reference CPU Voronoi scanner for unit tests and GPU-vs-CPU parity verification."""
    multipliers = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])
    dummy_g = np.zeros((1, 4), dtype=np.float64)

    def scan(surfaces, relief, vertices, box, params):
        eff, grt, mm = surfaces
        threshold, c_pp, do_sub = params
        v_sl, v_wpt, v_cp, bx, b_sl, b_cp, b_mn = _cpu_voronoi_ref(
            eff, dummy_g if grt is None else grt, mm, relief, vertices, multipliers, box,
            (float(threshold), float(c_pp), grt is not None, bool(do_sub)),
        )
        return v_sl, v_wpt, v_cp, tuple(bx.tolist()), ((b_sl, b_cp, b_mn) if do_sub else None)

    return scan


def cpu_seed_and_polish(
    inputs: GaInputs, evaluate: BatchEvaluator, gear_rank: np.ndarray, mini_sig: np.ndarray, limit: int
) -> SeedPolishEvaluator:
    """Reference CPU 2-wave 1-swap seeder matching GPU `eval_seed_and_polish` for GPU-free unit tests."""

    def expand(centers, seen):
        fresh = []
        for center in centers:
            for row in one_swap_neighborhood(np.asarray(center, dtype=np.int32), inputs.slot_start, inputs.slot_count, 9).tolist():
                key = (*row[:6], *sorted(row[6:9]))
                if key not in seen:
                    seen.add(key)
                    fresh.append(key)
        return fresh

    def run(centers: np.ndarray, on_submitted):
        c_list = [tuple(row) for row in centers.tolist()]
        seen = set(c_list)
        g1 = np.asarray(sorted(c_list + expand(c_list[-3:], seen)), dtype=np.int32)
        r1, s1 = evaluate(g1, 0, on_submitted)
        sel1 = select_top_effective(g1, r1, s1, gear_rank, mini_sig, limit)
        p_rows = expand(sel1.genomes[:5], seen)
        if not p_rows:
            return g1, r1, s1
        g2 = np.asarray(sorted(p_rows), dtype=np.int32)
        r2, s2 = evaluate(g2, 0, None)
        return np.vstack([g1, g2]), np.vstack([r1, r2]), np.vstack([s1, s2])

    return run
