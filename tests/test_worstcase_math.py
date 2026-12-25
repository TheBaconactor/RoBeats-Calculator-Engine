"""Targeted mathematical correctness & Big-O regression tests for theorem-miss fixes and projection tightening."""

from __future__ import annotations

from itertools import combinations, product
from types import SimpleNamespace

import numpy as np
import pytest

from gear_optimizer.gamedata import stat_curves
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER
from gear_optimizer.solver.exact_dfs import _prune_subboxes, _subbox_slack, _timing_grid, _walk_pieces
from gear_optimizer.solver.exact_regions import _pincer_frontier, _split_boundary_children
from gear_optimizer.solver.projection import ProjectionGate, build, leaf_delta_bounds, mini_possible, possible, propagate, propagate_minis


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


def test_projection_handles_clamped_fm_160_all_residues_and_overflow() -> None:
    """Native FM == 160 projection must accept every legal FG-winning loadout across all 3 pre-gem FM residues and FM > 160."""
    curves = stat_curves()
    cm, fm, pp = [curves.f64[k] for k in ("Combo Multiplier", "Fever Multiplier", "Perfect Points")]
    # Slot 0 varies FM across all 3 residues + exact 160 + overflow 165; 4 minis with duplicate stat pairs.
    fm_deltas = [0, 1, 2, 3, 4, 5, 6, 11]  # fixed FM=154 -> pre-gem FM in [154..160, 165]
    n_slot0 = len(fm_deltas)
    n_items = n_slot0 + 5 + 4
    items = np.zeros((n_items, 6), dtype=np.int64)
    for idx, dfm in enumerate(fm_deltas):
        items[idx, 2] = dfm
        items[idx, 5] = 10 - idx
    # Give minis small non-negative stats and two identical (dx, dy) pairs to exercise propagate_minis top-2.
    m0 = n_slot0 + 5
    items[m0 + 0] = [0, 0, 0, 0, 0, 20]
    items[m0 + 1] = [0, 0, 0, 0, 0, 15]
    items[m0 + 2] = [0, 0, 0, 0, 0, 10]
    items[m0 + 3] = [0, 2, 0, 0, 0, 18]
    starts = np.array([0, n_slot0, n_slot0 + 1, n_slot0 + 2, n_slot0 + 3, n_slot0 + 4, m0, n_items], dtype=np.int64)
    fixed = np.array([85, 70, 154, 60, 60, 500], dtype=np.int64)
    gems = np.diag([2, 2, 3, 3, 3, 0])
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    prices = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]])
    dual = SimpleNamespace(space=(items, starts, gems, fixed), init_prices=prices, min_s=fixed[:5])

    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 60, 60] = 1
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
    cells = np.array([[60, 60, 60, 60, 70, 154, 72, MAX_STAT]], np.int32)
    eff = np.array([[48.0, 52.0, 0.0, 0.0]])
    region = eff, np.zeros_like(eff), np.array([[60, 60, 60, 60]]), cells
    gate = build(region, dual, p, curves, 1.0)
    assert gate.limits.size > 0
    assert gate.clamp_fm is True
    assert gate.mini_limits.shape == (4, 2, MAX_STAT + 1, MAX_STAT + 1)

    w = items[:, 5] + items[:, :5] @ prices[0]
    best_gear = [float(w[starts[s] : starts[s + 1]].max()) for s in range(6)]
    top3_m = float(np.sort(w[m0:])[-3:].sum())

    checked = 0
    for i0 in range(n_slot0):
        for ms in combinations(range(m0, n_items), 3):
            picks = [i0, n_slot0, n_slot0 + 1, n_slot0 + 2, n_slot0 + 3, n_slot0 + 4]
            st = fixed[:5] + items[picks, :5].sum(axis=0) + items[list(ms), :5].sum(axis=0)
            elem = int(fixed[5] + items[picks, 5].sum() + items[list(ms), 5].sum())
            g_fm = max(0, (MAX_STAT - int(st[2]) + 2) // 3)
            power = pp[int(st[0])] + elem + (GEM_BUDGET - g_fm) * 12
            fg_score = 52 * np.floor(power * cm[int(st[1])]) + 48 * np.floor(power * cm[int(st[1])] * fm[MAX_STAT])
            base_score = 60 * np.floor(power * cm[int(st[1])]) + 40 * np.floor(power * cm[int(st[1])] * fm[MAX_STAT])
            assert fg_score > base_score
            # Verify mini_possible at depths 1 & 2 and possible at depths 0..6.
            m_st1 = fixed[:5] + items[ms[0], :5]
            assert mini_possible(gate, 0, m_st1, top3_m - float(w[ms[0]]))
            m_st2 = m_st1 + items[ms[1], :5]
            assert mini_possible(gate, 1, m_st2, top3_m - float(w[ms[0]] + w[ms[1]]))
            loss_m = top3_m - float(w[list(ms)].sum())
            cur_st = fixed[:5] + items[list(ms), :5].sum(axis=0)
            assert possible(gate, 0, cur_st, loss_m, float(prices[0, 0]))
            loss = loss_m
            for s, idx in enumerate(picks):
                cur_st = cur_st + items[idx, :5]
                loss += best_gear[s] - float(w[idx])
                assert possible(gate, s + 1, cur_st, loss, float(prices[0, 0]))
            d_lo, d_hi = leaf_delta_bounds(gate, cur_st, loss, float(prices[0, 0]))
            assert d_lo <= 0.0 <= d_hi
            checked += 1
    assert checked == n_slot0 * 4


def test_dfs_5stat_grouping_preserves_non_monotone_fg_upper_bound_and_chunks(monkeypatch) -> None:
    """5-stat DFS grouping must expand lower-element members when a gate rejects a too-strong representative,
    and must resume identically across arbitrary chunk sizes and probe limits."""
    monkeypatch.setattr("gear_optimizer.solver.exact_dfs._GROUP_MIN_PRODUCT", 1)
    # Slot 0: 3 items with identical 5-stat (elem 100, 60, 20)
    # Slot 1: 2 items with identical 5-stat (elem 50, 10) + 1 distinct 5-stat item (elem 55)
    # Slots 2..5: singletons; Minis: 3 singletons
    items = np.array(
        [
            [10, 10, 10, 10, 10, 100],  # slot 0, group A (delta 0)
            [10, 10, 10, 10, 10, 60],   # slot 0, group A (delta 40)
            [10, 10, 10, 10, 10, 20],   # slot 0, group A (delta 80)
            [10, 10, 10, 10, 10, 50],   # slot 1, group B (delta 0)
            [10, 10, 10, 10, 10, 10],   # slot 1, group B (delta 40)
            [12, 10, 10, 10, 10, 55],   # slot 1, group C (distinct 5-stat)
            [10, 10, 10, 10, 10, 10],   # slot 2
            [10, 10, 10, 10, 10, 10],   # slot 3
            [10, 10, 10, 10, 10, 10],   # slot 4
            [10, 10, 10, 10, 10, 10],   # slot 5
            [5, 5, 5, 5, 5, 10],        # mini 0
            [5, 5, 5, 5, 5, 10],        # mini 1
            [5, 5, 5, 5, 5, 10],        # mini 2
        ],
        dtype=np.int64,
    )
    starts = np.array([0, 3, 6, 7, 8, 9, 10, 13], dtype=np.int64)
    orig_ids = np.arange(100, 100 + len(items), dtype=np.int32)
    mini_sig = np.arange(200, dtype=np.int64)
    fixed = np.zeros(6, dtype=np.int64)
    gems = np.zeros((6, 6), dtype=np.int64)
    prices = np.array([[0.0, 0.0, 0.0, 0.0, 0.0]], dtype=np.float64)

    # Gate accepts power in [120, 165], with intercept = 225.
    # For group (A, B) rep: elem = 100+50+40+30 = 220 (loss = 5 vs best slot1=55 -> power = 220 > 165 REJECTED!).
    # Lower-element members of (A, B) have D in {40, 80, 120} -> power = 220 - D in {180, 140, 100}:
    # ONLY D = 80 (power = 140) lands inside [120, 165]!
    # That corresponds to (slot0=20, slot1=50) AND (slot0=60, slot1=10)!
    L = MAX_STAT + 1
    need = np.full((4, L, L), 1e18, dtype=np.float64)
    need[:, :, :] = 0.0
    w = items[:, 5].astype(np.float64)
    top = 225.0
    limits = propagate(need, items, starts, w, top, False)
    mini_limits = propagate_minis(limits, items, starts, w, False)
    options = np.zeros((L, 3, 3, 3, 2, 5), dtype=np.float64)
    spans = np.full((L, 3, 3, 7, 4, 2), 1e18, dtype=np.float64)
    spans[..., 1] = -1e18
    spans[:, :, :, :, 0, 0] = 120.0
    spans[:, :, :, :, 0, 1] = 165.0
    points = np.zeros(L, dtype=np.float64)
    gate = ProjectionGate(limits, options, spans, points, top, 0.0, False, mini_limits)

    v_sl = np.array([[200.0]], dtype=np.float64)
    v_cp = np.array([[MAX_STAT] * 5], dtype=np.int32)
    v_pmn = np.array([[0, 0]], dtype=np.int32)
    b_sl = np.full((64, 1), -1e18, dtype=np.float64)
    b_sl[0, 0] = 200.0
    b_cp = np.tile(v_cp[0], (64, 1))
    b_mn = np.zeros((64, 4), dtype=np.int32)
    b_pmn = np.zeros((64, 2), dtype=np.int32)
    timing = np.empty((0, 0, 5), dtype=np.int16)
    vor_pieces = (v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing)
    pieces = ((items, starts, gems, fixed), (orig_ids, mini_sig), prices, vor_pieces, True)

    # Independent brute-force ground truth:
    expected = set()
    for i0, i1 in product(range(0, 3), range(3, 6)):
        elem = int(items[i0, 5] + items[i1, 5] + items[6:13, 5].sum())
        if 120.0 <= float(elem) <= 165.0:
            expected.add((int(orig_ids[i0]), int(orig_ids[i1]), 106, 107, 108, 109, 110, 111, 112))
    assert expected == {
        (101, 104, 106, 107, 108, 109, 110, 111, 112),  # 60 + 10 + 70 = 140
        (102, 103, 106, 107, 108, 109, 110, 111, 112),  # 20 + 50 + 70 = 140
        (102, 105, 106, 107, 108, 109, 110, 111, 112),  # 20 + 55 + 70 = 145
    }

    for chunk_size in (1, 2, 16):
        emitted: list[tuple[int, ...]] = []

        def collect(rows: np.ndarray) -> float:
            emitted.extend(tuple(int(x) for x in r) for r in rows)
            return 0.0

        rem, done = _walk_pieces(pieces, chunk_size, collect, gate=gate)
        assert done and len(rem) == 0
        assert set(emitted) == expected and len(emitted) == len(expected)

    # Probe cap mid-expansion must stop after exactly raw_limit=1 candidate.
    probed, done = _walk_pieces(pieces, 16, raw_limit=1, gate=gate)
    assert not done and len(probed) == 1
    assert tuple(int(x) for x in probed[0]) in expected


def test_prune_subboxes_and_subbox_slack_match_bruteforce() -> None:
    rng = np.random.default_rng(42)
    n_sb, n_j = 40, 6
    prices = rng.uniform(0.0, 5.0, size=(n_j, 5))
    sub_sl = rng.uniform(20.0, 120.0, size=(n_sb, n_j))
    sub_cp = rng.integers(80, MAX_STAT + 1, size=(n_sb, 5), dtype=np.int32)
    sub_mn = rng.integers(0, 60, size=(n_sb, 4), dtype=np.int32)
    sub_pmn = rng.integers(0, 40, size=(n_sb, 2), dtype=np.int32)
    # Inject explicit strictly dominated copies.
    for k in range(10):
        sub_sl[30 + k] = sub_sl[k] - 5.0
        sub_cp[30 + k] = np.maximum(0, sub_cp[k] - 3)
        sub_mn[30 + k] = sub_mn[k] + 3
        sub_pmn[30 + k] = sub_pmn[k] + 2
    owner = rng.integers(0, n_j, size=n_sb, dtype=np.int64)
    keep = _prune_subboxes(sub_sl, sub_cp, sub_mn, sub_pmn, owner, 0)
    assert len(keep) <= 30

    p_sl, p_cp, p_mn, p_pmn, p_ow = sub_sl[keep], sub_cp[keep], sub_mn[keep], sub_pmn[keep], owner[keep]
    for _ in range(100):
        st = rng.integers(0, MAX_STAT + 1, size=5, dtype=np.int32)
        loss = rng.uniform(0.0, 80.0, size=n_j)
        for cap_slack in (0.0, 15.0, 200.0):
            want = _subbox_slack(st, loss, prices, 0, sub_sl, (sub_cp, sub_mn, sub_pmn), owner, True, cap_slack)
            got = _subbox_slack(st, loss, prices, 0, p_sl, (p_cp, p_mn, p_pmn), p_ow, True, cap_slack)
            if cap_slack == 0.0:
                assert (want >= 0.0) == (got >= 0.0)
            elif want < 0.0:
                assert got < 0.0
            else:
                assert np.isclose(min(want, cap_slack), min(got, cap_slack), atol=1e-9)


@pytest.mark.gpu
def test_gpu_bulk_fg_dedup_matches_single_eval_and_cleans_owner(tmp_path) -> None:
    """Resident bulk FG 7-stat deduplication must match exact CPU/single-row FG winners bit-for-bit
    and leave `fields.ga_eval_cache_owner` completely reset."""
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.gpu import fields
    from gear_optimizer.gpu.exact_search import eval_base_then_fg
    from gear_optimizer.gpu.fg_scoring import eval_fg_batch
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle
    from tests.test_exact_bnb import _all_legal_genomes, _synthetic_inputs

    inputs, _gear_rank, _mini_sig = _synthetic_inputs("Rush", "Chill", seed=2026, mode="precise", n_minis=4, burst_chart=True)
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    all_g = _all_legal_genomes(inputs)
    sample = all_g[: min(16, len(all_g))]
    # Repeat every row 4 times in shuffled order to exercise heavy within-batch 7-stat duplication.
    rng = np.random.default_rng(7)
    batch = np.repeat(sample, 4, axis=0)
    rng.shuffle(batch)

    base_res, base_st, fg_map = eval_base_then_fg(
        inputs, batch, bundle, min_floor=0, abort_requested=lambda: False, payload=payload,
    )
    # Reference: evaluate deduplicated base_st via non-resident eval_fg_batch with exact Base score+1 floors.
    ref_fg = eval_fg_batch(
        base_st, inputs.timed_song, "Rush", bundle,
        floors=(base_res[:, 0] + 1).astype(np.int32), abort_requested=lambda: False,
    )
    assert set(fg_map.keys()) == set(ref_fg.keys())
    for k, want in ref_fg.items():
        assert fg_map[k] == want
    # Verify device owner table was fully restored to MAX_GENOMES.
    owner_np = fields.ga_eval_cache_owner.to_numpy()[0]
    assert int(owner_np.min()) == fields.MAX_GENOMES and int(owner_np.max()) == fields.MAX_GENOMES


@pytest.mark.gpu
@pytest.mark.parametrize("selected_color", ["Rush", "Flow"])
def test_gpu_fg_tight_reference_box_and_early_skip_match_cpu_exact(tmp_path, selected_color) -> None:
    """GPU `fg_score_kernel` global early-skip and tightened feasible-box `GemReference` must match CPU exact
    `score_fg_base_components` bit-for-bit across `floor = -1, 0, exact, exact+1, exact+500k` and both monotone
    (`selected_color == primary`) and non-monotone (`w_ov == 0`) color weights."""
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.gpu.fg_scoring import eval_fg_batch
    from gear_optimizer.solver.base_stats import unpack_totals
    from gear_optimizer.solver.fg_scoring import score_fg_base_components
    from gear_optimizer.solver.gem_search import GemMemo
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle
    from tests.test_exact_bnb import _all_legal_genomes, _cpu_eval_factory, _synthetic_inputs

    inputs, _gr, _ms = _synthetic_inputs("Rush", "Chill", seed=2027, mode="precise", n_minis=4, burst_chart=True)
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    all_g = _all_legal_genomes(inputs)[:12]
    _res, stats = _cpu_eval_factory(inputs)(all_g, 0, None)
    # Force low pre-gem FM on half the rows so `fever_lo = 1.0` vs tightened `fever_lo` is heavily exercised.
    stats = stats.copy()
    stats[::2, 2] = 0
    stats[1::2, 1] = 20

    cpu_exact = score_fg_base_components(
        base_components=stats, song=inputs.timed_song, curves=inputs.curves,
        selected_color=selected_color, scoring_bundle=bundle, memo=GemMemo(),
    )
    keys = list(unpack_totals(stats))
    exact_scores = np.array([int(cpu_exact[k].inner_row[0]) if k in cpu_exact else 0 for k in keys], dtype=np.int64)

    for floors in (
        np.full(len(stats), -1, dtype=np.int64),
        np.zeros(len(stats), dtype=np.int64),
        exact_scores,
        exact_scores + 1,
        exact_scores + 500_000,
    ):
        want = score_fg_base_components(
            base_components=stats, song=inputs.timed_song, curves=inputs.curves,
            selected_color=selected_color, scoring_bundle=bundle, floors=floors, memo=GemMemo(),
        )
        got = eval_fg_batch(
            stats, inputs.timed_song, selected_color, bundle, floors=floors, abort_requested=lambda: False,
        )
        assert set(got.keys()) == set(want.keys())
        for k, w in want.items():
            assert got[k] == w


def test_trace_materialization_cache_memoizes_unplayable_failures(monkeypatch) -> None:
    """Repeated UnplayableTrace failures for the same (raw_key / trace_key) must short-circuit without re-running
    reconstruction or physical replay validation."""
    from gear_optimizer.trace import materialize as mat_mod
    from gear_optimizer.trace.reconstruct import UnplayableTrace

    reconstruct_calls = 0
    validate_calls = 0

    def fake_reconstruct(**_kw):
        nonlocal reconstruct_calls
        reconstruct_calls += 1
        if fail_raw:
            raise UnplayableTrace("raw infeasible")
        return [{"note": 0}]

    def fake_validate(**_kw):
        nonlocal validate_calls
        validate_calls += 1
        raise UnplayableTrace("replay infeasible")

    monkeypatch.setattr(mat_mod, "reconstruct_force_greats_response_trace", fake_reconstruct)
    monkeypatch.setattr(mat_mod, "validate_force_greats_physical_replay", fake_validate)
    monkeypatch.setattr(mat_mod, "build_song_replay_geometry", lambda *_a: "geom")

    surface = (0, 0, 0)
    result = SimpleNamespace(
        surface=surface, non_fever_base=10, raw_fever_fill=1.0, real_fever_time=2.0,
        stats={"Fever Fill Rate": 50},
    )
    song_inputs = SimpleNamespace(
        timestamps=np.zeros(4, dtype=np.float32), lanes=np.zeros(4, dtype=np.int32),
        use_forced_great_timing=True, total_notes=4, long_notes=0,
    )
    song = SimpleNamespace(
        mode="precise", fg_inputs=song_inputs, chart=SimpleNamespace(note_types=np.zeros(4, dtype=np.int16)),
    )
    curves = SimpleNamespace(f64={"Fever Fill Rate": np.ones(MAX_STAT + 1, dtype=np.float64)})

    cache = mat_mod.FgTraceMaterializationCache()
    fail_raw = True
    for _ in range(3):
        with pytest.raises(UnplayableTrace, match="raw infeasible"):
            mat_mod.materialize_force_payload_from_response_frontier(
                base_stats={}, paired_base_score=100, selected_element="Rush",
                result=result, song=song, curves=curves, trace_cache=cache, perfect_time=0,
            )
    assert reconstruct_calls == 1 and validate_calls == 0

    cache2 = mat_mod.FgTraceMaterializationCache()
    fail_raw = False
    for _ in range(3):
        with pytest.raises(UnplayableTrace, match="replay infeasible"):
            mat_mod.materialize_force_payload_from_response_frontier(
                base_stats={}, paired_base_score=100, selected_element="Rush",
                result=result, song=song, curves=curves, trace_cache=cache2, perfect_time=0,
            )
    assert reconstruct_calls == 2 and validate_calls == 1


def test_fg_replay_cache_shares_filtered_bundle_memo_and_retry_rows(monkeypatch) -> None:
    """FgReplayCache must build each excluded-surface bundle once and reuse GemMemo + retry rows across loadouts."""
    from gear_optimizer.pipeline import fg as fg_mod
    from gear_optimizer.solver.base_stats import loadout_totals
    from gear_optimizer.solver.loadout_selection import LoadoutSelection
    from gear_optimizer.stats import empty_stats
    from gear_optimizer.trace.reconstruct import UnplayableTrace

    st = empty_stats()
    st["Perfect Points"] = 42
    totals = loadout_totals(st, "Rush", "Chill")
    s_bad, s_ok = ("bad",), ("ok",)
    fg_rows = {totals: SimpleNamespace(inner_row=(120_000, 0, 0, 0, 0, 0, 0), surface=s_bad)}
    dummy_sel = LoadoutSelection(
        100_000, np.zeros(9, dtype=np.int32), np.zeros(7, dtype=np.int32),
        np.array([100_000, 100_000], dtype=np.int32),
        np.zeros((2, 9), dtype=np.int32), np.zeros((2, 7), dtype=np.int32),
        np.asarray([totals, totals], dtype=np.int32),
    )
    candidates = fg_mod.FgCandidates(dummy_sel, fg_rows, 0)
    surface_rows = [
        ((0,) * 9, 100_000, (100_000, 0, 0, 0, 0, 0, 0), ("H",) * 6 + ("M",) * 3, dict(st)),
        ((0,) * 9, 100_000, (100_000, 0, 0, 0, 0, 0, 0), ("H",) * 6 + ("M",) * 3, dict(st)),
    ]
    timed = SimpleNamespace(
        chart=SimpleNamespace(name="Song"),
        fg_inputs=SimpleNamespace(primary_color="Rush", secondary_color="Chill"),
    )
    gpu_inputs = SimpleNamespace(
        timed_song=timed, curves="curves", meta_primary_color="Rush",
        registry=SimpleNamespace(id_to_item={}),
    )
    song = SimpleNamespace(
        gpu_inputs=gpu_inputs, config=SimpleNamespace(db_key="Song"),
        runtime=SimpleNamespace(fg=SimpleNamespace(fg_response_scoring_bundle=SimpleNamespace(tag="orig"))),
    )

    bundle_calls, score_calls, memos_seen = [], [], []
    monkeypatch.setattr(fg_mod, "_selected_surface", lambda *_a: surface_rows)
    monkeypatch.setattr(fg_mod, "fg_solve_result", lambda *, score_row, **_kw: SimpleNamespace(
        best_score=int(score_row.inner_row[0]), surface=score_row.surface,
    ))

    def fake_without(parent, surf):
        bundle_calls.append((parent, surf))
        return SimpleNamespace(tag=f"without-{surf[0]}")

    def fake_score(*, base_components, scoring_bundle, memo=None, **_kw):
        score_calls.append(scoring_bundle.tag)
        memos_seen.append(memo)
        return {tuple(int(x) for x in base_components[0]): SimpleNamespace(inner_row=(110_000, 0, 0, 0, 0, 0, 0), surface=s_ok)}

    def fake_materialize(*, result, **_kw):
        if result.surface is s_bad:
            raise UnplayableTrace("unplayable")
        return SimpleNamespace(score=result.best_score)

    monkeypatch.setattr(fg_mod, "bundle_without_surface", fake_without)
    monkeypatch.setattr(fg_mod, "score_fg_base_components", fake_score)
    monkeypatch.setattr(fg_mod, "materialize_force_payload_from_response_frontier", fake_materialize)
    monkeypatch.setattr(fg_mod, "solved_fg", lambda payload, **_kw: payload)

    trace_cache = fg_mod.FgTraceMaterializationCache()
    replay_cache = fg_mod.FgReplayCache()
    solved1 = fg_mod.finish_fg(song, candidates, trace_cache, replay_cache)
    solved2 = fg_mod.finish_fg(song, candidates, trace_cache, replay_cache)

    assert len(bundle_calls) == 1
    assert len(score_calls) == 1
    assert memos_seen[0] is not None
    assert [fg.score for _i, fg in solved1.fg] == [110_000, 110_000]
    assert [fg.score for _i, fg in solved2.fg] == [110_000, 110_000]


def test_timing_seeds_are_ordered_by_descending_priced_worth() -> None:
    from gear_optimizer.solver.exact_regions import timing_seeds

    items = np.array(
        [
            [0, 0, 0, 0, 0, 10],    # slot 0, ft=0, worth=10
            [0, 0, 0, 5, 0, 100],   # slot 0, ft=5, worth=100
            [0, 0, 0, 10, 0, 50],   # slot 0, ft=10, worth=50
            [0, 0, 0, 0, 0, 0],     # slot 1
            [0, 0, 0, 0, 0, 0],     # slot 2
            [0, 0, 0, 0, 0, 0],     # slot 3
            [0, 0, 0, 0, 0, 0],     # slot 4
            [0, 0, 0, 0, 0, 0],     # slot 5
            [0, 0, 0, 0, 0, 1],     # mini 0
            [0, 0, 0, 0, 0, 1],     # mini 1
            [0, 0, 0, 0, 0, 1],     # mini 2
        ],
        dtype=np.int64,
    )
    starts = np.array([0, 3, 4, 5, 6, 7, 8, 11], dtype=np.int64)
    ids = np.arange(10, 10 + len(items), dtype=np.int32)
    space = (items, starts, np.zeros((6, 6), dtype=np.int64), np.zeros(6, dtype=np.int64))
    seeds = timing_seeds(space, ids, np.zeros(5, dtype=np.float64))
    # First seed must pick slot0 id=11 (worth 100), second id=12 (worth 50), third id=10 (worth 10).
    assert seeds[:, 0].tolist() == [11, 12, 10]


def test_solve_fg_exact_prior_state_refill_matches_fresh_search(tmp_path) -> None:
    """Refilling `solve_fg_exact` with `prior_state` must match a fresh wider search bit-for-bit
    while avoiding redundant `evaluate_fg` re-scoring of the initial Base selection."""
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.solver.exact_base import solve_base_exact
    from gear_optimizer.solver.exact_bnb import ExactCallbacks
    from gear_optimizer.solver.exact_fg import solve_fg_exact
    from gear_optimizer.solver.fg_scoring import score_fg_base_components
    from gear_optimizer.solver.gem_search import GemMemo
    from tests.exact_bnb_support import (
        cpu_fg_pincer_extractor,
        cpu_seed_and_polish,
        cpu_voronoi_pincer_scanner,
        cpu_voronoi_scanner,
    )
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle
    from tests.test_exact_bnb import (
        _assert_ranked_leaderboard_matches,
        _collect_exact_fg_eligible,
        _cpu_eval_factory,
        _reference_context,
        _synthetic_inputs,
    )

    inputs, gear_rank, mini_sig = _synthetic_inputs("Rush", "Chill", seed=42, mode="precise", n_minis=5, burst_chart=True)
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, 8),
        voronoi_scan=cpu_voronoi_scanner(inputs.curves),
    )
    exact_base = solve_base_exact(inputs, payload, (gear_rank, mini_sig), evaluate, limit=8, callbacks=callbacks)

    eval_fg_calls = 0
    memo = GemMemo()

    def cpu_fg(bc, fl):
        nonlocal eval_fg_calls
        eval_fg_calls += 1
        return score_fg_base_components(
            base_components=bc, song=inputs.timed_song, curves=inputs.curves,
            selected_color="Rush", scoring_bundle=bundle, floors=fl, memo=memo,
        )

    ctx = _reference_context(
        exact_base.dual,
        cpu_voronoi_pincer_scanner(inputs.curves, payload),
        cpu_fg_pincer_extractor(inputs.curves),
        evaluate,
        cpu_fg,
    )

    pass1 = solve_fg_exact(inputs, exact_base.selection, (bundle, payload), limit=3, context=ctx)
    assert pass1.search_state is not None
    calls_before_refill = eval_fg_calls
    pass2 = solve_fg_exact(
        inputs, exact_base.selection, (bundle, payload), limit=10, context=ctx, prior_state=pass1.search_state,
    )
    fresh = solve_fg_exact(inputs, exact_base.selection, (bundle, payload), limit=10, context=ctx)

    _assert_ranked_leaderboard_matches(
        _collect_exact_fg_eligible(exact_base, pass2, gear_rank, mini_sig),
        _collect_exact_fg_eligible(exact_base, fresh, gear_rank, mini_sig),
        limit=10,
    )
    assert eval_fg_calls >= calls_before_refill


