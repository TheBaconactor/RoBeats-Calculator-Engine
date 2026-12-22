"""Base and FG subgradient cuts."""

from __future__ import annotations

import numpy as np

from gear_optimizer.core.jit_setup import bounded_threads, jit, prange
from gear_optimizer.gamedata import StatCurves

from .exact_bnb import _MAX_VERTICES, _MIN_CUT_GAIN
from .exact_dual import (
    _SUBGRAD_STEPS,
    _cell_relief,
    _eval_10p_caps_batch,
    _optimize_10p_at,
    winner_ids,
)
from .lagrangian_dual import optimize_prices


@jit(parallel=True)
def _base_batch(space, points, pp_box, targets, starts):
    values = np.empty(len(targets), dtype=np.float64)
    prices = np.empty_like(starts)
    for i in prange(len(targets)):
        values[i], prices[i] = optimize_prices(space, points, pp_box, targets[i], starts[i], _SUBGRAD_STEPS)
    return values, prices


@jit(parallel=True)
def _pincer_batch(space, points, pp_box, max_pre_pp, keys, starts):
    n = len(keys)
    lams, mus = np.empty_like(starts), np.empty_like(starts)
    wins = np.empty((n, 9), dtype=np.int64)
    posts = np.zeros((n, 5), dtype=np.float64)
    pres = np.zeros((n, 5), dtype=np.float64)
    for i in prange(n):
        ft, ff, cm, fm, pft, pff, ke, kf = keys[i]
        posts[i, 1], posts[i, 2], posts[i, 3], posts[i, 4] = cm, fm, ft, ff
        pres[i, 3], pres[i, 4] = pft, pff
        lams[i], mus[i], wins[i] = _optimize_10p_at(space, points, pp_box, max_pre_pp, posts[i], pres[i], (ke, kf), starts[i])
    return lams, mus, wins


def pincer_keys(u_mm, scan_res, active):
    _, post, pre, caps = scan_res
    bu, cm, fm = post[active].T
    return np.column_stack((u_mm[bu, 0], u_mm[bu, 2], cm, fm, pre[active], caps[active])).astype(np.int64, copy=False)


def pincer_proposals(space, points, pp_box, max_pre_pp, keys, starts):
    with bounded_threads(min(8, len(keys))):
        return _pincer_batch(space, points, pp_box, max_pre_pp, keys, starts)


def active_cuts(slacks, start=0):
    diag = np.diag(slacks)
    act = start + np.flatnonzero(diag[start:] > -1.0e17)
    return act[np.argsort(-diag[act])]


