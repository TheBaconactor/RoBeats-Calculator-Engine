"""Precise Fever endpoints for taps and held tails at zero timing stats."""

import numpy as np
import pytest

from gear_optimizer.domain.timing_envelope import judgment_windows_ms, precise_envelopes
from tests.fever_extent_oracle import exhaustive_extent, hit_windows
from tests.fg_response_frontier_oracles import edge_end_oracle
from tools.verify.game_sim import _JUDGE_EDGES_TAP, _JUDGE_EDGES_TAIL, _judge_with_edges


def _extent(times, activation, duration, candidates, floors):
    end, _, _ = edge_end_oracle(
        n=len(times), a=activation, activation_great=False,
        real_fever_time=duration / 1000, use_forced_great_timing=False,
        timestamps=times, perfect_candidate_timestamps=candidates,
        great_candidate_timestamps=candidates, perfect_floor_timestamps=floors,
    )
    return end - activation


@pytest.mark.parametrize("chart, types, a, duration, expected", [
    ([0, 300, 600, 1330, 1600], [1] * 5, 1, 1000, 3),
    ([0, 100, 1230, 1260, 1600], [1] * 5, 0, 1200, 3),
    ([0, 50, 100, 1240, 1500], [1] * 5, 2, 1100, 2),
    # Earliest tail precedes the previous tap. Hit order still constrains both.
    ([0, 100, 200, 1250, 1255, 1500], [1, 1, 1, 1, 3, 1], 2, 1000, 3),
    ([0, 100, 200, 400, 600, 800, 1000, 1250, 1500], [1] * 9, 2, 1000, 6),
    # A tail in a chord can activate at +80 or reach back to -39 independently.
    ([0, 100, 200, 200, 1260, 1500], [1, 1, 1, 3, 1, 1], 3, 1000, 2),
    ([0, 200, 1270, 1270, 1500], [1, 1, 3, 1, 1], 1, 1000, 2),
    # Expiry itself is outside Fever. The adjacent millisecond is inside.
    ([0, 1059], [1, 1], 0, 1000, 1),
    ([0, 1058], [1, 1], 0, 1000, 2),
    ([0, 1079], [1, 3], 0, 1000, 1),
    ([0, 1078], [1, 3], 0, 1000, 2),
])
def test_precise_endpoint_matches_every_legal_millisecond(chart, types, a, duration, expected):
    low, high, _ = hit_windows(types)
    assert exhaustive_extent(chart, a, duration, low, high) == expected
    kinds = np.asarray(types, np.int16)
    actual_low, actual_high, *_ = judgment_windows_ms(kinds)
    np.testing.assert_array_equal(actual_low, low)
    np.testing.assert_array_equal(actual_high, high)

    # Construct a witness for the optimum and check each offset with the game judge.
    hits = np.asarray(chart) + low
    hits[a] = chart[a] + high[a]
    hits = np.maximum.accumulate(hits)
    for delta, kind in zip(hits - chart, types, strict=True):
        edges = _JUDGE_EDGES_TAIL if kind == 3 else _JUDGE_EDGES_TAP
        assert _judge_with_edges(delta, edges) == "perfect"
    assert np.count_nonzero(hits[a:] < hits[a] + duration) == expected

    times = np.asarray(chart, np.float32) / 1000
    env = precise_envelopes(times, kinds)
    np.testing.assert_allclose(env.perfect_floor * 1000, np.maximum.accumulate(chart + low), atol=0.001)
    assert _extent(times, a, duration, env.perfect_candidates, env.perfect_floor) == expected
    chart_only = _extent(times, a, duration, env.perfect_candidates, times)
    cutoff = chart[a] + high[a] + duration
    assert chart_only == np.count_nonzero(np.asarray(chart[a:]) < cutoff) <= expected
    if len(set(chart)) < len(chart):
        # Intersecting chord windows would cap the tail at the tap's edges.
        collapsed = precise_envelopes(times, np.ones_like(kinds))
        assert _extent(times, a, duration, collapsed.perfect_candidates, collapsed.perfect_floor) == expected - 1