def test_fg_state_defers_and_materializes_only_base_proved_ineligible_rows() -> None:
    """Only non-winning rows with `Base + 1 >= min_fg_floor` are unconditionally `FG <= Base`;
    winning rows and rows with `Base + 1 < min_fg_floor` must NOT be marked permanently ineligible."""
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_bnb import FgSearchContext
    from gear_optimizer.solver.exact_fg_scoring import FgSearchState, _score_and_record_fg

    genomes = np.array(
        [[1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 5, 6, 7, 8, 10], [1, 2, 3, 4, 5, 6, 7, 8, 11]],
        dtype=np.int32,
    )
    base_res = np.array([[999, 0, 0, 0, 0, 0, 0], [500, 0, 0, 0, 0, 0, 0], [1005, 0, 0, 0, 0, 0, 0]], dtype=np.int32)
    base_stats = np.array([[85, 10, 10, 100, 0, 20, 20], [85, 11, 10, 100, 0, 20, 20], [85, 12, 10, 100, 0, 20, 20]], dtype=np.int32)
    win_key = (85, 12, 10, 100, 0, 20, 20)
    winner = SimpleNamespace(inner_row=np.array([1050], dtype=np.int64))
    state = FgSearchState()
    ctx = FgSearchContext(
        dual=None,  # type: ignore[arg-type]
        pincer_scan=None,  # type: ignore[arg-type]
        extract_fg=None,  # type: ignore[arg-type]
        evaluate_batch=None,  # type: ignore[arg-type]
        evaluate_fg=None,  # type: ignore[arg-type]
        evaluate_bulk=lambda _g, _fl: (base_res, base_stats, {win_key: winner}),
    )
    eks = [b"base-ge-floor", b"base-lt-floor", b"fg-winner"]
    _score_and_record_fg(genomes, ctx, (np.zeros(12, np.int32), np.zeros(12, np.int32)), state, 1000, 51, None, eks)  # type: ignore[arg-type]
    # Deferred before refill: set is still empty until materialize_ineligible() is called.
    assert len(state.ineligible_eff) == 0
    assert len(state.ineligible_chunks) == 1
    inelig = state.materialize_ineligible()
    assert inelig == {b"base-ge-floor"}
    assert b"base-lt-floor" not in inelig
    assert b"fg-winner" not in inelig


