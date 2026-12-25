"""Small exhaustive oracles for inverse eligibility and joint suffix bounds."""

from itertools import product
from types import SimpleNamespace

import numpy as np
import pytest

from gear_optimizer.gamedata import stat_curves
from gear_optimizer.solver.projection import build, propagate, possible


@pytest.mark.parametrize("capped", [False, True])
def test_suffix_limits_match_every_gear_completion(capped):
    rng = np.random.default_rng(397)
    items = rng.integers(0, 13, (12, 6))
    items[1, 1:5] = items[0, 1:5]
    items[6, 1:5] = items[7, 1:5]
    starts = np.arange(0, 13, 2)
    w = rng.random(12) * 10
    w[6] = w[7]
    pairs = ((1, 2), (1, 3), (1, 4), (3, 4))
    targets = rng.uniform(100, 280, (len(pairs), 161, 161))
    tables = propagate(targets, items, starts, w, 240.0, capped)
    for axes, need, limits in zip(pairs, targets, tables, strict=True):
        for s in range(6):
            ids = np.array(list(product(*np.arange(2 * s, 12).reshape(-1, 2))))
            totals = items[ids].sum(axis=1)
            loss = w[2 * s :].reshape(-1, 2).max(axis=1).sum() - w[ids].sum(axis=1)
            for c, f in [(0, 0), (55, 71), (134, 122), (159, 159)]:
                x, y = c + totals[:, axes[0]], f + totals[:, axes[1]]
                if capped and axes[1] == 2:
                    y = np.minimum(y, 160)
                valid = (x <= 160) & (y <= 160)
                expected = (240.0 - need[x[valid], y[valid]] - loss[valid]).max(initial=-1e18)
                np.testing.assert_allclose(limits[s, c, f], expected)

    # An unreachable pair must not suppress any other pair or inherit its entries.
    targets[1] = 1e18
    sparse = propagate(targets, items, starts, w, 240.0, capped)
    assert np.all(sparse[1, :6] == -1e18)
    np.testing.assert_array_equal(sparse[[0, 2, 3]], tables[[0, 2, 3]])


def test_projected_walk_keeps_every_eligible_tie_and_distinct_gear():
    from gear_optimizer.solver.exact_dfs import _walk_pieces
    from gear_optimizer.solver.exact_bnb import _SUB_BINS

    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    # Four gear slots with independently chosen CM, FM, FT and FF, plus two
    # distinct but stat-identical items. All counters are pre-gem totals.
    choices = [
        [[0, c, 0, 0, 0, 600 - 2 * c] for c in range(0, 91, 6)],
        [[0, 0, y, 0, 0, 0] for y in range(0, 76, 15)],
        [[0, 0, 0, t, 0, 0] for t in (0, 30, 60)],
        [[0, 0, 0, 0, f, 0] for f in (0, 36, 69)],
        [[0] * 6] * 2,
        [[0] * 6],
        [[0] * 6] * 3,
    ]
    items = np.array(sum(choices, []), dtype=np.int64)
    starts = np.cumsum([0] + list(map(len, choices)))
    fixed = np.array([85, 0, 0, 0, 0, 420])
    gems = np.diag([2, 2, 3, 3, 3, 0])
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    price = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]])
    space = items, starts, gems, fixed
    dual = SimpleNamespace(space=space, init_prices=price, min_s=fixed[:5])
    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 60, 69] = 1
    p = SimpleNamespace(
        grid_frontier_offset=np.zeros_like(counts),
        grid_frontier_count=counts,
        grid_frontier_head_coeffs_pool=np.zeros((1, 1, 4), np.int32),
        grid_frontier_body_fever_pool=np.array([[40]]),
        grid_frontier_body_normal_pool=np.array([[60]]),
        grid_head_len=np.array([0]),
        grid_count_body_fever=np.array([40]),
        grid_count_body_normal=np.array([60]),
    )
    # One support cell and a known FG destination. Every Base CM/FM
    # allocation is scored by independent per-note flooring below.
    cells = np.array([[60, 69, 0, 0, 72, 69, 72, 69]], np.int32)
    eff = np.array([[41.0, 59.0, 0.0, 0.0]])
    region = eff, np.zeros_like(eff), np.array([[60, 60, 69, 69]]), cells
    ids = np.arange(len(items), dtype=np.int32)
    slacks = np.full((_SUB_BINS, 1), -1e18)
    slacks[0, 0] = 1e6
    caps = np.full((_SUB_BINS, 5), 160, np.int32)
    pre = np.zeros((_SUB_BINS, 2), np.int32)
    pieces = (
        slacks[:1],
        caps[:1],
        pre[:1],
        slacks,
        caps,
        np.zeros((_SUB_BINS, 4), np.int32),
        pre,
        np.empty((0, 0, 5), np.int16),
    )
    eligible = {}
    for picks in product(*(range(a, b) for a, b in zip(starts[:6], starts[1:7]))):
        row = picks + tuple(range(starts[6], starts[7]))
        a, c, y, t, f, e = items[list(row)].sum(axis=0) + fixed
        if c > 72 or y > 69:
            continue
        nt, nf = (60 - t) // 3, (69 - f) // 3
        rem = 90 - nt - nf
        power = e + pp[a] + 3 * nt + 6 * nf
        xg, yg = np.ogrid[: rem + 1, : rem + 1]
        unit = (power + 12 * (rem - xg - yg)) * cm[np.minimum(160, c + 2 * xg)]
        base = 60 * np.floor(unit) + 40 * np.floor(unit * fm[np.minimum(160, y + 3 * yg)])
        spare = rem - (72 - c) // 2 - (69 - y) // 3
        fg_unit = (power + 12 * spare) * cm[72]
        fg = 59 * np.floor(fg_unit) + 41 * np.floor(fg_unit * fm[69])
        if spare >= 0 and fg > base[xg + yg <= rem].max():
            eligible[row] = fg
    assert len(eligible) > 51
    cutoff = sorted(eligible.values(), reverse=True)[50]
    gate = build(region, dual, p, curves, cutoff)
    assert gate[0].size
    rows, done = _walk_pieces((space, (ids, ids), price, pieces, True), 10000, gate=gate)
    assert done
    kept = set(map(tuple, rows.tolist()))
    winners = {row for row, score in eligible.items() if score >= cutoff}
    assert len(winners) > 51 and winners <= kept
    assert len(kept) < len(choices[0]) * len(choices[1]) * 3 * 3 * 2
    assert not possible(gate, 6, np.array([85, 73, 0, 0, 0]), 0.0, 0.8)


