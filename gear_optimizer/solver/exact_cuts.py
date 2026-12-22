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
    lams, mus = np.empty_like(starts), np.empty_like(starts)
    wins = np.empty((len(keys), 9), dtype=np.int64)
    for i in prange(len(keys)):
        ft, ff, cm, fm, pft, pff, ke, kf = keys[i]
        post = np.array([0.0, cm, fm, ft, ff])
        pre = np.array([0.0, 0.0, 0.0, pft, pff])
        lams[i], mus[i], wins[i] = _optimize_10p_at(space, points, pp_box, max_pre_pp, post, pre, (ke, kf), starts[i])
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
    v_sl, v_wpt = scan_res
    ft, ff = cells
    cuts = []
    candidates = {}
    for m in active_cuts(v_sl).tolist():
        cell = tuple(v_wpt[m].tolist())
        if cell not in cut_cells:
            candidates.setdefault(cell, m)

    if not candidates:
        return values, prices, relief, 0
    bu, cm, fm = np.asarray(list(candidates)).T
    targets = np.column_stack((np.zeros(len(bu)), cm, fm, ft[bu], ff[bu]))
    with bounded_threads(min(6, len(bu))):
        new_values, new_prices = _base_batch(space, curves.f64["Perfect Points"], pp_box, targets, prices[list(candidates.values())])
    reliefs = _cell_relief(ft, ff, new_prices)
    for i, (ck, m) in enumerate(candidates.items()):
        if len(cuts) >= 6 or len(values) + len(cuts) >= _MAX_VERTICES:
            break
        cut_cells.add(ck)
        u, bcm, bfm = ck
        old_b = values[m] + relief[u, m] - prices[m, 1] * bcm - prices[m, 2] * bfm
        new_b = new_values[i] + reliefs[u, i] - new_prices[i, 1] * bcm - new_prices[i, 2] * bfm
        if new_b < old_b - _MIN_CUT_GAIN:
            cuts.append(i)
    if not cuts:
        return values, prices, relief, 0
    return (
        np.concatenate((values, new_values[cuts])),
        np.vstack((prices, new_prices[cuts])),
        np.hstack((relief, reliefs[:, cuts])),
        len(cuts),
    )


def _add_pincer_cuts(
    space: tuple, orig_ids: np.ndarray, curves: StatCurves, pp_box: tuple[int, int],
    u_mm: np.ndarray, pincer_dual: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    scan_res: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray], cut_cfg: tuple[int, int, set],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[tuple[int, ...]], int]:
    """Optimize up to `max_cuts` signed 10-price `(lam, mu)` cuts under exact `(ke, kf)` caps; also return primal winners."""
    lams, mus, v_elem, v_free = pincer_dual
    max_cuts, max_pre_pp, cut_keys = cut_cfg
    active = active_cuts(scan_res[0])
    candidates = {}
    for key, m in zip(pincer_keys(u_mm, scan_res, active).tolist(), active, strict=True):
        if tuple(key) not in cut_keys:
            candidates.setdefault(tuple(key), m)
    if not candidates:
        return lams, mus, v_elem, v_free, [], 0
    keys = np.asarray(list(candidates))
    points = curves.f64["Perfect Points"]
    nl, nm, wins = pincer_proposals(space, points, pp_box, max_pre_pp, keys, lams[list(candidates.values())])
    n_ve, n_vf = _eval_10p_caps_batch(space, points, pp_box, max_pre_pp, nl, nm)
    cuts = []
    considered = 0
    for i, (ck, m) in enumerate(candidates.items()):
        if len(cuts) >= max_cuts or len(lams) + len(cuts) >= _MAX_VERTICES:
            break
        cut_keys.add(ck)
        considered += 1
        ft, ff, bcm, bfm, pft, pff, ke, kf = ck

        def bound(lam, mu, elem, free, j):
            return (min(elem[j, ke], free[j, kf])
                    - lam[j, 1] * bcm - lam[j, 2] * bfm - lam[j, 3] * ft - lam[j, 4] * ff
                    - mu[j, 3] * pft - mu[j, 4] * pff)

        if bound(nl, nm, n_ve, n_vf, i) < bound(*pincer_dual, m) - _MIN_CUT_GAIN:
            cuts.append(i)
    winners = winner_ids(orig_ids, wins[:considered])
    if not cuts:
        return lams, mus, v_elem, v_free, winners, 0
    return (
        np.vstack((lams, nl[cuts])), np.vstack((mus, nm[cuts])),
        np.vstack((v_elem, n_ve[cuts])), np.vstack((v_free, n_vf[cuts])),
        winners, len(cuts),
    )