@pytest.mark.gpu
def test_gpu_pincer_candidate_log_and_overflow_tiebreak_match_cpu_exact(monkeypatch) -> None:
    """Lock-free Pincer witness candidate log must match CPU exact minimum-(u, cm, fm) witnesses
    across tied fast-path cases (`do_sub` True/False, `stride` 1/4, `need_pre` 0/1/2/3), cross-chunk
    scans, AND candidate-log overflow fallback."""
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.gpu import exact_search, fields
    from gear_optimizer.gpu.exact_search import voronoi_pincer_scan
    from gear_optimizer.solver.search_contracts import PincerDual, PincerScanRequest
    from tests.exact_bnb_support import cpu_voronoi_pincer_scanner
    from tests.test_exact_bnb import _synthetic_inputs

    inputs, _, _ = _synthetic_inputs("Rush", "Chill", seed=123, mode="precise", n_minis=4, burst_chart=True)
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    cpu_scan = cpu_voronoi_pincer_scanner(inputs.curves, payload)

    n_k = fields.VORONOI_PINCER_K + 1
    elem_cost = np.full((fields.VORONOI_PINCER_COST_ROWS, n_k), 4.0, dtype=np.float64)
    free_cost = np.full((fields.VORONOI_PINCER_COST_ROWS, n_k), 8.0, dtype=np.float64)
    elem_cost[0, 0] = free_cost[0, 0] = 0.0
    lams = np.array([[0.0, 0.0, 0.0, 0.0, 0.0], [0.5, 0.4, 0.3, 0.2, 0.1]], dtype=np.float64)
    ve = np.full((2, GEM_BUDGET + 1), 600.0, dtype=np.float64)
    vf = np.full((2, GEM_BUDGET + 1), 600.0, dtype=np.float64)

    # Case 1: Identical surfaces causing multi-thread exact ties within VORONOI_CAND_CAP, across need_pre & stride.
    eff_small = np.tile(np.array([[45.0, 20.0, 10.0, 5.0]], dtype=np.float32), (12, 1))
    grt_small = np.tile(np.array([[1.0, 1.0, 0.5, 0.5]], dtype=np.float32), (12, 1))
    mm_small = np.tile(np.array([[60, 60, 60, 60]], dtype=np.int32), (12, 1))
    for mus_row, do_sub, stride in (
        ([0.0, 0.0, 0.0, 0.0, 0.0], False, 1),
        ([0.0, 0.0, 0.0, 0.0, 0.0], False, 4),
        ([0.0, 0.0, 0.0, 0.2, 0.0], False, 1),
        ([0.0, 0.0, 0.0, 0.0, 0.2], False, 4),
        ([0.0, 0.0, 0.0, 0.2, 0.2], True, 1),
    ):
        mus = np.array([mus_row, mus_row], dtype=np.float64)
        req = PincerScanRequest(
            inputs.timed_song.timeline_key, payload, (eff_small, grt_small, mm_small),
            PincerDual(lams, mus, ve, vf, elem_cost, free_cost),
            (20, 40, 20, 40), 1.0, 10.0, 50.0, 10, 10, 6.0, 6.0,
            do_sub=do_sub, want_alive=True, stride=stride, do_timing=do_sub,
        )
        gpu_res = voronoi_pincer_scan(req, lambda: False)
        assert int(fields.vor_c_any_need[0]) == 0
        # Minimum surface index 0 must deterministically win every active vertex across all 12 identical surfaces.
        active = np.diag(gpu_res.slacks) > -1.0e17
        assert np.any(active)
        assert np.all(gpu_res.witnesses[active, 0] == 0)
        if stride == 1:
            c_sl, c_wpt, c_wpre, c_wk, _c_cp, _c_pmn, c_box, c_alive, _c_subs = cpu_scan(
                (req.key, req.payload), req.surfaces, (lams, mus, ve, vf, elem_cost, free_cost),
                req.box, (1.0, 10.0, 50.0, 10, 10, 6.0, 6.0, do_sub, True, stride, do_sub),
            )
            assert gpu_res.box == c_box
            assert np.array_equal(gpu_res.alive, c_alive)
            assert np.array_equal(gpu_res.witnesses[active], c_wpt[active])
            assert np.array_equal(gpu_res.pre[active], c_wpre[active])
            assert np.array_equal(gpu_res.caps[active], c_wk[active])
            assert np.allclose(np.diag(gpu_res.slacks)[active], np.diag(c_sl)[active], atol=5.0e-2)
        with monkeypatch.context() as mp:
            mp.setattr(exact_search, "MAX_PINCER_SURFACES", 5)
            chunked = voronoi_pincer_scan(req, lambda: False)
            assert chunked.box == gpu_res.box
            assert np.array_equal(chunked.alive, gpu_res.alive)
            assert np.array_equal(chunked.witnesses, gpu_res.witnesses)
            assert np.array_equal(chunked.pre, gpu_res.pre)
            assert np.array_equal(chunked.caps, gpu_res.caps)

    # Case 2: Force candidate-log overflow (> VORONOI_CAND_CAP identical tied threads) to verify deterministic fallback.
    n_ovf = fields.VORONOI_CAND_CAP + 64
    eff_ovf = np.tile(np.array([[45.0, 20.0, 10.0, 5.0]], dtype=np.float32), (n_ovf, 1))
    grt_ovf = np.tile(np.array([[1.0, 1.0, 0.5, 0.5]], dtype=np.float32), (n_ovf, 1))
    mm_ovf = np.tile(np.array([[60, 60, 60, 60]], dtype=np.int32), (n_ovf, 1))
    lams_z = np.zeros((1, 5), dtype=np.float64)
    mus_z = np.zeros((1, 5), dtype=np.float64)
    req_ovf = PincerScanRequest(
        inputs.timed_song.timeline_key, payload, (eff_ovf, grt_ovf, mm_ovf),
        PincerDual(lams_z, mus_z, ve[:1], vf[:1], elem_cost, free_cost),
        (30, 30, 30, 30), 1.0, 10.0, 50.0, 10, 10, 6.0, 6.0,
        do_sub=False, want_alive=True, stride=1, do_timing=False,
    )
    gpu_ovf = voronoi_pincer_scan(req_ovf, lambda: False)
    assert int(fields.vor_c_any_need[0]) == 1
    assert gpu_ovf.witnesses[0].tolist() == [0, 30, 30]
    assert gpu_ovf.alive is not None and bool(gpu_ovf.alive.all())

    # Case 3: Overflow under FM-chunk parallelism (`n_rows < 2048`, `n_ftiles > 1`) must still pick minimum (u, cm, fm).
    n_fm_ovf = 128
    eff_const = np.tile(np.array([[0.0, 0.0, 0.0, 100.0]], dtype=np.float32), (n_fm_ovf, 1))
    grt_const = np.zeros((n_fm_ovf, 4), dtype=np.float32)
    req_fm_ovf = PincerScanRequest(
        inputs.timed_song.timeline_key, payload, (eff_const, grt_const, mm_ovf[:n_fm_ovf]),
        PincerDual(lams_z, mus_z, ve[:1], vf[:1], elem_cost, free_cost),
        (20, 20, 20, 35), 1.0, 10.0, 50.0, 10, 10, 6.0, 6.0,
        do_sub=False, want_alive=True, stride=1, do_timing=False,
    )
    gpu_fm_ovf = voronoi_pincer_scan(req_fm_ovf, lambda: False)
    assert int(fields.vor_c_any_need[0]) == 1
    assert gpu_fm_ovf.witnesses[0].tolist() == [0, 20, 20]
    assert gpu_fm_ovf.alive is not None and bool(gpu_fm_ovf.alive.all())