def _timing_problem():
    items = np.zeros((11, 6), dtype=np.int64)
    items[1, 3], items[3, 4] = 60, 69
    starts = np.array([0, 2, 4, 5, 6, 7, 8, 11])
    fixed = np.array([85, 72, 84, 0, 0, 1000])
    gems = np.diag([2, 2, 3, 3, 3, 0])
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    prices = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]])
    dual = SimpleNamespace(space=(items, starts, gems, fixed), init_prices=prices, min_s=fixed[:5])
    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 60, 69] = counts[0, 45, 54] = 1
    p = SimpleNamespace(
        grid_frontier_offset=np.zeros_like(counts),
        grid_frontier_count=counts,
        grid_frontier_head_coeffs_pool=np.zeros((1, 1, 4), np.int32),
        grid_frontier_body_fever_pool=np.array([[40]]),
        grid_frontier_body_normal_pool=np.array([[60]]),
        grid_head_len=np.array([0]),
        grid_count_body_fever=np.array([40]),
        grid_count_body_normal=np.array([60]),
    )
    cells = np.array([[60, 69, 0, 0, 72, 84, 72, 84]], np.int32)
    eff = np.array([[41.0, 59.0, 0.0, 0.0]])
    region = eff, np.zeros_like(eff), np.array([[60, 60, 69, 69]]), cells
    return dual, p, region


def test_fever_above_both_witnesses_keeps_the_cheaper_timing_comparison():
    # All six gear pieces are fixed except for timing. At 84 FM neither
    # unconstrained optimum is reachable. The same 84 FM at (45, 54) beats FG.
    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    dual, p, region = _timing_problem()
    gate = build(region, dual, p, curves, 1.0)
    assert gate[0].size
    for t, f in product((0, 60), (0, 69)):
        loss = 3 * (60 - t) + 2 * (69 - f)
        power = pp[85] + 1000 + 90 * 12 - loss
        unit = cm[72] * power
        fg = 59 * np.floor(unit) + 41 * np.floor(unit * fm[84])
        # Five fewer FT gems and five fewer FF gems save 75 power.
        cheap = cm[72] * (power + 75)
        base = 60 * np.floor(cheap) + 40 * np.floor(cheap * fm[84])
        assert base > fg
        stats = np.array([85, 72, 84, t, f])
        assert possible(gate, 6, stats, loss, 0.8) == (t > 45 or f > 54)


