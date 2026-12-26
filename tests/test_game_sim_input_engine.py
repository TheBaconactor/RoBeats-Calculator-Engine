from __future__ import annotations

import pytest

from tools.verify.game_sim import NoteChart, Press, replay_schedule, simulate
from tools.verify.loadout_oracle_replay import _run_oracle


def _cfg(hit_count: int) -> dict:
    return {"hitCount": int(hit_count), "hitObjectsCount": int(hit_count), "lastNoteTimeSec": 10.0}


@pytest.mark.parametrize("second, hits, points", [(1499, 2, 1218), (1500, 1, 810), (1501, 1, 810)])
def test_game_oracles_never_add_a_frame_to_fever_duration(second, hits, points):
    # Two Perfects at zero stats. The second scores 204 outside Fever or 612 inside.
    chart = NoteChart([0, second], [1, 2], [1, 1])
    result = replay_schedule(chart, {}, [], [Press(1, 0), Press(2, second)], _cfg(2))
    bundle = _run_oracle({
        "config": _cfg(2), "statsdict": {}, "colors": [],
        "events": [{"eventMs": t, "result": "perfect", "kind": "note"} for t in chart.timestamps_ms],
    })
    assert result.fever_time_sec == bundle["feverTimeSec"] == 1.5
    assert result.fever_hits == bundle["feverHits"] == hits
    assert result.score == bundle["score"] == points


def test_unpressed_note_expires_strictly_after_200ms_at_60hz():
    # The twelfth frame lands on the removal boundary. Expire on the thirteenth.
    result = simulate(NoteChart([0], [1], [1]), {}, [], [], _cfg(1))
    assert result.tally["miss"] == 1
    assert result.registered[0].press_ms == pytest.approx(13 * 1000 / 60)


def test_distinct_frames_consume_the_earliest_hittable_note_first():
    chart = NoteChart([1000, 1000], [1, 1], [1, 1])
    result = simulate(chart, {}, [], [Press(1, 1000), Press(1, 1183)], _cfg(2), frame_dt_ms=10)
    assert [(h.note_index, h.result, h.press_ms) for h in result.registered] == [
        (0, "perfect", 1000), (1, "great", 1190),
    ]


@pytest.mark.parametrize("second", [1183, 1188])
def test_one_press_per_lane_per_frame(second):
    # InputUtil.control_just_pressed is a boolean. GameLocal checks each control once.
    chart = NoteChart([1000, 1190, 1190], [1, 1, 2], [1, 1, 1])
    result = simulate(chart, {}, [], [Press(1, 1183), Press(1, second), Press(2, 1188)], _cfg(3), frame_dt_ms=10)
    assert sorted((h.note_index, h.result) for h in result.registered) == [
        (0, "great"), (1, "miss"), (2, "perfect"),
    ]


def test_frame_phase_can_change_judgment():
    chart = NoteChart([1000], [1], [1])
    def judged(phase):
        return simulate(chart, {}, [], [Press(1, 1040)], _cfg(1), frame_dt_ms=10, frame_phase_ms=phase).registered[0]
    assert judged(0).result == "perfect"
    assert judged(1).result == "great"


def test_recovery_press_after_a_missed_head_has_the_normal_window():
    # HeldNote.es_note_test_hit uses the head edges even when recovering a tail.
    chart = NoteChart([1000, 1500], [1, 1], [2, 3])
    missed = simulate(chart, {}, [], [Press(1, 1560)], _cfg(1), frame_dt_ms=10)
    held = simulate(chart, {}, [], [Press(1, 1000), Press(1, 1560, True)], _cfg(1), frame_dt_ms=10)
    assert [h.result for h in missed.registered] == ["miss", "great"]
    assert [h.result for h in held.registered] == ["perfect", "perfect"]


def test_a_long_held_note_does_not_hide_later_taps_from_the_frame_replay():
    import numpy as np
    from tests.songs_support import make_chart
    from tools.verify.frame_play import Plan, play

    # TrackSystem scans the active notes, including taps far from the held head in chart order.
    times = np.arange(61) / 10
    chart = make_chart(times, lanes=[1] + [2] * 59 + [1], note_types=[2] + [1] * 59 + [3], long_notes=1)
    result = play(chart, {}, 0, Plan(np.zeros(len(times))), np.arange(-100, 6500, 10))
    assert (result.perfect, result.miss) == (61, 0)
    assert result.max_combo == 61


def test_repeated_strays_count_once_until_another_hit():
    # TrackSystem checks ScoreManager.was_last_local_hit_whiff before registering a miss.
    times = [0, 100, 200, 300, 600]
    presses = [Press(1, t) for t in times] + [Press(2, 400), Press(2, 450), Press(2, 700)]
    result = simulate(NoteChart(times, [1] * 5, [1] * 5), {}, [], presses, _cfg(5), frame_dt_ms=10)
    assert result.tally == {"perfect": 5, "great": 0, "okay": 0, "miss": 2}


def test_a_frame_gap_cannot_time_miss_both_ends_of_a_hold_at_once():
    # HeldNote.update transitions Pre to HoldMissedActive before testing the tail
    # on the next update, even when a slow frame crosses both deadlines.
    chart = NoteChart([0, 100], [1, 1], [2, 3])
    result = simulate(chart, {}, [], [], _cfg(1), frame_dt_ms=400)
    assert [(h.note_index, h.press_ms) for h in result.registered] == [(0, 400), (1, 800)]