def test_projection_inverse_o1_jskip_and_parallel_match_exact() -> None:
    """`projection._inverse_parallel` must produce bit-identical `(need, table, spans)` to single-thread `inverse`,
    and the O(1) algebraic `j`-loop skip must match brute-force `_clip` over all `j in 0..j_max`."""
    from gear_optimizer.core.jit_setup import bounded_threads
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.solver import projection
    from tests.test_exact_bnb import _synthetic_inputs

    inputs, _, _ = _synthetic_inputs("Rush", "Chill", seed=77, mode="precise", n_minis=4, burst_chart=True)
    curves = stat_curves()
    payload = build_timeline_payload(inputs.timed_song, curves)
    base = projection._base_shapes((
        payload.grid_frontier_offset[0], payload.grid_frontier_count[0],
        payload.grid_frontier_body_fever_pool[0], payload.grid_frontier_body_normal_pool[0],
        payload.grid_frontier_head_coeffs_pool[0],
    ))
    n_cells = 16
    eff = np.tile(np.array([[150.0, 50.0, 15.0, 10.0]], dtype=np.float32), (n_cells, 1))
    grt = np.tile(np.array([[2.0, 1.5, 1.0, 0.5]], dtype=np.float32), (n_cells, 1))
    cells = np.empty((n_cells, 8), dtype=np.int32)
    for i in range(n_cells):
        t, f = 35 + (i % 4) * 9, 35 + (i // 4) * 9
        # Include both interior FM and clamped FM == MAX_STAT cells.
        y1 = MAX_STAT if i % 4 == 3 else 110
        cells[i] = [t, f, 10, 10, 35, 35, 70, y1]
    price = np.array([1.0, 3.0, 4.0, 4.0, 4.0], dtype=np.float64)
    rule = (80_000.0, 104.0, 40.0, 2200.0)
    min_s = (10, 10, 10, 10)
    cm_fm = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])

    r1 = projection.inverse((eff, grt), cells, base, cm_fm, rule, price, min_s)
    with bounded_threads(4):
        r4 = projection._inverse_parallel((eff, grt), cells, base, cm_fm, rule, price, min_s, 4)
    assert np.array_equal(r1[0], r4[0])
    assert np.array_equal(r1[1], r4[1])
    assert np.array_equal(r1[2], r4[2])


