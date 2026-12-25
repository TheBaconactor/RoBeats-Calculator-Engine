"""Base and FG subgradient cuts."""

from __future__ import annotations

import numpy as np

from gear_optimizer.core.jit_setup import bounded_threads, jit, prange

from .search_contracts import INACTIVE_SLACK, MAX_VORONOI_VERTICES, SLACK_UNIT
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


def _active_cuts(slacks):
    diag = np.diag(slacks)
    act = np.flatnonzero(diag > INACTIVE_SLACK)
    return act[np.argsort(-diag[act])]


def _extend(dual, active, keys, seen, budget, propose):
    """Try each unseen target from its largest slack, refilling the budget after rejected cuts."""
    candidates = {}
    for key, m in zip(map(tuple, keys.tolist()), active, strict=True):
        if key not in seen:
            candidates.setdefault(key, m)
    keys = list(candidates)
    added = 0
    kept = []
    while keys and added < budget:
        wave, keys = keys[:budget - added], keys[budget - added:]
        parents = [candidates[key] for key in wave]
        seen.update(wave)
        with bounded_threads(len(wave)):
            cuts, take = propose(wave, parents)
        if take:
            kept.append(tuple(column[take] for column in cuts))
            added += len(take)
    if kept:
        dual = tuple(np.concatenate(columns) for columns in zip(dual, *kept, strict=True))
    return dual, added


def _add_base_cuts(space, curves, pp_box, cells, dual, scan_res, cut_cells):
    values, prices, relief = dual
    ft, ff = cells
    slacks, post = scan_res
    active = _active_cuts(slacks)

    def propose(wave, parents):
        u, cm, fm = np.asarray(wave).T
        targets = np.column_stack((np.zeros(len(u)), cm, fm, ft[u], ff[u]))
        v, p = _base_batch(space, curves.f64["Perfect Points"], pp_box, targets, prices[parents])
        r = _cell_relief(ft, ff, p)
        take = []
        for i, (cell, x, y) in enumerate(wave):
            m = parents[i]
            before = values[m] + relief[cell, m] - prices[m, 1] * x - prices[m, 2] * y
            after = v[i] + r[cell, i] - p[i, 1] * x - p[i, 2] * y
            if after < before - SLACK_UNIT:
                take.append(i)
        return (v, p, r.T), take

    budget = MAX_VORONOI_VERTICES - len(prices)
    (values, prices, rows), added = _extend((values, prices, relief.T), active, post[active], cut_cells, budget, propose)
    return values, prices, rows.T, added


def _pincer_bound(dual, j, target):
    lam, mu, elem, free = dual
    ft, ff, cm, fm, pft, pff, ke, kf = target
    return (min(elem[j, ke], free[j, kf])
            - lam[j, 1] * cm - lam[j, 2] * fm - lam[j, 3] * ft - lam[j, 4] * ff
            - mu[j, 3] * pft - mu[j, 4] * pff)


def _add_pincer_cuts(pool, curves, pp_box, mm, dual, scan, seen):
    """Keep primal witnesses even when their corresponding cut is rejected."""
    space, ids = pool.signed
    points = curves.f64["Perfect Points"]
    active = _active_cuts(scan.slacks)
    u, cm, fm = scan.witnesses[active].T
    keys = np.column_stack((mm[u, 0], mm[u, 2], cm, fm, scan.pre[active], scan.caps[active]))
    wins = []

    def propose(wave, parents):
        lam, mu, rows = _pincer_batch(space, points, pp_box, pool.max_pre_pp, np.asarray(wave), dual[0][parents])
        wins.append(rows)
        cuts = lam, mu, *_eval_10p_caps_batch(space, points, pp_box, pool.max_pre_pp, lam, mu)
        take = [i for i, key in enumerate(wave)
                if _pincer_bound(cuts, i, key) < _pincer_bound(dual, parents[i], key) - SLACK_UNIT]
        return cuts, take

    updated, added = _extend(dual, active, keys, seen, MAX_VORONOI_VERTICES - len(dual[0]), propose)
    return *updated, winner_ids(ids, np.vstack(wins)) if wins else [], added
