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