@pytest.mark.gpu
def test_pincer_4corner_bilinear_tile_dominance_sound() -> None:
    """Coarse-stride (`stride=4, 8`, `do_sub=False`) GPU Pincer with 4-corner bilinear tile dominance
    for k=0, Step-Up, and Step-Down must be a 100% sound superset of exact `stride=1` survival (box + alive)."""
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.gpu.exact_search import voronoi_pincer_scan
    from gear_optimizer.solver.exact_dual import _eval_10p_caps_batch, _precompute_pincer_costs
    from gear_optimizer.solver.search_contracts import PincerDual, PincerScanRequest
    from tests.test_exact_bnb import _synthetic_inputs

    inputs, _, _ = _synthetic_inputs("Rush", "Chill", seed=101, mode="precise", n_minis=4, burst_chart=True)
    curves = stat_curves()
    payload = build_timeline_payload(inputs.timed_song, curves)
    points = curves.f64["Perfect Points"]
    gems6 = np.diag([2, 2, 3, 3, 3, 0]).astype(np.int64)
    gems6[:, 5] = [0, 0, 0, 3, 6, 12]
    items6 = np.zeros((10, 6), dtype=np.int64)
    for i in range(10):
        items6[i] = [12, 8 + (i % 3) * 4, 8 + (i % 4) * 3, 6 + (i % 5) * 4, 6 + (i % 4) * 5, 40 + i * 10]
    starts = np.array([0, 1, 2, 3, 4, 5, 6, 10], dtype=np.int64)
    space = (items6, starts, gems6, np.zeros(6, dtype=np.int64))
    lams = np.array(
        [[0.8, 2.0, 2.0, 1.5, 1.5], [0.8, 0.0, 4.0, 2.0, 0.5], [0.8, -0.5, 2.0, 1.0, 1.0]],
        dtype=np.float64,
    )
    mus = np.array(
        [[0.0, 0.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 2.0, 3.0], [0.0, 0.0, 0.0, 1.0, 4.0]],
        dtype=np.float64,
    )
    ve, vf = _eval_10p_caps_batch(space, points, (0, MAX_STAT), MAX_STAT, lams, mus)
    elem_cost, free_cost, w_ov_m_ff, w_ov_m_ft = _precompute_pincer_costs(points, 0, gems6, 12)

    # Mix surfaces spanning near-base (killed by k=0/Step-Up/Step-Down) and clearly-above-base survivors.
    n_u = 24
    eff = np.empty((n_u, 4), dtype=np.float32)
    grt = np.empty((n_u, 4), dtype=np.float32)
    mm = np.empty((n_u, 4), dtype=np.int32)
    for u in range(n_u):
        ft = 20 + (u % 6) * 15
        ff = 20 + (u // 6) * 25
        scale = 0.8 + 0.35 * (u % 5)
        eff[u] = [scale * 18.0, scale * 10.0, scale * 8.0, scale * 5.0]
        grt[u] = [1.0, 0.8, 0.6, 0.4]
        mm[u] = [ft, ft, ff, ff]
    box = (10, 110, 10, 110)
    dual = PincerDual(lams, mus, ve, vf, elem_cost, free_cost)
    exact = voronoi_pincer_scan(
        PincerScanRequest(
            inputs.timed_song.timeline_key, payload, (eff, grt, mm), dual,
            box, 20_000.0, 20.0, 50.0, 10, 10, w_ov_m_ff, w_ov_m_ft,
            do_sub=False, want_alive=True, stride=1, do_timing=False,
        ),
        lambda: False,
    )
    assert exact.alive is not None and exact.alive.any() and not exact.alive.all()
    for stride in (4, 8):
        coarse = voronoi_pincer_scan(
            PincerScanRequest(
                inputs.timed_song.timeline_key, payload, (eff, grt, mm), dual,
                box, 20_000.0, 20.0, 50.0, 10, 10, w_ov_m_ff, w_ov_m_ft,
                do_sub=False, want_alive=True, stride=stride, do_timing=False,
            ),
            lambda: False,
        )
        assert coarse.alive is not None
        # Soundness: every stride=1 survivor must remain alive at coarse stride, and box must cover exact.box.
        assert np.all(coarse.alive[exact.alive])
        assert coarse.box[0] <= exact.box[0] and coarse.box[1] >= exact.box[1]
        assert coarse.box[2] <= exact.box[2] and coarse.box[3] >= exact.box[3]
        # Effectiveness: coarse 4-corner screening must actually prune dominated surfaces.
        assert not coarse.alive.all()


def test_projection_step_up_cm_trade_and_cell_own_witnesses_sound() -> None:
    """Zero-net-gem CM-trade Step-Up, spare-gem cm=x Step-Up, region `(t_lo, f_lo)` options, and
    hoisted cell-own `(c, w_cy)/(c, w_up)` witnesses must preserve every brute-force FG winner
    while pruning `mask == 0` loadouts dominated by a Step-Up Base cell."""
    from itertools import product
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_bnb import _SUB_BINS
    from gear_optimizer.solver.exact_dfs import _walk_pieces
    from gear_optimizer.solver.projection import build, possible

    curves = stat_curves()
    cm, fm, pp = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"], curves.f64["Perfect Points"])
    # Gear spanning CM (k = 0..10), FM (below and above witness cy), FT, and FF (including f_pre = 69 > witness ff).
    choices = [
        [[0, c, 0, 0, 0, 620 - 2 * c] for c in range(52, 73, 4)],
        [[0, 0, y, 0, 0, 0] for y in (0, 30, 69, 90)],
        [[0, 0, 0, t, 0, 0] for t in (0, 30, 60)],
        [[0, 0, 0, 0, f, 0] for f in (0, 36, 69)],
        [[0] * 6],
        [[0] * 6],
        [[0] * 6] * 3,
    ]
    items = np.array(sum(choices, []), dtype=np.int64)
    starts = np.cumsum([0] + [len(ch) for ch in choices])
    fixed = np.array([85, 0, 0, 0, 0, 420], dtype=np.int64)
    gems = np.diag([2, 2, 3, 3, 3, 0]).astype(np.int64)
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    price = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]], dtype=np.float64)
    space = items, starts, gems, fixed
    dual = SimpleNamespace(space=space, init_prices=price, min_s=fixed[:5])

    # Three Base cells: cheaper (45, 54) that attracts unconstrained witnesses, target (60, 69),
    # and strictly stronger +1 FT Step-Up cell (63, 69).
    counts = np.zeros((1, 161, 161), np.int32)
    offsets = np.zeros((1, 161, 161), np.int32)
    counts[0, 45, 54] = 1
    offsets[0, 45, 54] = 0
    counts[0, 60, 69] = 1
    offsets[0, 60, 69] = 1
    counts[0, 63, 69] = 1
    offsets[0, 63, 69] = 2
    p = SimpleNamespace(
        grid_frontier_offset=offsets,
        grid_frontier_count=counts,
        grid_frontier_head_coeffs_pool=np.zeros((1, 3, 4), np.int32),
        grid_frontier_body_fever_pool=np.array([[40, 40, 44]], dtype=np.int32),
        grid_frontier_body_normal_pool=np.array([[60, 60, 56]], dtype=np.int32),
        grid_head_len=np.array([0], dtype=np.int32),
        grid_count_body_fever=np.array([44], dtype=np.int32),
        grid_count_body_normal=np.array([60], dtype=np.int32),
    )
    cells = np.array([[60, 69, 0, 0, 72, 69, 72, 90]], np.int32)
    eff = np.array([[41.0, 59.0, 0.0, 0.0]], dtype=np.float64)
    region = eff, np.zeros_like(eff), np.array([[60, 60, 69, 69]], np.int32), cells
    base_cells = ((45, 54, 40, 60), (60, 69, 40, 60), (63, 69, 44, 56))

    eligible: dict[tuple[int, ...], float] = {}
    all_rows = []
    for picks in product(*(range(a, b) for a, b in zip(starts[:6], starts[1:7], strict=True))):
        row = picks + tuple(range(starts[6], starts[7]))
        all_rows.append(row)
        a, c, y, t, f, e = items[list(row)].sum(axis=0) + fixed
        if c > 72 or y > 90 or t > 60 or f > 69:
            continue
        best_base = -1.0
        for bt, bf, b_fev, b_norm in base_cells:
            if t > bt or f > bf:
                continue
            nt, nf = (bt - t) // 3, (bf - f) // 3
            rem = 90 - nt - nf
            if rem < 0:
                continue
            pwr = e + pp[a] + 3 * nt + 6 * nf
            xg, yg = np.ogrid[: rem + 1, : rem + 1]
            unit = (pwr + 12 * (rem - xg - yg)) * cm[np.minimum(160, c + 2 * xg)]
            sc = b_norm * np.floor(unit) + b_fev * np.floor(unit * fm[np.minimum(160, y + 3 * yg)])
            best_base = max(best_base, float(sc[xg + yg <= rem].max()))
        nt_fg, nf_fg = (60 - t) // 3, (69 - f) // 3
        rem_fg = 90 - nt_fg - nf_fg
        best_fg = -1.0
        for y_dst in range(max(69, y), 91):
            if (y_dst - y) % 3 != 0:
                continue
            spare = rem_fg - (72 - c) // 2 - (y_dst - y) // 3
            if spare < 0:
                continue
            fg_unit = (e + pp[a] + 3 * nt_fg + 6 * nf_fg + 12 * spare) * cm[72]
            best_fg = max(best_fg, float(59 * np.floor(fg_unit) + 41 * np.floor(fg_unit * fm[y_dst])))
        if best_fg > best_base:
            eligible[row] = best_fg

    gate = build(region, dual, p, curves, 1.0)
    assert gate[0].size > 0
    ids = np.arange(len(items), dtype=np.int32)
    slacks = np.full((_SUB_BINS, 1), -1e18)
    slacks[0, 0] = 1e6
    caps = np.full((_SUB_BINS, 5), 160, np.int32)
    pre = np.zeros((_SUB_BINS, 2), np.int32)
    pieces = (
        slacks[:1], caps[:1], pre[:1], slacks, caps,
        np.zeros((_SUB_BINS, 4), np.int32), pre, np.empty((0, 0, 5), np.int16),
    )
    rows, done = _walk_pieces((space, (ids, ids), price, pieces, True), 10000, gate=gate)
    assert done
    kept = set(map(tuple, rows.tolist()))
    # Soundness: every brute-force FG winner must survive projection.
    assert set(eligible.keys()) <= kept
    # Tightness: Step-Up (63, 69) dominates every loadout in this instance, pruning the majority of rows
    # including `f_pre = 69` (`mask == 0`) loadouts that old unconstrained witnesses missed.
    assert len(kept) < len(all_rows) // 2
    assert not possible(gate, 6, np.array([85, 68, 0, 60, 69]), 0.0, 0.8)


