"""Reverse line compression must preserve the scan prefix and the order of tied supports."""

from itertools import combinations

import numpy as np
import pytest

from gear_optimizer.reverse.greats import HEAD_LISTED, casual_classes, cell_lines, group_lines
from gear_optimizer.rules import MAX_STAT


@pytest.mark.parametrize("budget", [0, 1, 2, 3, 4, 5, 6, 7, 11, 12, 13])
@pytest.mark.parametrize("walks", [[0, 1], [0, 2]])
def test_grouped_lines_charge_each_hit_in_row_order(walks, budget):
    # Three different explanations share a surface. Banded walks can repeat a cell.
    rows = np.array([[0, 3, 4, 50, i, 100 + i, -1, 0] for i in range(3)], dtype=np.int32)
    cells = np.array([0, 1, 0, 1], dtype=np.int32)
    grid = np.array([walks]), np.array([0, 2, 4]), cells
    ceiling = np.array([100.]), np.zeros((1, 5))
    keys, refs, count, complete = cell_lines(rows, -1, np.zeros(1), grid, ceiling, budget)
    expected = [(cell, r) for r in range(len(rows)) for cell in cells[:2 * walks[1]]]
    assert count == min(budget, len(expected))
    assert complete == (budget >= len(expected))
    if walks[1] == 1:
        assert len(keys) <= 2
    tables = np.array([0, 1]), np.array([0]), 20, 10, np.zeros(31)
    targets, plays, ids, spans = group_lines(
        keys, refs, np.argsort(keys, kind="stable"), rows, np.empty((0, 9), dtype=np.int64), tables, count,
    )
    assert ids.dtype == spans.dtype == targets.dtype == np.int32
    assert targets[:, 4].tolist() == list(range(min(2, budget)))
    assert plays.tolist() == targets[:, 4].tolist()
    for target, (first, stop) in zip(targets, spans):
        cell = target[3] * (MAX_STAT + 1) + target[4]
        assert ids[first:stop].tolist() == [r for c, r in expected[:budget] if c == cell]


def test_head_losses_preserve_note_order_across_fever_boundaries():
    losses = np.array([100, 200, 51, 99, 51, 300, 100, 98])
    for n in (1, 2, 3):
        for low, high in [(100, 100), (150, 202), (200, 350), (0, 900)]:
            expected = [notes for notes in combinations(range(len(losses)), n)
                        if low <= sum(losses[i] for i in notes) <= high]
            rows = casual_classes((1000 - high, 1000 - low), [(1000, losses)] * 2, n, HEAD_LISTED)
            assert sorted(map(tuple, rows[rows[:, 0] == n, 4:4 + n])) == expected
