"""Early-Great reach and preservation of score across frontier reduction."""

import random
from math import floor

import numpy as np

from gear_optimizer.domain.timing_envelope import judgment_windows_ms, precise_envelopes
from gear_optimizer.frontier.producer_cone import reduce_touched_body_pairs
from tests.fever_extent_oracle import exhaustive_extent, hit_windows
from tools.verify.game_sim import _JUDGE_EDGES_TAP, _JUDGE_EDGES_TAIL, _judge_with_edges
from tools.verify.verify_fg_game_oracle import score_from_game_source


def _floor_extent(chart, a, duration, low, high):
    floor_ms = np.maximum.accumulate(chart + low)
    cutoff = chart[a] + high[a] + duration
    return int(np.searchsorted(floor_ms, cutoff, side="left")) - a


_CHART_MS = [0, 100, 200, 400, 600, 800, 1000, 1290, 1600]
_ACTIVATION = 2
_RFT_MS = 1000

_VALIDATION_CASES = [
    # (chart_ms, note_types, activation_idx, rft_ms)
    ([0, 300, 600, 1310, 1700], [1, 1, 1, 1, 1], 1, 1000),
    ([0, 100, 1280, 1330, 1700], [1, 1, 1, 1, 1], 0, 1200),
    ([0, 50, 100, 1300, 1700], [1, 1, 1, 1, 1], 2, 1100),
    # Held tail (idx 4) reaches -189 early; sits earlier-effective than idx 3 -> the raw
    # great floor dips and only the prefix-max keeps searchsorted exact.
    ([0, 100, 200, 1300, 1305, 1700], [1, 1, 1, 1, 3, 1], 2, 1000),
]


def test_great_floor_matches_every_legal_millisecond():
    for chart, types, a, duration in _VALIDATION_CASES + [(_CHART_MS, [1] * len(_CHART_MS), _ACTIVATION, _RFT_MS)]:
        low, high, great_low = hit_windows(types)
        # A Perfect activation followed by Perfect or Great hits. Extending the
        # late edge to late Great cannot bring a later note into Fever.
        earliest = great_low.copy()
        earliest[a] = low[a]
        expected = exhaustive_extent(chart, a, duration, earliest, high)
        assert _floor_extent(chart, a, duration, great_low, high) == expected
        times = np.asarray(chart, np.float32) / 1000
        env = precise_envelopes(times, np.asarray(types, np.int16))
        cutoff = np.float32(env.perfect_candidates[a] + duration / 1000)
        assert np.searchsorted(env.great_floor, cutoff) - a == expected
        np.testing.assert_allclose(env.great_floor * 1000, np.maximum.accumulate(chart + great_low), atol=0.001)


def test_great_only_extension():
    low, high, great_low = hit_windows([1] * len(_CHART_MS))
    assert _floor_extent(_CHART_MS, _ACTIVATION, _RFT_MS, low, high) == 5
    assert _floor_extent(_CHART_MS, _ACTIVATION, _RFT_MS, great_low, high) == 6


def _legal_surface_assignment(chart_ms, a, note_types, e, e_perfect):
    perfect_lo, perfect_hi, great_lo = hit_windows(note_types)
    hits = chart_ms + perfect_lo
    hits[a] = chart_ms[a] + perfect_hi[a]
    hits[e_perfect:e] = (chart_ms + great_lo)[e_perfect:e]
    hits[e:] = (chart_ms + perfect_hi)[e:]
    return np.maximum.accumulate(hits)


def test_every_enumerated_surface_is_legal_and_correctly_judged():
    """For each e in [e_perfect, e_great]: the explicit assignment is in-window, monotonic,
    and server-order-replays to fever=[a,e) with [a,e_perfect) Perfect and [e_perfect,e)
    Great -- never an impossible/illegal hit, never a Perfect where the surface claims Great."""
    for chart, types, a, rft in _VALIDATION_CASES + [(_CHART_MS, [1] * len(_CHART_MS), _ACTIVATION, _RFT_MS)]:
        perfect_lo, perfect_hi, great_lo = hit_windows(types)
        e_perfect = _floor_extent(chart, a, rft, perfect_lo, perfect_hi) + a
        e_great = _floor_extent(chart, a, rft, great_lo, perfect_hi) + a
        for e in range(e_perfect, e_great + 1):
            ev = _legal_surface_assignment(chart, a, types, e, e_perfect)
            # (a) monotonic event order (a legal, playable hit sequence).
            assert all(ev[i] >= ev[i - 1] for i in range(1, len(chart))), (chart, e, ev)
            # (b) server-order fever replay: contiguous prefix [a, replay_e).
            cutoff = ev[a] + rft
            replay_e = a
            for i in range(a, len(chart)):
                if ev[i] < cutoff:
                    replay_e = i + 1
                else:
                    break
            assert replay_e == e, ("fever extent mismatch", chart, e, replay_e)
            # (c) judgments: activation + [a,e_perfect) Perfect; [e_perfect,e) Great; all in-window.
            for i in range(a, e):
                edges = _JUDGE_EDGES_TAIL if types[i] == 3 else _JUDGE_EDGES_TAP
                judged = _judge_with_edges(ev[i] - chart[i], edges)
                expected = "perfect" if i < e_perfect else "great"
                assert judged == expected, ("wrong judgment", chart, i, e, judged, expected)