def _add_base_cuts(
    space: tuple, curves: StatCurves, pp_box: tuple[int, int], cells: tuple,
    dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    scan_res: tuple[np.ndarray, np.ndarray], cut_cells: set[tuple[int, int, int]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    values, prices, relief = dual
    budget = min(6, _MAX_VERTICES - len(values))
    if budget <= 0:
        return values, prices, relief, 0
    v_sl, v_wpt = scan_res
    ft, ff = cells
    candidates: dict[tuple[int, int, int], int] = {}
    for m in active_cuts(v_sl).tolist():
        cell = tuple(v_wpt[m].tolist())
        if cell not in cut_cells:
            candidates.setdefault(cell, m)
    if not candidates:
        return values, prices, relief, 0
    cand_items = list(candidates.items())
    points = curves.f64["Perfect Points"]
    kept_values: list[np.ndarray] = []
    kept_prices: list[np.ndarray] = []
    kept_reliefs: list[np.ndarray] = []
    added = 0
    pos = 0
    while added < budget and pos < len(cand_items):
        wave = cand_items[pos : pos + (budget - added)]
        pos += len(wave)
        bu, cm, fm = np.asarray([ck for ck, _m in wave]).T
        targets = np.column_stack((np.zeros(len(bu)), cm, fm, ft[bu], ff[bu]))
        starts = prices[[m for _ck, m in wave]]
        with bounded_threads(min(6, len(bu))):
            new_values, new_prices = _base_batch(space, points, pp_box, targets, starts)
        reliefs = _cell_relief(ft, ff, new_prices)
        cuts = []
        for i, (ck, m) in enumerate(wave):
            cut_cells.add(ck)
            u, bcm, bfm = ck
            old_b = values[m] + relief[u, m] - prices[m, 1] * bcm - prices[m, 2] * bfm
            new_b = new_values[i] + reliefs[u, i] - new_prices[i, 1] * bcm - new_prices[i, 2] * bfm
            if new_b < old_b - _MIN_CUT_GAIN:
                cuts.append(i)
        if cuts:
            kept_values.append(new_values[cuts])
            kept_prices.append(new_prices[cuts])
            kept_reliefs.append(reliefs[:, cuts])
            added += len(cuts)
    if not added:
        return values, prices, relief, 0
    return (
        np.concatenate((values, *kept_values)),
        np.vstack((prices, *kept_prices)),
        np.hstack((relief, *kept_reliefs)),
        added,
    )


def _add_pincer_cuts(
    space: tuple, orig_ids: np.ndarray, curves: StatCurves, pp_box: tuple[int, int],
    u_mm: np.ndarray, pincer_dual: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    scan_res: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray], cut_cfg: tuple[int, int, set],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[tuple[int, ...]], int]:
    """Optimize up to `max_cuts` signed 10-price `(lam, mu)` cuts under exact `(ke, kf)` caps; also return primal winners."""
    lams, mus, v_elem, v_free = pincer_dual
    max_cuts, max_pre_pp, cut_keys = cut_cfg
    budget = min(max_cuts, _MAX_VERTICES - len(lams))
    if budget <= 0:
        return lams, mus, v_elem, v_free, [], 0
    active = active_cuts(scan_res[0])
    candidates: dict[tuple[int, ...], int] = {}
    for key, m in zip(pincer_keys(u_mm, scan_res, active).tolist(), active, strict=True):
        if tuple(key) not in cut_keys:
            candidates.setdefault(tuple(key), m)
    if not candidates:
        return lams, mus, v_elem, v_free, [], 0
    cand_items = list(candidates.items())
    points = curves.f64["Perfect Points"]
    kept_l: list[np.ndarray] = []
    kept_m: list[np.ndarray] = []
    kept_ve: list[np.ndarray] = []
    kept_vf: list[np.ndarray] = []
    kept_wins: list[np.ndarray] = []
    added = 0
    pos = 0
    while added < budget and pos < len(cand_items):
        wave = cand_items[pos : pos + (budget - added)]
        pos += len(wave)
        keys = np.asarray([ck for ck, _m in wave])
        starts = lams[[m for _ck, m in wave]]
        nl, nm, wins = pincer_proposals(space, points, pp_box, max_pre_pp, keys, starts)
        n_ve, n_vf = _eval_10p_caps_batch(space, points, pp_box, max_pre_pp, nl, nm)
        kept_wins.append(wins)
        cuts = []
        for i, (ck, m) in enumerate(wave):
            cut_keys.add(ck)
            ft, ff, bcm, bfm, pft, pff, ke, kf = ck

            def bound(lam, mu, elem, free, j):
                return (min(elem[j, ke], free[j, kf])
                        - lam[j, 1] * bcm - lam[j, 2] * bfm - lam[j, 3] * ft - lam[j, 4] * ff
                        - mu[j, 3] * pft - mu[j, 4] * pff)

            if bound(nl, nm, n_ve, n_vf, i) < bound(*pincer_dual, m) - _MIN_CUT_GAIN:
                cuts.append(i)
        if cuts:
            kept_l.append(nl[cuts])
            kept_m.append(nm[cuts])
            kept_ve.append(n_ve[cuts])
            kept_vf.append(n_vf[cuts])
            added += len(cuts)
    winners = winner_ids(orig_ids, np.vstack(kept_wins)) if kept_wins else []
    if not added:
        return lams, mus, v_elem, v_free, winners, 0
    return (
        np.vstack((lams, *kept_l)), np.vstack((mus, *kept_m)),
        np.vstack((v_elem, *kept_ve)), np.vstack((v_free, *kept_vf)),
        winners, added,
    )