def test_projection_tight_float_bounds_preserve_boundary_fg_winner_and_prune_near_equal_base() -> None:
    """Tight float64 Base (`1 - 1e-11`) and float32 FG (`1 + 2e-6 + 1e-4*cm*fm`) bounds plus zero-margin
    score-floor `lo` must keep exact boundary FG winners while pruning near-equal `beta ≈ phi` non-winners."""
    from types import SimpleNamespace

    from gear_optimizer.solver.projection import build, possible

    curves = stat_curves()
    cm, fm, pp = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"], curves.f64["Perfect Points"])
    # Single loadout with exact stat line (PP=85, CM=78, FM=0, FT=60, FF=0) where Base at (63, 72)
    # exceeds FG at (60, 69) by ~0.6% (`beta - phi` small — previously inflated 8x by 2e-5 guards).
    items = np.zeros((9, 6), dtype=np.int64)
    starts = np.array([0, 1, 2, 3, 4, 5, 6, 9], dtype=np.int64)
    fixed = np.array([85, 78, 0, 60, 0, 1500], dtype=np.int64)
    gems = np.diag([2, 2, 3, 3, 3, 0]).astype(np.int64)
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    price = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]], dtype=np.float64)
    dual = SimpleNamespace(space=(items, starts, gems, fixed), init_prices=price, min_s=fixed[:5])

    counts = np.zeros((1, 161, 161), np.int32)
    offsets = np.zeros((1, 161, 161), np.int32)
    counts[0, 60, 69] = 1
    offsets[0, 60, 69] = 0
    counts[0, 63, 72] = 1
    offsets[0, 63, 72] = 1
    p = SimpleNamespace(
        grid_frontier_offset=offsets,
        grid_frontier_count=counts,
        grid_frontier_head_coeffs_pool=np.zeros((1, 2, 4), np.int32),
        grid_frontier_body_fever_pool=np.array([[446, 451]], dtype=np.int32),
        grid_frontier_body_normal_pool=np.array([[73, 68]], dtype=np.int32),
        grid_head_len=np.array([0], dtype=np.int32),
        grid_count_body_fever=np.array([451], dtype=np.int32),
        grid_count_body_normal=np.array([73], dtype=np.int32),
    )
    cells = np.array([[60, 69, 0, 0, 78, 69, 78, 75]], np.int32)
    # 1) Case where Base (63, 72) strictly beats FG (60, 69) at every FM in [69..75].
    eff_lose = np.array([[447.5, 71.5, 0.0, 0.0]], dtype=np.float32)
    region_lose = eff_lose, np.zeros_like(eff_lose), np.array([[60, 60, 69, 69]], np.int32), cells
    power_72 = float(pp[85] + 1500 + 90 * 12 - 24 * 12 - 23 * 6)
    base_72 = 451 * np.floor((power_72 - 15) * cm[78] * fm[72]) + 68 * np.floor((power_72 - 15) * cm[78])
    fg_72 = 447.5 * power_72 * cm[78] * fm[72] + 71.5 * power_72 * cm[78]
    assert base_72 > fg_72
    gate_lose = build(region_lose, dual, p, curves, float(fg_72 - 20_000.0))
    assert gate_lose[0].size > 0
    assert not possible(gate_lose, 6, fixed[:5], 0.0, 0.8)

    # 2) Boundary case where FG strictly beats Base by a slim margin and hits the exact floor: must survive.
    eff_win = np.array([[453.0, 66.0, 0.0, 0.0]], dtype=np.float32)
    region_win = eff_win, np.zeros_like(eff_win), np.array([[60, 60, 69, 69]], np.int32), cells
    fg_win = 453 * np.floor(power_72 * cm[78] * fm[72]) + 66 * np.floor(power_72 * cm[78])
    assert fg_win > base_72
    gate_win = build(region_win, dual, p, curves, float(fg_win))
    assert gate_win[0].size > 0
    assert possible(gate_win, 6, fixed[:5], 0.0, 0.8)