def test_perfect_extension_notes_are_not_reachable():
    """TIGHTNESS: the notes [e_perfect, e_great) cannot be Perfect-in-fever (their earliest
    Perfect hit is at/after the cutoff) -- so they are Great-only, never an over-counted
    Perfect-fever. This is what makes #44 a tradeoff, not a #42-style pure floor shift."""
    for chart, types, a, rft in _VALIDATION_CASES + [(_CHART_MS, [1] * len(_CHART_MS), _ACTIVATION, _RFT_MS)]:
        perfect_lo, perfect_hi, great_lo = hit_windows(types)
        e_perfect = _floor_extent(chart, a, rft, perfect_lo, perfect_hi) + a
        e_great = _floor_extent(chart, a, rft, great_lo, perfect_hi) + a
        cutoff = chart[a] + int(perfect_hi[a]) + rft
        for j in range(e_perfect, e_great):
            assert chart[j] + int(perfect_lo[j]) >= cutoff, ("note reachable as Perfect", chart, j)
            assert chart[j] + int(great_lo[j]) < cutoff, ("note NOT reachable as Great", chart, j)


def test_feasible_offsets_exclude_the_lower_edge_after_tail_scaling():
    kinds = np.array([1, 2, 3])
    low, high, great_low = hit_windows(kinds)
    for actual, expected in zip(judgment_windows_ms(kinds)[:3], (low, high, great_low), strict=True):
        np.testing.assert_array_equal(actual, expected)
    for i, kind in enumerate(kinds):
        edges = _JUDGE_EDGES_TAIL if kind == 3 else _JUDGE_EDGES_TAP
        for first, label in [(low[i], "perfect"), (great_low[i], "great")]:
            assert _judge_with_edges(first, edges) == label
            assert _judge_with_edges(first - 1, edges) != label


def _reduce_body(points):
    # The producer takes the best Fever count for each (plain Greats, Fever Greats).
    radix = 1 + max(fg for _, _, fg in points)
    best = {}
    for bf, total, fg in points:
        pair = (total - fg) * radix + fg
        best[pair] = max(best.get(pair, -1), bf)
    pairs = np.array(sorted(best), dtype=np.int32)
    counts = np.full(max(best) + 1, -1, dtype=np.int32)
    counts[pairs] = [best[key] for key in pairs]
    rows, count = reduce_touched_body_pairs(
        radix, pairs, len(pairs), counts, np.empty(radix + 1, np.int32),
        np.zeros(radix + 1, np.int32), 1, np.empty((len(pairs), 4), np.int32),
    )
    return [(int(bf), int(ng + fg), int(fg)) for bf, ng, fg, _ in rows[:count]]


def test_body_hull_filter_preserves_max_for_every_cone_direction():
    """Compare the compiled reduction with every raw candidate on a dense linear score grid."""
    rng = random.Random(20260617)
    cone = [(A, pnp, pfp) for A in range(5) for pnp in range(5) for pfp in range(5) if (A, pnp, pfp) != (0, 0, 0)]
    for _trial in range(1200):
        n = rng.randint(1, 16)
        pts = set()
        for _ in range(n):
            bf = rng.randint(0, 12)
            bfg = rng.randint(0, bf)
            ng = rng.randint(0, 7)
            pts.add((bf, ng + bfg, bfg))
        pts = list(pts)
        kept = _reduce_body(pts)
        # kept is a subset that must preserve the max for every cone direction.
        assert set(kept).issubset(set(pts))
        for A, pnp, pfp in cone:
            mx_all = max(A * bf - pnp * (bg - bfg) - pfp * bfg for bf, bg, bfg in pts)
            mx_keep = max(A * bf - pnp * (bg - bfg) - pfp * bfg for bf, bg, bfg in kept)
            assert mx_keep == mx_all, (pts, kept, (A, pnp, pfp))


