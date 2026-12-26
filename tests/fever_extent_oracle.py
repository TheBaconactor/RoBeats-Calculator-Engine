"""Independent event-time Fever replay and zero-stat judgment windows."""

from math import inf

import numpy as np


def hit_windows(note_types):
    # GearStats.get_note_times and SPUtil.timedelta_to_result. Apply the tail
    # multiplier to the open edge before taking the first legal millisecond.
    scale = np.where(np.asarray(note_types) == 3, 2, 1)
    return 1 - 20 * scale, 40 * scale, 1 - 95 * scale


def exhaustive_extent(chart, activation, duration, low, high):
    """Try every legal hit time in chart order for each possible activation.

    At equal count and activation time, an earlier last hit permits every
    continuation of a later one. Keep that earliest witness for each count.
    """
    windows = [range(t + int(lo), t + int(hi) + 1) for t, lo, hi in zip(chart, low, high, strict=True)]
    best = 0
    for start in windows[activation]:
        earliest = {0: -inf}
        for i, times in enumerate(windows):
            reachable = {}
            for count, previous in earliest.items():
                for hit in ((start,) if i == activation else times):
                    if hit >= previous:
                        total = count + int(i >= activation and hit < start + duration)
                        reachable[total] = min(reachable.get(total, inf), hit)
            earliest = reachable
        best = max(best, max(earliest, default=0))
    return best


def reference_fever_walk(event_order, event_times, judgments, denom, duration):
    """The game's event-time powerbar: a Perfect adds 1 / denom to the float64 bar, a Great 1 / (2 x denom), clamped to
    1; fever starts on the hit that fills it; the first hit past the duration is the wasted one."""
    if not np.isfinite(denom) or denom <= 0.0:
        raise ValueError("fever-fill denominator")
    if not np.isfinite(duration) or duration <= 0.0:
        raise ValueError("fever duration")
    fever = [False] * len(judgments)
    bar, active, elapsed, previous = 0.0, False, 0.0, None
    for idx in event_order:
        t = float(event_times[idx])
        if previous is not None and t < previous:
            raise ValueError("moved backward")
        if active:
            elapsed += (t - previous) / 1000.0
            if elapsed >= duration:
                active, elapsed, bar = False, 0.0, 0.0
        else:
            bar = min(bar + (1.0 / (2.0 * denom) if judgments[idx] == "Great" else 1.0 / denom), 1.0)
            if bar >= 1.0:
                active, elapsed = True, 0.0
        fever[idx] = active
        previous = t
    return tuple(fever)
