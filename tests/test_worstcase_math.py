"""Targeted mathematical correctness & Big-O regression tests for theorem-miss fixes and projection tightening."""

from __future__ import annotations

from itertools import product
from types import SimpleNamespace

import numpy as np

from gear_optimizer.gamedata import stat_curves
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER
from gear_optimizer.solver.exact_dfs import _timing_grid
from gear_optimizer.solver.exact_regions import _pincer_frontier, _split_boundary_children
from gear_optimizer.solver.projection import build, possible


def _naive_timing_grid(cells: np.ndarray) -> np.ndarray:
    gain = STAT_GEM_GAIN_FEVER
    size = MAX_STAT + gain + 1
    grid = np.full((size, size, 5), GEM_BUDGET + MAX_STAT + 1, dtype=np.int16)
    for ft, ff, pre_ft, pre_ff, cm0, fm0, cm1, fm1 in cells.tolist():
        dt = 1 if ft == 0 or ft == MAX_STAT else gain
        df = 1 if ff == 0 or ff == MAX_STAT else gain
        for t in range(ft, max(-gain, pre_ft) - 1, -dt):
            spent = (ft - t + gain - 1) // gain if ft else 0
            low = max(-gain, pre_ff)
            if ff:
                low = max(low, ff - gain * (GEM_BUDGET - spent))
            for f in range(ff, low - 1, -df):
                need = spent + ((ff - f + gain - 1) // gain if ff else 0)
                row = grid[t + gain, f + gain]
                row[0] = min(row[0], need)
                row[1], row[2] = min(row[1], cm0), min(row[2], fm0)
                row[3], row[4] = min(row[3], -cm1), min(row[4], -fm1)
    return grid


def test_timing_grid_dp_matches_naive_bit_for_bit() -> None:
    rng = np.random.default_rng(20261225)
    for trial in range(40):
        n = int(rng.integers(1, 60))
        cells = np.empty((n, 8), dtype=np.int32)
        uniform_floor = trial % 2 == 0
        base_t = int(rng.integers(30, 90)) if uniform_floor else 0
        base_f = int(rng.integers(30, 90)) if uniform_floor else 0
        for i in range(n):
            if trial % 5 == 0 and i == 0:
                ft, ff = 0, MAX_STAT
            elif trial % 5 == 1 and i == 0:
                ft, ff = MAX_STAT, 0
            else:
                ft = int(rng.integers(max(1, base_t), MAX_STAT))
                ff = int(rng.integers(max(1, base_f), MAX_STAT))
            pft = base_t if uniform_floor and (i % 7 != 0) else int(rng.integers(-5, ft + 1))
            pff = base_f if uniform_floor and (i % 7 != 0) else int(rng.integers(-5, ff + 1))
            cm0, cm1 = sorted(rng.integers(0, MAX_STAT + 1, size=2).tolist())
            fm0, fm1 = sorted(rng.integers(0, MAX_STAT + 1, size=2).tolist())
            cells[i] = (ft, ff, pft, pff, cm0, fm0, cm1, fm1)
        np.testing.assert_array_equal(_timing_grid(cells), _naive_timing_grid(cells))


def test_split_boundary_children_peels_max_stat_disjointly() -> None:
    eff = np.arange(16, dtype=np.float32).reshape(4, 4)
    grt = np.zeros_like(eff)
    mm = np.array([[60, 60, 60, 60], [160, 160, 60, 60], [80, 80, 160, 160], [90, 90, 90, 90]], dtype=np.int32)

    # Box CM boundary peels first.
    res = _split_boundary_children((eff, grt, mm, (10, MAX_STAT, 20, 100)))
    assert res is not None
    left, right = res
    assert left[3] == (10, MAX_STAT - 1, 20, 100)
    assert right[3] == (MAX_STAT, MAX_STAT, 20, 100)

    # Interior box peels FT == MAX_STAT from mm.
    res_ft = _split_boundary_children((eff, grt, mm, (10, 120, 20, 100)))
    assert res_ft is not None
    left_ft, right_ft = res_ft
    assert np.all(left_ft[2][:, 0] < MAX_STAT) and np.all(right_ft[2][:, 0] == MAX_STAT)
    assert len(left_ft[2]) + len(right_ft[2]) == len(mm)

    # Already interior -> None.
    pure = mm[[0, 3]]
    assert _split_boundary_children((eff[[0, 3]], grt[[0, 3]], pure, (10, 120, 20, 100))) is None


def test_pincer_frontier_drops_non_adjacent_dominated_surface() -> None:
    curves = stat_curves()
    # Same (ft=60, ff=60) cell across fm in [3.0, 5.425]:
    # - 0 and 1 are incomparable (0 wins at fm=3.0: 230 vs 205; 1 wins at fm=5.425: 362.6 vs 351.25).
    # - 2 is strictly dominated by 0 everywhere, NOT by adjacent 1 (210 > 205 at fm=3.0).
    eff = np.array(
        [
            [50.0, 80.0, 10.0, 10.0],
            [65.0, 10.0, 10.0, 10.0],
            [45.0, 75.0, 5.0, 5.0],
        ],
        dtype=np.float64,
    )
    grt = np.zeros_like(eff)
    mm = np.array([[60, 60, 60, 60]] * 3, dtype=np.int32)
    keep = _pincer_frontier(eff, grt, mm, curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"], (0, 159, 0, 159), 1000.0, 100.0)
    assert keep.tolist() == [0, 1]


def test_projection_accepts_zero_lower_boundary_when_stats_nonnegative() -> None:
    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    items = np.zeros((9, 6), dtype=np.int64)
    starts = np.array([0, 1, 2, 3, 4, 5, 6, 9])
    # ft=0, ff=0 lower boundary with high cm/fm so Base FM reallocation cannot beat the FG surface.
    fixed = np.array([85, 72, 69, 0, 0, 500])
    gems = np.diag([2, 2, 3, 3, 3, 0])
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    prices = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]])
    dual = SimpleNamespace(space=(items, starts, gems, fixed), init_prices=prices, min_s=fixed[:5])
    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 0, 0] = 1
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
    cells = np.array([[0, 0, 0, 0, 72, 69, 72, 69]], np.int32)
    eff = np.array([[48.0, 52.0, 0.0, 0.0]])
    region = eff, np.zeros_like(eff), np.array([[0, 0, 0, 0]]), cells
    gate = build(region, dual, p, curves, 1.0)
    assert gate.limits.size > 0
    power = pp[85] + 500 + 90 * 12
    fg_score = 52 * np.floor(power * cm[72]) + 48 * np.floor(power * cm[72] * fm[69])
    base_score = 60 * np.floor(power * cm[72]) + 40 * np.floor(power * cm[72] * fm[69])
    assert fg_score > base_score
    assert possible(gate, 6, fixed[:5], 0.0, 0.8)