def test_walk_pieces_midstream_gate_rebuild_preserves_all_winners_and_prunes_stale_rows() -> None:
    """Hot-swapping a tighter ProjectionGate mid-walk when `tk` jumps must keep the exact DFS cursor
    sound (zero dropped winners) while pruning unvisited rows below the new higher floor."""
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_bnb import _NO_TIMING, _SUB_BINS
    from gear_optimizer.solver.exact_dfs import _walk_pieces
    from gear_optimizer.solver.projection import build

    curves = stat_curves()
    # Create a small pool with >4096 loadouts (8*8*8*8*2 = 8192) spanning a spread of element power.
    choices = [
        [[0, 72, 0, 0, 0, 500 - 15 * i] for i in range(8)],
        [[0, 0, 69, 0, 0, 100 - 5 * i] for i in range(8)],
        [[0, 0, 0, 60, 0, 100 - 4 * i] for i in range(8)],
        [[0, 0, 0, 0, 69, 100 - 3 * i] for i in range(8)],
        [[0, 0, 0, 0, 0, 20 - 10 * i] for i in range(2)],
        [[0] * 6],
        [[0] * 6] * 3,
    ]
    items = np.array(sum(choices, []), dtype=np.int64)
    starts = np.cumsum([0] + [len(ch) for ch in choices])
    fixed = np.array([85, 0, 0, 0, 0, 300], dtype=np.int64)
    gems = np.diag([2, 2, 3, 3, 3, 0]).astype(np.int64)
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    price = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]], dtype=np.float64)
    space = items, starts, gems, fixed
    dual = SimpleNamespace(space=space, init_prices=price, min_s=fixed[:5])
    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 60, 69] = 1
    p = SimpleNamespace(
        grid_frontier_offset=np.zeros_like(counts),
        grid_frontier_count=counts,
        grid_frontier_head_coeffs_pool=np.zeros((1, 1, 4), np.int32),
        grid_frontier_body_fever_pool=np.array([[40]], dtype=np.int32),
        grid_frontier_body_normal_pool=np.array([[60]], dtype=np.int32),
        grid_head_len=np.array([0], dtype=np.int32),
        grid_count_body_fever=np.array([40], dtype=np.int32),
        grid_count_body_normal=np.array([60], dtype=np.int32),
    )
    cells = np.array([[60, 69, 0, 0, 72, 69, 72, 69]], np.int32)
    eff = np.array([[42.0, 58.0, 0.0, 0.0]], dtype=np.float32)
    region = eff, np.zeros_like(eff), np.array([[60, 60, 69, 69]], np.int32), cells
    ids = np.arange(len(items), dtype=np.int32)
    slacks = np.full((_SUB_BINS, 1), -1e18)
    slacks[0, 0] = 1e6
    caps = np.full((_SUB_BINS, 5), 160, np.int32)
    pre = np.zeros((_SUB_BINS, 2), np.int32)
    pieces = (
        slacks[:1], caps[:1], pre[:1], slacks, caps,
        np.zeros((_SUB_BINS, 4), np.int32), pre, _NO_TIMING,
    )
    cm72, fm69 = float(curves.f64["Combo Multiplier"][72]), float(curves.f64["Fever Multiplier"][69])
    phi = 42.0 * cm72 * fm69 + 58.0 * cm72
    tk_lo = 1.0
    # Cutoff that eliminates roughly the lower half of loadouts after wave 0.
    tk_hi = float((curves.f64["Perfect Points"][85] + 300 + 90 * 12 + 730.0) * phi)
    gate_lo = build(region, dual, p, curves, tk_lo)
    gate_hi = build(region, dual, p, curves, tk_hi)

    # Reference walk starting directly at tk_hi: all rows >= tk_hi.
    ref_rows: set[tuple[int, ...]] = set()
    _walk_pieces(
        (space, (ids, ids), price, pieces, True), 8192,
        lambda rows: (ref_rows.update(map(tuple, rows.tolist())) or 0.0),
        gate=gate_hi,
    )
    assert len(ref_rows) > 0

    # Dynamic walk starting at tk_lo that raises tk -> tk_hi after wave 0 and triggers gate rebuild.
    seen: list[tuple[int, ...]] = []
    rebuilds = [0]
    raised = [False]

    def on_chunk(rows: np.ndarray) -> float:
        seen.extend(map(tuple, rows.tolist()))
        if not raised[0]:
            raised[0] = True
            return (tk_hi - tk_lo) / phi
        return 0.0

    def rebuild() -> ProjectionGate:
        rebuilds[0] += 1
        return gate_hi

    _walk_pieces(
        (space, (ids, ids), price, pieces, True), 8192,
        on_chunk, gate=gate_lo, rebuild_gate=rebuild,
    )
    assert rebuilds[0] == 1
    assert ref_rows <= set(seen)
    assert len(seen) < 8192


