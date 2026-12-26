from __future__ import annotations

import numpy as np

from tools.verify.loadout_oracle_replay import _events_from_note_graph, _visible_stats


def test_persisted_visible_stats_are_not_regemmed() -> None:
    from gear_optimizer.gamedata import STATS
    from tests.store_support import fg_result
    result = fg_result(element="Rush")
    stats, selected = _visible_stats(result)
    assert stats == dict(zip(STATS, result.stats, strict=True))
    assert selected == "Rush"


def test_selector_greats_use_legal_physical_offsets() -> None:
    notes = [
        {"hit_time_ms": 1000.0, "delta_ms": None, "note_result": "Great"},
        {"hit_time_ms": 2000.0, "delta_ms": None, "note_result": "Great"},
    ]

    events = _events_from_note_graph(notes, np.asarray([1, 3], dtype=np.int16))

    assert [event["eventMs"] for event in events] == [1041.0, 2081.0]


def test_game_oracle_solves_and_verifies_both_timing_modes(tmp_path, monkeypatch, capsys):
    import shutil
    from pathlib import Path

    from gear_optimizer.chart import load_chart
    from gear_optimizer.core.timing_modes import PRECISE, TIMING_MODES
    from gear_optimizer.trace.note_graph import force_greats_plan
    from tests.trace_support import phase_replays
    from tools.verify.loadout_oracle_replay import _load_loadout
    from tools.verify.verify_fg_game_oracle import main

    data = tmp_path / "Data"
    for difficulty in ("Easy", "Normal", "Hard"):
        (data / difficulty).mkdir(parents=True)
    song = "Do (Easy) by garlagan"
    for path in ("exported_game_data.json", f"Easy/{song}.txt"):
        shutil.copyfile(Path("Data") / path, data / path)
    monkeypatch.setenv("ROBEATSMETA_OPTIMIZER_DATA_DIR", str(data))
    monkeypatch.setenv("ROBEATSMETA_OPTIMIZER_BIN_DIR", str(tmp_path / "bin"))

    db = str(tmp_path / "oracle.db")
    assert main([f"{song}|Easy", "--db", db]) == 0
    output = capsys.readouterr().out
    for mode in TIMING_MODES:
        assert f"SONG: {song} ({mode})" in output

    # The score oracle uses the stored mask. Independently derive it from the winning inputs.
    chart = load_chart(data / "Easy" / f"{song}.txt")
    best, trace, perfect_time = _load_loadout(db, song, 0)
    stats, _ = _visible_stats(best.fg)
    plan = force_greats_plan(
        frontier_trace=trace["frontier_trace"], total_notes=chart.total_notes, timestamps=chart.timestamps,
        note_types=chart.note_types, lanes=chart.lanes, timing_mode=PRECISE, perfect_time=perfect_time,
    )
    for replay in phase_replays(chart, stats, perfect_time, plan.delta):
        assert replay.score == best.fg_score
        assert (replay.perfect, replay.great, replay.miss) == (175, 1, 0)
        assert replay.fever_positions == np.flatnonzero(plan.fever).tolist()