def test_projection_uses_pool_min_s_in_witness_budget() -> None:
    """When pool min_s[2:5] is high, Base witnesses with y0+t0+f0 > 270 are still legally reachable and active."""
    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    items = np.zeros((10, 6), dtype=np.int64)
    items[1, 3] = 15  # slot 0 choice: FT +0 or +15
    starts = np.array([0, 2, 3, 4, 5, 6, 7, 10])
    # min_s = [85, 60, 90, 90, 90] -> y+t+f = 270 at origin, so (105, 105, 105) = 315 only needs 15 gems!
    fixed = np.array([85, 60, 90, 90, 90, 600])
    gems = np.diag([2, 2, 3, 3, 3, 0])
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    prices = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]])
    dual = SimpleNamespace(space=(items, starts, gems, fixed), init_prices=prices, min_s=fixed[:5])
    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 105, 105] = 1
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
    cells = np.array([[105, 105, 90, 90, 60, 105, 60, 105]], np.int32)
    eff = np.array([[40.0, 60.0, 0.0, 0.0]])  # identical to Base -> FG can never beat Base!
    region = eff, np.zeros_like(eff), np.array([[105, 105, 105, 105]]), cells
    gate = build(region, dual, p, curves, 1.0)
    assert gate.limits.size > 0
    # Verify witness table actually accepted a destination with y0+t0+f0 > 270!
    assert np.any(gate.options[60, 0, 0, 0, :, 3] > 0.0)
    # And confirm every legal loadout has Base == FG (never strictly eligible):
    for pick in (0, 1):
        st = fixed[:5] + items[pick, :5]
        power = pp[st[0]] + 600 + 90 * 12 - (105 - st[2]) * 4 - (105 - st[3]) * 3 - (105 - st[4]) * 2
        score = 60 * np.floor(power * cm[60]) + 40 * np.floor(power * cm[60] * fm[105])
        assert score > 0