def test_prefix_with_lower_fever_can_use_its_own_base_allocation():
    dual, p, region = _timing_problem()
    items, _, _, fixed = dual.space
    p.grid_frontier_count[0, 45, 54] = 0
    fixed[2:] = [0, 60, 69, 400]
    items[:] = 0
    items[1, 2] = 84
    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    power = pp[85] + 400 + 90 * 12 - 28 * 12
    fg = 59 * np.floor(power * cm[72]) + 41 * np.floor(power * cm[72] * fm[84])
    unit = (power + 6 * 12) * cm[72]
    assert 60 * np.floor(unit) + 40 * np.floor(unit * fm[66]) > fg
    gate = build(region, dual, p, curves, 1.0)
    # The lower FM prefix can spend six fewer gems. The other prefix already
    # has 84 FM and cannot reach 66. The five remaining slots add no stats.
    assert not possible(gate, 1, fixed[:5], 84 * 4, 0.8)
    assert possible(gate, 1, fixed[:5] + items[1, :5], 0.0, 0.8)


def test_joint_timing_requires_one_completion_for_both_coordinates():
    dual, p, region = _timing_problem()
    items, starts, _, fixed = dual.space
    # Only the last slot remains. Either choice can hit one residue, neither can hit both.
    starts[6:] += 1
    items = np.insert(items, 8, 0, axis=0)
    dual.space = items, starts, dual.space[2], fixed
    items[7, 3], items[8, 4] = 1, 1
    gate = build(region, dual, p, stat_curves(), 1.0)
    assert not possible(gate, 5, np.array([85, 72, 84, 57, 66]), 0.0, 0.8)
    assert possible(gate, 5, np.array([85, 72, 84, 59, 66]), 0.0, 0.8)
    assert possible(gate, 5, np.array([85, 72, 84, 57, 68]), 0.0, 0.8)


def test_projected_union_visits_overlaps_once_and_preserves_joint_bounds():
    from gear_optimizer.solver.exact_bnb import _NO_TIMING, _SUB_BINS
    from gear_optimizer.solver.exact_dfs import _walk_pieces

    dual, p, region = _timing_problem()
    p.grid_frontier_count[0, 45, 54] = 0
    gate = build(region, dual, p, stat_curves(), 1.0)
    ids = np.arange(len(dual.space[0]), dtype=np.int32)
    prices = np.repeat(dual.init_prices, 2, axis=0)
    prices[1, 0] = 1.0
    # One piece requires high FT, the other high FF. Each accepts the high/high
    # overlap. The low/low corner fits the outer bounds but neither piece.
    floors = np.array([[60, 0], [0, 69]], np.int32)
    caps = np.full((2, 5), 160, np.int32)
    slacks = np.full((2, 2), 1e6)
    bins = np.full((2 * _SUB_BINS, 2), -1e18)
    bins[::_SUB_BINS] = slacks
    pieces = (
        slacks, caps, floors, bins, caps.repeat(_SUB_BINS, axis=0),
        np.zeros((len(bins), 4), np.int32), floors.repeat(_SUB_BINS, axis=0), _NO_TIMING,
    )
    visited = []

    def consume(rows):
        visited.extend(map(tuple, rows[:, :2].tolist()))
        return 0.0

    args = dual.space, (ids, ids), prices, pieces, True
    remaining, done = _walk_pieces(args, 1, consume, gate=gate)
    assert done and len(remaining) == 0
    assert sorted(visited) == [(0, 3), (1, 2), (1, 3)]


def test_projection_keeps_capped_fever_for_every_gem_residue_and_gear_overflow():
    dual, p, region = _timing_problem()
    items, _, _, fixed = dual.space
    items[:] = 0
    fixed[3:5] = 60, 69
    region[0][0, :2] = 100, 0
    region[3][0, [5, 7]] = 160
    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    x, y = np.ogrid[:91, :91]
    for start in (154, 155, 156, 157, 158, 159, 160, 161, 165):
        # One gear slot supplies the last six FM. Check the prefixes before and after it.
        fixed[2] = start - 6
        items[4, 2] = 6
        power = pp[85] + fixed[5] + 12 * 90
        unit = (power - 12 * (x + y)) * cm[np.minimum(160, 72 + 2 * x)]
        base = 60 * np.floor(unit) + 40 * np.floor(unit * fm[np.minimum(160, start + 3 * y)])
        gems = max(0, (160 - start + 2) // 3)
        score = 100 * np.floor((power - 12 * gems) * cm[72] * fm[160])
        assert score > base[x + y <= 90].max()
        gate = build(region, dual, p, curves, score)
        assert gate[0].size
        for depth in range(7):
            stats = fixed[:5] + (items[4, :5] if depth >= 3 else 0)
            assert possible(gate, depth, stats, 0.0, 0.8), (start, depth)
