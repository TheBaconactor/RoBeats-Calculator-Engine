"""The bounded rerank must match a stable full sort, including ties at the cutoff."""

import numpy as np

from gear_optimizer.reverse.ranking import select_lines


def test_shortlist_matches_full_sort_when_late_lines_overtake_the_prefix():
    rng = np.random.default_rng(20261106)
    for n in (0, 1, 511, 512, 513, 1024, 8192):
        for count in (0, 1, 37, 1024):
            costs = np.sort(rng.integers(0, 12, n)).astype(float)
            changed = np.sort(rng.choice(n, min(n, count), replace=False))
            updates = rng.integers(-2, 16, len(changed)).astype(float)
            for penalty in (0.0, 50.0):
                full = costs + penalty
                full[changed] = updates
                order = np.argsort(full, kind="stable")[:512]
                indices, prices = select_lines(costs, changed, updates, penalty, 512)
                np.testing.assert_array_equal(indices, order, strict=True)
                np.testing.assert_array_equal(prices, full[order], strict=True)


def test_tied_boundary_keeps_original_line_order():
    costs = np.ones(1000)
    indices, prices = select_lines(costs, np.array([0, 800, 999]), np.array([2.0, 1.0, 0.0]), 0.0, 4)
    assert indices.tolist() == [999, 1, 2, 3]
    assert prices.tolist() == [0.0, 1.0, 1.0, 1.0]