def _mk_head_surface(fever_positions, great_positions):
    """A numba response surface (uint64 head masks + zero body) over head positions."""
    fl = fh = gl = gh = 0
    for p in fever_positions:
        if p < 64:
            fl |= 1 << p
        else:
            fh |= 1 << (p - 64)
    for p in great_positions:
        if p < 64:
            gl |= 1 << p
        else:
            gh |= 1 << (p - 64)
    return (np.uint64(fl), np.uint64(fh), np.uint64(gl), np.uint64(gh),
            np.uint64(0), np.uint64(0), np.uint64(0))


def _head_surface_score(fever_positions, great_positions, ramp, base, fever_mul, great_base):
    return sum(
        floor((great_base if i in great_positions else base) * combo * (fever_mul if i in fever_positions else 1.0))
        for i, combo in enumerate(ramp)
    )


def test_head_envelope_filter_preserves_best_score_and_prunes():
    """Check the synthetic dominance box and actual game stats independently."""
    from gear_optimizer.frontier.producer_kernels import (
        head_envelope_filter,
        HEAD_DOM_C,
        HEAD_DOM_F,
    )

    head_len = 24
    rng = random.Random(20260617)
    # Early-Great-style family: fever over [0, e); a suffix [e-g, e) pulled in as fever-greats.
    raw = set()
    for _ in range(400):
        e = rng.randint(4, head_len)
        g = rng.randint(0, e)
        fever = tuple(range(0, e))
        great = tuple(range(e - g, e))
        raw.add((fever, great))
    family = sorted(raw)
    assert len(family) > 60  # a genuinely rich set

    rows = np.array([_mk_head_surface(fever, great) for fever, great in family], dtype=np.uint64)
    kept = head_envelope_filter(rows, 0, head_len)

    kept_keys = {(int(s[0]), int(s[2])) for s in kept}
    family_keys = {(sum(1 << p for p in fv), sum(1 << p for p in gr)) for fv, gr in family}
    assert kept_keys.issubset(family_keys)              # (a) subset
    assert len(kept) < len(family) // 2                 # (b) prunes hard

    # Synthetic cone probes test the full mathematical bounds, including
    # continuous corners that no individual loadout has to attain.
    cs = (HEAD_DOM_C[0], 0.5 * (HEAD_DOM_C[0] + HEAD_DOM_C[1]), HEAD_DOM_C[1])
    fs = (HEAD_DOM_F[0], 0.5 * (HEAD_DOM_F[0] + HEAD_DOM_F[1]), HEAD_DOM_F[1])
    grid = [(e + b, c, f, e * 2.0 / 3.0 + 150.0)
            for e in (0.0, 700.0, 1400.0, 2600.0, 7000.0)
            for c in cs
            for f in fs
            for b in (200.0, 340.0, 485.0)]
    kept_family = [(fv, gr) for fv, gr in family
                   if (sum(1 << p for p in fv), sum(1 << p for p in gr)) in kept_keys]
    for v, c, f, g in grid:
        ramp = [1.0 + (c - 1.0) / 100 * (i + 1) for i in range(head_len)]
        all_max = max(_head_surface_score(fv, gr, ramp, v, f, g) for fv, gr in family)
        keep_max = max(_head_surface_score(fv, gr, ramp, v, f, g) for fv, gr in kept_family)
        assert keep_max == all_max, (v, c, f, g, all_max, keep_max)

    # Game scoring floors each split color separately and applies a piecewise combo ramp.
    for pp, cm, fm in [(0, 0, 0), (39, 41, 80), (160, 160, 160), (160, 0, 0)]:
        stats = {"Perfect Points": pp, "Combo Multiplier": cm, "Fever Multiplier": fm, "Rush": 23, "Chill": 14}
        for secondary in ("", "Chill"):
            scores = {}
            for fv, gr in family:
                scores[fv, gr] = score_from_game_source(
                    stats=stats, primary_color="Rush", secondary_color=secondary,
                    fever_mask=np.isin(np.arange(head_len), fv), great_mask=np.isin(np.arange(head_len), gr),
                )
            assert max(scores[k] for k in kept_family) == max(scores.values())


def test_early_great_is_a_genuine_pareto_tradeoff():
    # At 160 PP and zero element points a Perfect pays 485 before combo.
    # A Great pays 150, so the game's x3 and x5.25 Fever multipliers straddle it.
    def score(fever_stat, extend):
        return score_from_game_source(
            stats={"Perfect Points": 160, "Combo Multiplier": 0, "Fever Multiplier": fever_stat},
            primary_color="Rush", secondary_color="",
            fever_mask=np.array([True] * 40 + [extend]), great_mask=np.array([False] * 40 + [extend]),
        )

    assert score(0, True) < score(0, False)
    assert score(80, True) > score(80, False)