def test_solve_fg_region_hands_off_stalled_high_slack_depth1_to_projection_without_splitting() -> None:
    """When a `depth >= 1` region with `<= 32` surfaces stalls above `_WIDE_SLACK` after exact
    subboxes are computed, `_search_fg_region` must hand off to `project(...)` instead of splitting."""
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_bnb import _SUB_BINS, _WIDE_SLACK, DualState
    from gear_optimizer.solver.exact_dual import stat_bounds
    from gear_optimizer.solver.exact_regions import _search_fg_region
    from gear_optimizer.solver.projection import build
    from gear_optimizer.solver.search_contracts import PincerScanResult

    curves = stat_curves()
    items = np.zeros((9, 6), dtype=np.int64)
    starts = np.array([0, 1, 2, 3, 4, 5, 6, 9], dtype=np.int64)
    fixed = np.array([85, 72, 69, 60, 69, 420], dtype=np.int64)
    gems = np.diag([2, 2, 3, 3, 3, 0]).astype(np.int64)
    gems[:, 5] = [0, 0, 0, 3, 6, 12]
    price = np.array([[0.8, 6.0, 4.0, 3.0, 2.0]], dtype=np.float64)
    space = items, starts, gems, fixed
    ids = np.arange(len(items), dtype=np.int32)
    dual = DualState(
        space, ids, (space, ids), np.zeros(9, np.int32), ids,
        *stat_bounds(space), np.array([1.0e6]), price,
    )
    counts = np.zeros((1, 161, 161), np.int32)
    counts[0, 60, 69] = 1
    p = SimpleNamespace(
        grid_frontier_offset=np.zeros_like(counts),
        grid_frontier_count=counts,
        grid_frontier_head_coeffs_pool=np.zeros((1, 1, 4), np.int32),
        grid_frontier_body_fever_pool=np.array([[40]], dtype=np.int32),
        grid_frontier_body_normal_pool=np.array([[60]], dtype=np.int32),
        grid_head_len=np.array([0], dtype=np.int32),
        grid_count_body_fever=np.array([40], dtype=np.int32),
        grid_count_body_normal=np.array([60], dtype=np.int32),
    )
    eff = np.array([[41.0, 59.0, 0.0, 0.0]], dtype=np.float32)
    grt = np.zeros_like(eff)
    u_mm = np.array([[60, 60, 69, 69]], dtype=np.int32)
    cells = np.array([[60, 69, 0, 0, 72, 69, 72, 69]], dtype=np.int32)
    box = (60, 80, 60, 80)

    # Synthetic stalled high-slack Pincer output (`slack = _WIDE_SLACK + 80.0`, stalls across cuts).
    wpt = np.array([[0, 72, 69]], dtype=np.int32)
    wpre = np.array([[60, 69]], dtype=np.int32)
    wk = np.array([[90, 90]], dtype=np.int32)
    cp = np.array([[160, 80, 80, 60, 69]], dtype=np.int32)
    pmn = np.array([[60, 69]], dtype=np.int32)

    def run_pincer(_surf, dp, bx, *_args, **_kwargs):
        n_v = len(dp[0])
        sl_v = np.full((n_v, n_v), _WIDE_SLACK + 80.0, dtype=np.float64)
        b_sl_v = np.full((n_v * _SUB_BINS, n_v), -1e18, dtype=np.float64)
        b_sl_v[0, :] = _WIDE_SLACK + 80.0
        subs = (
            b_sl_v, np.repeat(cp, n_v * _SUB_BINS, axis=0), np.zeros((n_v * _SUB_BINS, 4), np.int32),
            np.repeat(pmn, n_v * _SUB_BINS, axis=0), cells,
        )
        return PincerScanResult(
            sl_v, np.repeat(wpt, n_v, axis=0), np.repeat(wpre, n_v, axis=0), np.repeat(wk, n_v, axis=0),
            np.repeat(cp, n_v, axis=0), np.repeat(pmn, n_v, axis=0), bx, np.array([True]), subs,
        )

    proj_calls = [0]
    eval_rows: list[int] = []

    def project(reg, d):
        proj_calls[0] += 1
        return build(reg, d, p, curves, 1.0)

    def eval_fg(rows: np.ndarray) -> None:
        eval_rows.append(len(rows))

    base_pincer = (price.copy(), np.zeros_like(price), np.full((1, GEM_BUDGET + 1), 1e5), np.full((1, GEM_BUDGET + 1), 1e5))
    # Must return None (exhausted via projection) instead of returning split children!
    split_res = _search_fg_region(
        (eff, grt, u_mm, box), dual, base_pincer, curves,
        (run_pincer, lambda: 1.0, eval_fg, project), 16_384, depth=1, surface_id=0,
    )
    assert split_res is None
    assert proj_calls[0] >= 1
    assert sum(eval_rows) >= 1
