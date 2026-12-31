"""Deliverable B: per-loadout note-graph reconstruction reconciles with the surface.

Proves the persisted witness data is SUFFICIENT to rebuild the game's note-graph
({HitTime, Delta, NoteResult, Fever}) losslessly: the FG expansion's per-note
Perfect/Great/Fever labels reconcile EXACTLY with the chosen response surface
(head bitmasks bit-for-bit, body counts), and the base expansion maps the fever
timeline to all-Perfect notes + fever windows. CPU-only, deterministic.
"""

from pathlib import Path

import numpy as np
import pytest
from gear_optimizer.core.timing_modes import PRECISE
from tests.fg_response_frontier_oracles import response_surface
from tests.fg_song_inputs import fg_song_inputs


from gear_optimizer.domain.timing_envelope import FRAME_MARGIN_MS, judgment_bounds
from gear_optimizer.trace import note_graph as production
from gear_optimizer.trace.reconstruct import UnplayableTrace
from tests.trace_support import force_greats_note_graph as _exact_force_greats_note_graph
from tests.trace_support import perfect_notes, stored_sections, timeline_frontier_note_graph




def _press(note):
    return note["hit_time_ms"] + note["delta_ms"]


def _build_options(n, non_fever_base, real_fever_time):
    from gear_optimizer.domain.timing_envelope import precise_envelopes
    from gear_optimizer.frontier.producer_batch import action_table
    from tests.fg_response_frontier_oracles import edge_surface_option_details

    timestamps = (np.arange(n) * 0.1).astype(np.float32)
    note_types = np.ones(n, dtype=np.int16)
    envelopes = precise_envelopes(timestamps, note_types)
    perfect_candidates, perfect_floor, great_floor, great_candidates = envelopes[:4]
    raw_fever_fill = 1.0
    actions, later_fill, first_fill, later_forced, first_forced = action_table(
        raw_fever_fill=raw_fever_fill,
        non_fever_base=non_fever_base,
        use_forced_great_timing=True,
    )
    options = edge_surface_option_details(
        i=0,
        first=True,
        n=n,
        actions=actions,
        later_fill=later_fill,
        first_fill=first_fill,
        later_forced=later_forced,
        first_forced=first_forced,
        real_fever_time=real_fever_time,
        use_forced_great_timing=True,
        timestamps=timestamps,
        perfect_candidate_timestamps=perfect_candidates,
        great_candidate_timestamps=great_candidates,
        perfect_floor_timestamps=perfect_floor,
        great_floor_timestamps=great_floor,
        lanes=np.arange(int(timestamps.shape[0]), dtype=np.int32),
        raw_fever_fill=raw_fever_fill,
    )
    return (
        timestamps,
        perfect_candidates,
        great_candidates,
        perfect_floor,
        great_floor,
        actions,
        options,
    )


def test_fg_note_graph_reconciles_with_surface_head_and_body(theoretical_windows):
    from gear_optimizer.trace.reconstruct import (
        FgTraceEdgeOptionsCache,
        reconstruct_force_greats_response_trace,
    )
    from tests.trace_support import (
        force_greats_note_graph,
        reconcile_force_greats_note_graph,
    )

    n = 110  # >100 so the fever window can extend into the body
    non_fever_base = 96
    real_fever_time = 1.5  # ~15 notes of fever at 0.1s spacing -> reaches past index 100
    (
        timestamps,
        perfect_candidates,
        great_candidates,
        perfect_floor,
        great_floor,
        actions,
        options,
    ) = _build_options(n, non_fever_base, real_fever_time)
    assert options, "expected at least one edge option"

    validated = 0
    saw_body_fever = False
    saw_witness = False
    note_types = np.ones(n, dtype=np.int16)
    edge_options_cache = FgTraceEdgeOptionsCache()
    for opt in options:
        surface = response_surface(opt["surface"])
        try:
            trace = reconstruct_force_greats_response_trace(
                inputs=fg_song_inputs(
                    timestamps=timestamps,
                    perfect_candidates=perfect_candidates,
                    great_candidates=great_candidates,
                    perfect_floor=perfect_floor,
                    great_floor=great_floor,
                    lanes=np.arange(n, dtype=np.int32),
                    use_forced_great_timing=True,
                ),
                non_fever_base=non_fever_base,
                target_surface=surface,
                raw_fever_fill=1.0,
                real_fever_time=real_fever_time,
                edge_options_cache=edge_options_cache,
            )
        except ValueError:
            continue  # not all standalone edge surfaces are independently reconstructable

        graph = _exact_force_greats_note_graph(
            frontier_trace=trace, total_notes=n, timestamps=timestamps, note_types=note_types,
            lanes=np.arange(n, dtype=np.int32),
        )
        assert len(graph) == n
        # game-model shape: Perfect/Great only, fever is bool, witness carries a numeric delta
        for g in graph:
            assert g["note_result"] in ("Perfect", "Great")
            assert isinstance(g["fever"], bool)
        # the sufficiency guarantee: per-note labels reconcile EXACTLY with the surface
        reconcile_force_greats_note_graph(
            graph,
            fever_words=(surface.fever0, surface.fever1, surface.fever2, surface.fever3),
            great_words=(surface.great0, surface.great1, surface.great2, surface.great3),
            body_fever=surface.body_fever,
            body_great=surface.body_great,
            body_fever_great=surface.body_fever_great,
        )
        validated += 1
        if int(surface.body_fever) > 0:
            saw_body_fever = True
        if any(g["is_activation_witness"] for g in graph):
            saw_witness = True
            wit = next(g for g in graph if g["is_activation_witness"])
            trace_row = next(row for row in trace if int(row["activation_index"]) == int(wit["note_index"]))
            expected_result = (
                "Great" if str(trace_row["activation_judgment"]) == "late_great" else "Perfect"
            )
            assert wit["note_result"] == expected_result
            assert isinstance(wit["delta_ms"], float)

    assert validated > 0, "no edge surface reconstructed+reconciled"
    assert edge_options_cache.tables
    # body-count + witness reconciliation is proven directly below (standalone single-surface
    # frontiers only reconstruct head-reaching edges; body coverage is the synthetic test).
    _ = (saw_body_fever, saw_witness)


def test_reconstruct_force_greats_response_trace_is_stats_free():
    """The FG trace reconstruction takes no stat or tier input: only the song's FG inputs (timing arrays, lanes), the
    surface and the FT/FF fever geometry. So the FG witness is tier-invariant: a TeamBuff tier delta (Perfect Points
    and colors) reaches none of its inputs."""
    import inspect

    from gear_optimizer.trace.reconstruct import (
        reconstruct_force_greats_response_trace,
    )

    params = set(inspect.signature(reconstruct_force_greats_response_trace).parameters)
    assert params == {
        "inputs",
        "non_fever_base",
        "target_surface",
        "raw_fever_fill",
        "real_fever_time",
        "edge_options_cache",
    }

def test_trace_edge_cache_starts_over_when_full():
    from gear_optimizer.trace.reconstruct import (
        _TRACE_EDGE_OPTIONS_CACHE_MAX_OPTIONS,
        FgTraceEdgeOptionsCache,
        _SectionTable,
    )

    def table(count):
        return _SectionTable(0, None, [None] * count, None)

    cache = FgTraceEdgeOptionsCache()
    cache.add(("first",), table(_TRACE_EDGE_OPTIONS_CACHE_MAX_OPTIONS - 1))
    cache.add(("second",), table(1))
    assert set(cache.tables) == {("first",), ("second",)}
    cache.add(("third",), table(4000))
    assert set(cache.tables) == {("third",)}
    assert cache.options == 4000


def _words_from_indices(indices):
    """Pack a set of note indices (0..99) into the 4x uint32 head-mask words."""
    w = [0, 0, 0, 0]
    for i in indices:
        if 0 <= i < 100:
            w[i // 32] |= (1 << (i % 32))
    return tuple(w)


def test_fg_note_graph_body_counts_synthetic():
    """Construct traces with KNOWN ground-truth surfaces and prove exact body reconciliation."""
    from tests.trace_support import (
        force_greats_note_graph,
        reconcile_force_greats_note_graph,
    )

    n = 130
    ts = (np.arange(n) * 0.1).astype(np.float32)

    # Case 1: head forced-Greats + a body fever window (no overlap).
    trace1 = [{
        "section": 1, "activation_index": 100, "fever_end_index": 105,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 3,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
    }]
    g1 = _exact_force_greats_note_graph(frontier_trace=trace1, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16))
    reconcile_force_greats_note_graph(
        g1,
        fever_words=(0, 0, 0, 0), great_words=_words_from_indices({0, 1, 2}),
        body_fever=5, body_great=0, body_fever_great=0,
    )
    assert [i for i, x in enumerate(g1) if x["note_result"] == "Great"] == [0, 1, 2]
    assert sum(1 for x in g1 if x["fever"]) == 5

    # Case 2: body activation Late-Great WITNESS -> that body note is both fever AND great.
    trace2 = [{
        "section": 1, "activation_index": 102, "fever_end_index": 108,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "late_great", "activation_hit_offset_ms": 41.0,
    }]
    g2 = _exact_force_greats_note_graph(frontier_trace=trace2, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16))
    reconcile_force_greats_note_graph(
        g2,
        fever_words=(0, 0, 0, 0), great_words=(0, 0, 0, 0),
        body_fever=6, body_great=1, body_fever_great=1,
    )
    wit = next(x for x in g2 if x["is_activation_witness"])
    assert wit["note_index"] == 102 and wit["note_result"] == "Great" and 41.0 <= wit["delta_ms"] <= 190.0 - FRAME_MARGIN_MS
    assert wit["fever"] is True  # the witness is both fever and great

    # Case 3: optimized Perfect-window activation WITNESS -> delayed, but not Great.
    trace_perfect = [{
        "section": 1, "activation_index": 12, "fever_end_index": 16,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 40.0,
        "fever_start_source": "precise",
    }]
    gp = _exact_force_greats_note_graph(frontier_trace=trace_perfect, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16))
    reconcile_force_greats_note_graph(
        gp,
        fever_words=_words_from_indices(set(range(12, 16))), great_words=(0, 0, 0, 0),
        body_fever=0, body_great=0, body_fever_great=0,
    )
    witp = next(x for x in gp if x["is_activation_witness"])
    assert witp["note_index"] == 12
    assert witp["note_result"] == "Perfect"
    assert -19.0 <= witp["delta_ms"] <= 40.0 - FRAME_MARGIN_MS

    # Case 3b: non-prefix forced-Great run. The run fields place Greats at {2, 3},
    # with idx3 also carrying the late-Great witness.
    trace_run = [{
        "section": 1, "activation_index": 3, "fever_end_index": 6,
        "forced_start_index": 0,
        "forced_run_start_index": 2, "forced_run_count": 2,
        "activation_judgment": "late_great", "activation_hit_offset_ms": 41.0,
    }]
    gr = _exact_force_greats_note_graph(
        frontier_trace=trace_run,
        total_notes=n,
        timestamps=ts,
        note_types=np.ones(n, dtype=np.int16),
    )
    reconcile_force_greats_note_graph(
        gr,
        fever_words=_words_from_indices(set(range(3, 6))), great_words=_words_from_indices({2, 3}),
        body_fever=0, body_great=0, body_fever_great=0,
    )
    assert [i for i, x in enumerate(gr) if x["note_result"] == "Great"] == [2, 3]
    assert gr[3]["is_activation_witness"] is True

    # Case 4: multi-section (two fever windows), head fever + body fever.
    trace3 = [
        {"section": 1, "activation_index": 50, "fever_end_index": 56,
         "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 2,
         "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0},
        {"section": 2, "activation_index": 110, "fever_end_index": 116,
         "forced_start_index": 100, "forced_run_start_index": 100, "forced_run_count": 4,
         "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0},
    ]
    g3 = _exact_force_greats_note_graph(frontier_trace=trace3, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16))
    # head fever {50..55}, head greats {0,1}, body fever {110..115}=6, body greats {100..103}=4, no overlap
    reconcile_force_greats_note_graph(
        g3,
        fever_words=_words_from_indices(set(range(50, 56))),
        great_words=_words_from_indices({0, 1}),
        body_fever=6, body_great=4, body_fever_great=0,
    )


def test_fg_note_graph_same_time_head_great_selector_preserves_ramp_order():
    from tests.trace_support import force_greats_note_graph

    n = 8
    ts = np.asarray([0.095, 0.581, 0.743, 0.743, 1.067, 1.392, 1.878, 2.040], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 6,
            "fever_end_index": 8,
            "forced_start_index": 2,
            "forced_run_start_index": 2,
            "forced_run_count": 1,
            "activation_judgment": "perfect",
            "activation_hit_offset_ms": 0.0,
        }
    ]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=n,
        timestamps=ts,
        note_types=np.ones(n, dtype=np.int16),
    )

    assert graph[2]["note_result"] == "Great"
    assert graph[3]["note_result"] == "Perfect"
    assert graph[2]["delta_ms"] < -20.0
    assert graph[3]["delta_ms"] == 0.0
    assert graph[2]["hit_time_ms"] + graph[2]["delta_ms"] < graph[3]["hit_time_ms"] + graph[3]["delta_ms"]


def test_fg_note_graph_plans_a_capped_early_great_frame_safe():
    """A forced Great the plan presses before its same-time Perfect partner goes early, a frame margin below the band's
    last ms -20 (an early Great at every frame timing), and keeps its order."""
    from tests.trace_support import force_greats_note_graph

    n = 110
    ts = np.arange(n, dtype=np.float64) * 0.2
    ts[104] = ts[103]
    lanes = np.asarray([1 + (i % 4) for i in range(n)], dtype=np.int32)
    lanes[103:107] = (3, 4, 1, 2)
    order = list(range(105))
    order[103], order[104] = 104, 103
    lane_counts = {int(lane): int((lanes[:105] == lane).sum()) for lane in dict.fromkeys(lanes.tolist())}
    activation_hit_ms = ts[105] * 1000.0 + 95.0
    trace = [{
        "section": 1, "activation_index": 105, "fever_end_index": n, "forced_start_index": 0,
        "forced_run_start_index": 104, "forced_run_count": 3, "activation_judgment": "late_great",
        "activation_hit_offset_ms": 95.0, "activation_schedule_schema_version": 1, "preactivation_order": order,
        "preactivation_lane_prefixes": [{"lane": lane, "count": count} for lane, count in lane_counts.items()],
        "preactivation_fill_half_units": 2 * 105 - 1, "preactivation_event_count": 105,
        "preactivation_great_count": 1, "fever_window_end_ms": ts[-1] * 1000.0 + 1000.0,
        "fever_duration_ms": ts[-1] * 1000.0 + 1000.0 - activation_hit_ms,
    }]
    graph = force_greats_note_graph(
        frontier_trace=trace, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16), lanes=lanes,
        timing_mode="precise",
        perfect_time=0,
    )

    assert graph[104]["note_result"] == "Great" and graph[104]["delta_ms"] == pytest.approx(-20.0 - FRAME_MARGIN_MS)
    assert graph[103]["note_result"] == "Perfect" and graph[103]["delta_ms"] == 0.0
    assert graph[104]["input_order"] < graph[103]["input_order"]
    assert graph[105]["is_activation_witness"] and 41.0 <= graph[105]["delta_ms"] <= 190.0 - FRAME_MARGIN_MS


def test_an_offset_activation_sits_in_the_middle_of_its_free_range():
    n = 8
    ts = np.arange(n, dtype=np.float64) * 0.5
    trace = [{
        "section": 1, "activation_index": 3, "fever_end_index": n, "forced_start_index": 0,
        "forced_run_start_index": 3, "forced_run_count": 1, "activation_judgment": "late_great",
        "activation_hit_offset_ms": 180.0,
    }]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16),
    )

    assert graph[3]["is_activation_witness"]
    assert graph[3]["delta_ms"] == pytest.approx(0.5 * (41.0 + 190.0 - FRAME_MARGIN_MS))
    assert [note["fever"] for note in graph] == [False] * 3 + [True] * 5


def test_same_time_body_selector_uses_physical_order_not_head_chart_order():
    n = 144
    timestamps = np.arange(n, dtype=np.float64)
    timestamps[141:] = timestamps[141]
    note_types = np.ones(n, dtype=np.int16)
    note_types[142] = 3  # held tail: its first late Great is +81 ms
    trace = [{"section": 1, "activation_index": 0, "fever_end_index": 1, "forced_start_index": 0,
              "forced_run_start_index": 142, "forced_run_count": 1, "activation_judgment": "perfect",
              "activation_hit_offset_ms": 0.0, "preactivation_order": []}]
    graph = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=timestamps, note_types=note_types)

    assert graph[142]["delta_ms"] == 81.0
    assert graph[141]["input_order"] < graph[143]["input_order"] < graph[142]["input_order"]


def test_same_time_selector_cluster_crossing_head_boundary_keeps_chart_order():
    n = 102
    timestamps = np.arange(n, dtype=np.float64)
    timestamps[100] = timestamps[99]
    trace = [{"section": 1, "activation_index": 0, "fever_end_index": 1, "forced_start_index": 0,
              "forced_run_start_index": 99, "forced_run_count": 1, "activation_judgment": "perfect",
              "activation_hit_offset_ms": 0.0, "preactivation_order": []}]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace, total_notes=n, timestamps=timestamps, note_types=np.ones(n, dtype=np.int16),
    )

    assert graph[99]["delta_ms"] < -20.0
    assert graph[99]["delta_ms"] < graph[100]["delta_ms"]
    assert graph[99]["input_order"] < graph[100]["input_order"]


def test_same_time_selector_cluster_shares_late_great_boundary_in_chart_order():
    n = 86
    timestamps = np.arange(n, dtype=np.float64)
    timestamps[82:] = timestamps[82]
    note_types = np.ones(n, dtype=np.int16)
    note_types[82:84] = 3
    trace = [{"section": 1, "activation_index": 82, "fever_end_index": n, "forced_start_index": 0,
              "forced_run_start_index": 82, "forced_run_count": 4, "activation_judgment": "late_great",
              "activation_hit_offset_ms": 189.99862670898438}]
    graph = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=timestamps, note_types=note_types)

    assert [note["input_order"] for note in graph[82:86]] == [82, 83, 84, 85]
    presses = [_press(note) for note in graph[82:86]]
    assert presses == sorted(presses)
    assert all(note["note_result"] == "Great" and note["delta_ms"] > 40.0 for note in graph[82:86])




def test_mopemope_wasted_boundary_reconstructs_exact_cross_lane_body_order():
    from gear_optimizer.trace.physical_replay import (
        validate_force_greats_physical_replay,
    )
    from gear_optimizer.chart import load_chart
    from gear_optimizer.domain.timing_envelope import time_song
    from gear_optimizer.trace.reconstruct import (
        reconstruct_force_greats_response_trace,
    )
    from gear_optimizer.domain.frontier_types import FgResponseSurface

    root = Path(__file__).resolve().parents[1]
    song = time_song(load_chart(str(root / "Data" / "Easy" / "Mopemope (Easy) by LeaF (7eaF).txt")), "precise")
    song_inputs = song.fg_inputs
    surface = FgResponseSurface(
        4278190080,
        4294967295,
        4294967295,
        15,
        0,
        0,
        0,
        0,
        172,
        1,
        0,
    )
    raw_fever_fill = 24.53966249004006
    real_fever_time = 43.218920541501035
    trace = reconstruct_force_greats_response_trace(
        inputs=song_inputs,
        non_fever_base=25,
        target_surface=surface,
        raw_fever_fill=raw_fever_fill,
        real_fever_time=real_fever_time,
    )

    replay = validate_force_greats_physical_replay(
        frontier_trace=trace,
        surface=surface,
        timestamps=song_inputs.timestamps,
        note_types=song.chart.note_types,
        lanes=song_inputs.lanes,
        fever_fill_denominator=raw_fever_fill,
        real_fever_time=real_fever_time,
        timing_mode="precise",
        perfect_time=0,
    )

    assert trace[1]["preactivation_order"][:3] == [143, 142, 146]
    assert replay.event_order.index(141) < replay.event_order.index(143) < replay.event_order.index(142)


def test_alice_same_time_boundary_reconstructs_exact_judgments_and_order(theoretical_windows):
    _alice_same_time_boundary_reconstructs_exact_judgments_and_order()


def test_precise_rejects_tight_alice_same_time_boundary_reconstructs_exact_judgments_and_order():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _alice_same_time_boundary_reconstructs_exact_judgments_and_order()


def _alice_same_time_boundary_reconstructs_exact_judgments_and_order():
    from gear_optimizer.trace.physical_replay import (
        validate_force_greats_physical_replay,
    )
    from gear_optimizer.chart import load_chart
    from gear_optimizer.domain.timing_envelope import time_song
    from gear_optimizer.trace.reconstruct import (
        reconstruct_force_greats_response_trace,
    )
    from gear_optimizer.domain.frontier_types import FgResponseSurface

    root = Path(__file__).resolve().parents[1]
    song = time_song(load_chart(str(root / "Data" / "Hard" / "Alice in Misanthrope (Hard) by LeaF (7eaF).txt")), "precise")
    song_inputs = song.fg_inputs
    surface = FgResponseSurface(0, 0, 0, 0, 0, 0, 0, 0, 1597, 1, 0)
    raw_fever_fill = 195.50747138670087
    real_fever_time = 55.122186673736564
    trace = reconstruct_force_greats_response_trace(
        inputs=song_inputs,
        non_fever_base=196,
        target_surface=surface,
        raw_fever_fill=raw_fever_fill,
        real_fever_time=real_fever_time,
    )

    replay = validate_force_greats_physical_replay(
        frontier_trace=trace,
        surface=surface,
        timestamps=song_inputs.timestamps,
        note_types=song.chart.note_types,
        lanes=song_inputs.lanes,
        fever_fill_denominator=raw_fever_fill,
        real_fever_time=real_fever_time,
        timing_mode="precise",
        perfect_time=0,
    )

    cluster = (951, 952, 953, 954, 955)
    assert [replay.event_order.index(index) for index in cluster] == list(cluster)
    assert [replay.fever_mask[index] for index in cluster] == [True, False, False, False, False]


def test_light_it_up_late_great_cluster_reconstructs_exact_judgments_and_order(theoretical_windows):
    _light_it_up_late_great_cluster_reconstructs_exact_judgments_and_order()


def test_precise_rejects_tight_light_it_up_late_great_cluster_reconstructs_exact_judgments_and_order():
    with pytest.raises(ValueError, match="could not reconstruct FG response surface"):
        _light_it_up_late_great_cluster_reconstructs_exact_judgments_and_order()


def _light_it_up_late_great_cluster_reconstructs_exact_judgments_and_order():
    from gear_optimizer.trace.physical_replay import (
        validate_force_greats_physical_replay,
    )
    from gear_optimizer.chart import load_chart
    from gear_optimizer.domain.timing_envelope import time_song
    from gear_optimizer.trace.reconstruct import (
        reconstruct_force_greats_response_trace,
    )
    from gear_optimizer.domain.frontier_types import FgResponseSurface

    root = Path(__file__).resolve().parents[1]
    song = time_song(load_chart(str(root / "Data" / "Normal" / "Light it up by Camellia.txt")), "precise")
    song_inputs = song.fg_inputs
    surface = FgResponseSurface(0, 0, 4294705152, 15, 0, 0, 4063232, 0, 740, 0, 0)
    raw_fever_fill = 81.71601202940941
    real_fever_time = 59.28149701967239
    trace = reconstruct_force_greats_response_trace(
        inputs=song_inputs,
        non_fever_base=82,
        target_surface=surface,
        raw_fever_fill=raw_fever_fill,
        real_fever_time=real_fever_time,
    )

    replay = validate_force_greats_physical_replay(
        frontier_trace=trace,
        surface=surface,
        timestamps=song_inputs.timestamps,
        note_types=song.chart.note_types,
        lanes=song_inputs.lanes,
        fever_fill_denominator=raw_fever_fill,
        real_fever_time=real_fever_time,
        timing_mode="precise",
        perfect_time=0,
    )

    cluster = (82, 83, 84, 85)
    assert [replay.event_order.index(index) for index in cluster] == list(cluster)
    assert [replay.fever_mask[index] for index in cluster] == [True] * len(cluster)


def test_a_late_activation_keeps_a_frame_margin_from_the_perfect_after_it():
    n = 6
    ts = np.asarray([0.0, 0.1, 10.0, 10.160, 10.300, 10.500], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 2,
            "fever_end_index": 6,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 181.0,
        }
    ]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=n,
        timestamps=ts,
        note_types=np.ones(n, dtype=np.int16),
    )

    assert graph[2]["note_result"] == "Great"
    assert graph[3]["note_result"] == "Perfect"
    assert _press(graph[3]) >= _press(graph[2]) + FRAME_MARGIN_MS
    assert graph[3]["delta_ms"] == 0.0
    assert graph[4]["delta_ms"] == 0.0


def test_a_late_activation_sits_in_the_middle_of_what_its_follower_leaves():
    n = 4
    ts = np.asarray([10.000, 10.160, 10.300, 10.500], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 4,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 135.0,
            "fever_window_end_ms": 12000.0,
        }
    ]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=n,
        timestamps=ts,
        note_types=np.ones(n, dtype=np.int16),
    )

    # Its first late Great, and the follower's last safe Perfect a frame margin before.
    latest = 160.0 + 40.0 - 2.0 * FRAME_MARGIN_MS
    assert graph[0]["delta_ms"] == pytest.approx(0.5 * (41.0 + latest))
    assert graph[1]["note_result"] == "Perfect"
    assert graph[1]["delta_ms"] == 0.0




def test_an_activation_with_an_early_great_tail_keeps_the_tail_in_fever():
    timestamps = np.asarray([0.0, 1.0], dtype=np.float32)
    trace = [{
        "section": 1,
        "activation_index": 0,
        "fever_end_index": 2,
        "forced_start_index": 0,
        "forced_run_start_index": 0,
        "forced_run_count": 0,
        "activation_judgment": "perfect",
        "activation_hit_offset_ms": 20.0,
        "fever_window_end_ms": 940.0,
        "early_great_start": 1,
        "early_great_end": 2,
    }]

    graph = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=2,
        timestamps=timestamps,
        note_types=np.asarray([2, 1], dtype=np.int16),
    )

    assert graph[1]["note_result"] == "Great"
    assert -94.0 <= graph[1]["delta_ms"] < -20.0
    assert -19.0 <= graph[0]["delta_ms"] <= 40.0 - FRAME_MARGIN_MS
    assert _press(graph[1]) < _press(graph[0]) + 920.0


def test_the_fever_end_follows_the_activation_the_schedule_picks():
    n = 3
    ts = np.asarray([10.000, 10.130, 10.500], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 3,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 120.0,
            "fever_window_end_ms": 11190.0,
        }
    ]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=n,
        timestamps=ts,
        note_types=np.ones(n, dtype=np.int16),
    )

    assert graph[1]["note_result"] == "Perfect"
    assert _press(graph[1]) >= _press(graph[0]) + FRAME_MARGIN_MS
    assert graph[0]["input_order"] < graph[1]["input_order"]
    assert graph[2]["fever_end_ms"] == pytest.approx(_press(graph[0]) + 1070.0)


def test_a_late_activation_before_a_perfect_of_its_chord_has_no_plan():
    n = 2
    ts = np.asarray([10.000, 10.000], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 120.0,
            "fever_window_end_ms": 11190.0,
        }
    ]

    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _exact_force_greats_note_graph(
            frontier_trace=trace,
            total_notes=n,
            timestamps=ts,
            note_types=np.ones(n, dtype=np.int16),
        )


def test_fg_note_graph_exact_order_uses_inclusive_float32_label_boundary():
    from tests.trace_support import force_greats_note_graph

    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 165.00091552734375,
            "activation_hit_offset_lower_ms": 164.9932861328125,
            "activation_hit_offset_upper_ms": 165.00091552734375,
            "activation_hit_window_lower_ms": 104109.99298095703,
            "activation_hit_window_upper_ms": 104110.00061035156,
            "fever_window_end_ms": 115110.0,
            "fever_duration_ms": 11000.0,
            "activation_schedule_schema_version": 1,
            "preactivation_order": [],
            "preactivation_lane_prefixes": [
                {"lane": 3, "count": 0},
                {"lane": 1, "count": 0},
            ],
            "preactivation_fill_half_units": 0,
            "preactivation_event_count": 0,
            "preactivation_great_count": 0,
        }
    ]

    graph = force_greats_note_graph(
        frontier_trace=trace,
        total_notes=2,
        timestamps=np.asarray([103.945, 104.07], dtype=np.float32),
        note_types=np.asarray([1, 2], dtype=np.int16),
        lanes=np.asarray([3, 1], dtype=np.int32),
        timing_mode="precise",
        perfect_time=0,
    )

    assert graph[0]["note_result"] == "Great"
    assert graph[1]["note_result"] == "Perfect"
    assert _press(graph[1]) >= _press(graph[0]) + FRAME_MARGIN_MS
    assert graph[0]["input_order"] < graph[1]["input_order"]




def test_fg_note_graph_uses_exact_later_preactivation_witness_before_activation():
    from tests.trace_support import force_greats_note_graph

    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 120.0,
            "activation_hit_offset_lower_ms": 80.0,
            "activation_hit_offset_upper_ms": 190.0,
            "fever_window_end_ms": 11190.0,
            "fever_duration_ms": 11000.0,
            "activation_schedule_schema_version": 1,
            "preactivation_order": [1],
            "preactivation_lane_prefixes": [
                {"lane": 1, "count": 0},
                {"lane": 2, "count": 1},
            ],
            "preactivation_fill_half_units": 2,
            "preactivation_event_count": 1,
            "preactivation_great_count": 0,
        }
    ]

    graph = force_greats_note_graph(
        frontier_trace=trace,
        total_notes=2,
        timestamps=np.asarray([10.0, 10.0], dtype=np.float32),
        note_types=np.ones(2, dtype=np.int16),
        lanes=np.asarray([1, 2], dtype=np.int32),
        timing_mode="precise",
        perfect_time=0,
    )

    assert graph[1]["input_order"] < graph[0]["input_order"]
    assert graph[1]["note_result"] == "Perfect"
    assert graph[1]["fever"] is False
    assert graph[0]["note_result"] == "Great"
    assert graph[0]["fever"] is True


def test_fg_note_graph_materializes_all_section_labels_before_activation_caps():
    from tests.trace_support import force_greats_note_graph

    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "late_great",
            "activation_hit_offset_ms": 120.0,
            "activation_hit_offset_lower_ms": 80.0,
            "activation_hit_offset_upper_ms": 190.0,
            "fever_window_end_ms": 15000.0,
            "fever_duration_ms": 5000.0,
            "activation_schedule_schema_version": 1,
            "preactivation_order": [],
            "preactivation_lane_prefixes": [
                {"lane": 1, "count": 0},
                {"lane": 2, "count": 0},
                {"lane": 3, "count": 0},
            ],
            "preactivation_fill_half_units": 0,
            "preactivation_event_count": 0,
            "preactivation_great_count": 0,
        },
        {
            "section": 2,
            "activation_index": 2,
            "fever_end_index": 3,
            "forced_start_index": 1,
            "forced_run_start_index": 1,
            "forced_run_count": 1,
            "activation_judgment": "perfect",
            "activation_hit_offset_ms": 0.0,
            "fever_window_end_ms": 31000.0,
            "fever_duration_ms": 11000.0,
            "activation_schedule_schema_version": 1,
            "preactivation_order": [1],
            "preactivation_lane_prefixes": [
                {"lane": 2, "count": 1},
                {"lane": 3, "count": 0},
            ],
            "preactivation_fill_half_units": 1,
            "preactivation_event_count": 1,
            "preactivation_great_count": 1,
        },
    ]

    graph = force_greats_note_graph(
        frontier_trace=trace,
        total_notes=3,
        timestamps=np.asarray([10.0, 10.0, 20.0], dtype=np.float32),
        note_types=np.ones(3, dtype=np.int16),
        lanes=np.asarray([1, 2, 3], dtype=np.int32),
        timing_mode="precise",
        perfect_time=0,
    )

    assert [note["note_result"] for note in graph] == ["Great", "Great", "Perfect"]
    assert graph[0]["input_order"] < graph[1]["input_order"] < graph[2]["input_order"]
    assert float(graph[1]["delta_ms"]) >= float(graph[0]["delta_ms"])


def test_fg_note_graph_marks_fever_end_witness():
    """FG note-graph tags the last note of each fever run with the cutoff ms, like base."""
    from tests.trace_support import force_greats_note_graph

    n = 130
    ts = (np.arange(n) * 0.1).astype(np.float32)
    trace = [
        {"section": 1, "activation_index": 50, "fever_end_index": 56,
         "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
         "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
         "fever_window_end_ms": 5590.0},
        {"section": 2, "activation_index": 110, "fever_end_index": 116,
         "forced_start_index": 100, "forced_run_start_index": 100, "forced_run_count": 0,
         "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
         "fever_window_end_ms": 11590.0},
    ]
    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=np.ones(n, dtype=np.int16))

    # Last note of each run ([50,56) -> 55; [110,116) -> 115) is the fever-end witness.
    ends = [x["note_index"] for x in g if x["is_fever_end_witness"]]
    assert ends == [55, 115]
    assert g[55]["fever_end_ms"] == pytest.approx(5590.0)
    assert g[115]["fever_end_ms"] == pytest.approx(11590.0)
    assert g[55]["fever"] is True and g[115]["fever"] is True
    # No score-contributing flag on either frontier.
    assert all("contributes_to_max_score" not in x for x in g)


def test_note_graph_shows_endpoint_early_hit_on_pulled_in_note(theoretical_windows):
    _note_graph_shows_endpoint_early_hit_on_pulled_in_note()


def test_precise_rejects_tight_note_graph_shows_endpoint_early_hit_on_pulled_in_note():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _note_graph_shows_endpoint_early_hit_on_pulled_in_note()


def _note_graph_shows_endpoint_early_hit_on_pulled_in_note():
    """Issue #42: a fever note past the cutoff of an on-time activation is in fever by hitting it early: the plan keeps it
    inside the window, at a legal Perfect, and leaves the notes well inside on their chart times."""
    n = 10
    ts = np.asarray([0.0, 0.1, 0.2, 0.4, 0.6, 0.8, 1.0, 1.245, 1.5, 1.7], dtype=np.float32)
    fg_trace = [{
        "section": 1, "activation_index": 2, "fever_end_index": 8,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 40.0,
        "fever_window_end_ms": 1240.0,
    }]
    base_trace = [{
        "section": 1, "activation_index": 2, "fever_start_note_index": 2, "fever_end_index": 8,
        "activation_hit_offset_ms": 40.0, "fever_window_end_ms": 1240.0,
    }]

    nt = np.ones(n, dtype=np.int16)  # all-normal notes for this case
    for g in (
        _exact_force_greats_note_graph(frontier_trace=fg_trace, total_notes=n, timestamps=ts, note_types=nt),
        timeline_frontier_note_graph(total_notes=n, timestamps=ts, frontier_trace=base_trace, note_types=nt, timing_mode="precise"),
    ):
        assert g[7]["fever"] is True
        assert g[7]["is_fever_end_witness"] is True
        assert g[7]["delta_ms"] >= -19.0
        assert _press(g[7]) < _press(g[2]) + 1000.0
        assert g[7]["fever_end_ms"] == pytest.approx(_press(g[2]) + 1000.0)
        assert g[6]["fever"] is True and g[6]["delta_ms"] == 0.0
        assert g[2]["is_activation_witness"] is True and -19.0 <= g[2]["delta_ms"] <= 40.0


def test_endpoint_early_delta_never_below_legal_lower_bound():
    """Issue #42: a held tail's early Perfect reaches further than a tap's. A tap past every legal cutoff of its window has
    no plan, where the plan before drew it outside; a tail with room lands inside."""
    # Note 3 at 1020 ms: the window lasts 960 ms and its activation is at most 40 ms late.
    n = 5
    ts = np.asarray([0.0, 0.1, 0.2, 1.020, 1.5], dtype=np.float32)
    fg_trace = [{
        "section": 1, "activation_index": 0, "fever_end_index": 4,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 40.0,
        "fever_window_end_ms": 1000.0,
    }]
    base_trace = [{
        "section": 1, "activation_index": 0, "fever_start_note_index": 0, "fever_end_index": 4,
        "activation_hit_offset_ms": 40.0, "fever_window_end_ms": 1000.0,
    }]

    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _exact_force_greats_note_graph(frontier_trace=fg_trace, total_notes=n, timestamps=ts, note_types=[1, 1, 1, 1, 1])

    # With clearance the latest activation is +22.33 ms and Fever must
    # cover the endpoint by 17.67 ms. At 990 ms only a tail can reach it.
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _exact_force_greats_note_graph(frontier_trace=fg_trace, total_notes=n, timestamps=ts, note_types=[1, 1, 1, 3, 1])
    ts[3] = 0.990
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _exact_force_greats_note_graph(frontier_trace=fg_trace, total_notes=n, timestamps=ts, note_types=[1] * n)
    nt = [1, 1, 1, 3, 1]
    for g in (
        _exact_force_greats_note_graph(frontier_trace=fg_trace, total_notes=n, timestamps=ts, note_types=nt),
        timeline_frontier_note_graph(total_notes=n, timestamps=ts, frontier_trace=base_trace, note_types=nt, timing_mode="precise"),
    ):
        assert g[3]["delta_ms"] >= -39.0
        assert _press(g[3]) < _press(g[0]) + 960.0


def test_notes_past_the_cutoff_land_inside_it_in_order(theoretical_windows):
    _notes_past_the_cutoff_land_inside_it_in_order()


def test_precise_rejects_tight_notes_past_the_cutoff_land_inside_it_in_order():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _notes_past_the_cutoff_land_inside_it_in_order()


def _notes_past_the_cutoff_land_inside_it_in_order():
    """Issue #42: notes clawed in past the cutoff stay legal, in fever and in order, and the activation stays a witness."""
    n = 7
    ts = np.asarray([0.0, 0.1, 0.2, 0.3, 1.0, 1.410, 1.6], dtype=np.float32)
    cutoff = 1400.0
    fg_trace = [{
        "section": 1, "activation_index": 2, "fever_end_index": 6,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 40.0,
        "fever_window_end_ms": cutoff,
    }]
    base_trace = [{
        "section": 1, "activation_index": 2, "fever_start_note_index": 2, "fever_end_index": 6,
        "activation_hit_offset_ms": 40.0, "fever_window_end_ms": cutoff,
    }]
    nt = np.asarray([1, 1, 1, 1, 1, 3, 1], dtype=np.int16)  # idx5 is the held tail
    for g in (
        _exact_force_greats_note_graph(frontier_trace=fg_trace, total_notes=n, timestamps=ts, note_types=nt),
        timeline_frontier_note_graph(total_notes=n, timestamps=ts, frontier_trace=base_trace, note_types=nt, timing_mode="precise"),
    ):
        assert g[5]["delta_ms"] >= -39.0
        assert _press(g[5]) < _press(g[2]) + cutoff - 240.0
        assert _press(g[5]) >= _press(g[4])
        assert g[2]["is_activation_witness"] is True

    # Two notes clawed in on two lanes, a few ms apart: both legal, both inside, in order.
    n2 = 7
    ts2 = np.asarray([0.0, 0.1, 0.2, 0.3, 1.0, 1.405, 1.408], dtype=np.float32)
    fg_trace2 = [{
        "section": 1, "activation_index": 2, "fever_end_index": 7,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 40.0,
        "fever_window_end_ms": 1400.0,
    }]
    g = _exact_force_greats_note_graph(frontier_trace=fg_trace2, total_notes=n2, timestamps=ts2, note_types=np.ones(n2, dtype=np.int16))
    for i in (5, 6):
        assert g[i]["delta_ms"] >= -19.0
        assert _press(g[i]) < _press(g[2]) + 1160.0
    assert _press(g[6]) >= _press(g[5])


def test_endpoint_early_degenerate_clamp_is_monotonic():
    """Degenerate branch (no in-fever room) must keep the prev_hit floor so shown hits stay
    non-decreasing. A normal note clawed in at the ~1ms boundary (shown ~cutoff-0.5) followed by a
    held tail whose own legal_low_hit is lower would, under a prev_hit-blind clamp, be shown EARLIER
    -- breaking monotonicity. The fix clamps to lo_hit (>= prev_hit)."""
    from tests.trace_support import force_greats_note_graph

    n = 4
    # BUG-1: legal Perfect low is -19, so idx2 sits at 18.5ms past cutoff (was 19.5 at the -20 edge)
    # to keep the same degenerate-but-in-fever knife-edge: legal_low_hit = 1018.5-19 = 999.5 (< cutoff,
    # >= upper_hit 999 -> degenerate). idx3 held @1030 -> prev_hit floor raises it, monotonic.
    ts = np.asarray([0.0, 0.1, 1.0185, 1.030], dtype=np.float32)  # idx2 normal @1018.5, idx3 held @1030
    cutoff = 1000.0
    trace = [{
        "section": 1, "activation_index": 0, "fever_end_index": 4,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": cutoff,
    }]
    nt = np.asarray([1, 1, 1, 3], dtype=np.int16)  # idx2 normal (-19), idx3 held tail (-39) (BUG-1)
    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)
    s2 = g[2]["hit_time_ms"] + g[2]["delta_ms"]
    s3 = g[3]["hit_time_ms"] + g[3]["delta_ms"]
    assert s3 >= s2                       # MONOTONIC across the degenerate clamp (the regression guard)
    assert s2 < cutoff and s3 < cutoff    # both still land in fever
    assert g[2]["delta_ms"] >= -19.0      # normal-note legal bound (BUG-1)
    assert g[3]["delta_ms"] >= -39.0      # held-tail legal bound (BUG-1)


def test_base_note_graph_maps_fever_timeline():
    from tests.trace_support import base_note_graph

    n = 6
    ts = np.asarray([0.0, 0.1, 0.2, 0.3, 0.4, 0.5], dtype=np.float32)
    mask = np.asarray([False, True, True, True, False, False])
    graph = base_note_graph(total_notes=n, timestamps=ts, is_fever_mask=mask)
    assert len(graph) == n
    assert all(g["note_result"] == "Perfect" for g in graph)  # base = no greats
    assert all(g["delta_ms"] == 0.0 for g in graph)
    assert [g["fever"] for g in graph] == [False, True, True, True, False, False]
    assert graph[2]["hit_time_ms"] == pytest.approx(200.0)


def test_base_note_graph_uses_timeline_frontier_trace_witness():
    n = 6
    ts = np.asarray([0.0, 0.1, 0.2, 0.3, 0.4, 0.5], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 2,
            "fever_start_note_index": 2,
            "activation_hit_offset_ms": 40.0,
            "fever_end_index": 5,
        }
    ]

    graph = timeline_frontier_note_graph(total_notes=n, timestamps=ts, frontier_trace=trace, note_types=np.ones(n, dtype=np.int16), timing_mode="precise")

    assert all(g["note_result"] == "Perfect" for g in graph)
    assert [g["fever"] for g in graph] == [False, False, True, True, True, False]
    assert -19.0 <= graph[2]["delta_ms"] <= 40.0 - FRAME_MARGIN_MS
    assert graph[2]["is_activation_witness"] is True


def test_base_note_graph_marks_fever_end_witness_with_cushion_cutoff():
    n = 6
    ts = np.asarray([0.0, 0.1, 0.2, 0.3, 0.4, 0.5], dtype=np.float32)
    trace = [
        {
            "section": 1,
            "activation_index": 2,
            "fever_start_note_index": 2,
            "activation_hit_offset_ms": 40.0,
            "fever_end_index": 5,
            "fever_window_end_ms": 440.0,
        }
    ]

    graph = timeline_frontier_note_graph(total_notes=n, timestamps=ts, frontier_trace=trace, note_types=np.ones(n, dtype=np.int16), timing_mode="precise")

    # Fever run is notes [2, 5); the last fevered note (4) is the fever-end witness, carrying the planned cutoff.
    assert [g["is_fever_end_witness"] for g in graph] == [False, False, False, False, True, False]
    assert graph[4]["fever_end_ms"] == pytest.approx(_press(graph[2]) + 200.0)
    assert graph[4]["fever"] is True
    assert graph[2]["is_activation_witness"] is True
    assert graph[2]["is_fever_end_witness"] is False
    assert graph[0]["fever_end_ms"] is None
    assert all("contributes_to_max_score" not in g for g in graph)


def test_base_delayed_activation_materializes_physical_chord_order():
    """A delayed base activation cannot leave its following chord sibling before it: the server consumes inputs by
    physical timestamp, and fever would move to the wrong note."""
    trace = [{
        "section": 1,
        "activation_index": 1,
        "fever_start_note_index": 1,
        "activation_hit_offset_ms": 40.0,
        "fever_end_index": 4,
        "fever_window_end_ms": 500.0,
    }]
    graph = timeline_frontier_note_graph(total_notes=4, timestamps=np.asarray([0.0, 0.1, 0.1, 0.3], dtype=np.float32), frontier_trace=trace, note_types=np.ones(4, dtype=np.int16), timing_mode="precise")

    assert _press(graph[2]) >= _press(graph[1])
    assert graph[1]["input_order"] < graph[2]["input_order"]
    assert [note["fever"] for note in graph] == [False, True, True, True]
    assert all(note["note_result"] == "Perfect" for note in graph)


def test_base_non_precise_activation_does_not_retime_chord():
    """The physical-order materializer is an exact no-op for canonical zero-ms replay."""
    from tests.trace_support import base_note_graph

    trace = [{
        "section": 1,
        "activation_index": 1,
        "fever_start_note_index": 1,
        "activation_hit_offset_ms": 0.0,
        "fever_end_index": 4,
        "fever_window_end_ms": 500.0,
    }]
    graph = timeline_frontier_note_graph(total_notes=4, timestamps=np.asarray([0.0, 0.1, 0.1, 0.3], dtype=np.float32), frontier_trace=trace, note_types=np.ones(4, dtype=np.int16), timing_mode="non-precise")

    assert [note["delta_ms"] for note in graph] == [0.0, 0.0, 0.0, 0.0]


def test_base_note_graph_matches_production_fever_timeline():
    """base fever mask is the production fever timeline's full per-note is_fever buffer."""
    from gear_optimizer.domain.fever_timeline import calculate_fever_timeline_indices
    from tests.trace_support import base_note_graph

    n = 130
    ts = (np.arange(n) * 0.1).astype(np.float32)
    buf = np.zeros(n, dtype=np.bool_)
    fever_mask_head, count_body_fever, count_body_normal, _act, _end = calculate_fever_timeline_indices(
        ts, n, 44, 2.084999942779541, buf
    )
    graph = base_note_graph(total_notes=n, timestamps=ts, is_fever_mask=buf)
    # body fever count in the reconstructed graph matches the production timeline body count
    body_fever_graph = sum(1 for g in graph if g["fever"] and g["note_index"] >= 100)
    assert body_fever_graph == int(count_body_fever)
    # head fever positions match the production head mask
    head_fever_graph = {g["note_index"] for g in graph if g["fever"] and g["note_index"] < 100}
    head_fever_mask = {i for i in range(min(n, 100)) if bool(fever_mask_head[i])}
    assert head_fever_graph == head_fever_mask


def test_fever_end_cluster_rejects_impossible_plus_560_ms():
    """Comfortable cutoff: fever does not constrain Perfect upper -> keep 0 ms (not cutoff-hit)."""
    from tests.trace_support import force_greats_note_graph

    n = 5
    ts = np.asarray([0.0, 1.0, 1.2, 1.4, 1.6], dtype=np.float32)
    trace = [{
        "section": 1, "activation_index": 1, "fever_end_index": 4,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": 1560.0,
    }]
    nt = np.ones(n, dtype=np.int16)
    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)

    assert g[3]["is_fever_end_witness"] is True
    assert g[3]["delta_ms"] == 0.0
    assert -20.0 < g[3]["delta_ms"] <= 40.0
    assert g[3]["delta_ms"] != pytest.approx(560.0)


def test_fever_end_cluster_barely_inside_decoy_delta():
    """A tight cutoff: a chord just before it keeps a frame margin inside, the activation on time."""
    cutoff = 61340.14382457733
    n = 4
    ts = np.asarray([0.0, 61.167, 61.339, 61.339], dtype=np.float32)
    trace = [{
        "section": 1, "activation_index": 0, "fever_end_index": 4,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": cutoff,
    }]
    nt = np.ones(n, dtype=np.int16)
    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)

    for i in (2, 3):
        assert g[i]["delta_ms"] >= -19.0
        assert _press(g[i]) <= _press(g[0]) + cutoff - FRAME_MARGIN_MS + 1e-6


def test_note_graph_displays_early_great_fever_end_tail(theoretical_windows):
    _note_graph_displays_early_great_fever_end_tail()


def test_precise_rejects_tight_note_graph_displays_early_great_fever_end_tail():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _note_graph_displays_early_great_fever_end_tail()


def _note_graph_displays_early_great_fever_end_tail():
    """Issue #68: Great-only fever-end claw-in must not collapse to Perfect-low."""
    from tests.trace_support import force_greats_note_graph

    n = 2
    # BUG-1: the earliest legal early-Great is now -94 (was -95). Widen the cutoff a couple ms from
    # the original knife-edge (which was reachable only at the now-illegal -95) so the note is a
    # genuinely-reachable early-Great -- the point of the test is that it is shown in the Great band,
    # not collapsed to the Perfect-low line.
    cutoff = 133120.0
    ts = np.asarray([0.0, 133.201996], dtype=np.float32)
    nt = np.ones(n, dtype=np.int16)
    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "perfect",
            "activation_hit_offset_ms": 40.0,
            "fever_window_end_ms": cutoff,
            "early_great_start": 1,
            "early_great_end": 2,
        }
    ]

    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)
    assert g[1]["fever"] is True
    assert g[1]["note_result"] == "Great"
    assert g[1]["delta_ms"] < -20.0           # in the Great band, NOT collapsed to Perfect-low
    assert g[1]["delta_ms"] >= -94.0          # BUG-1: earliest legal early-Great is -94, not -95
    assert g[1]["hit_time_ms"] + g[1]["delta_ms"] < cutoff
    assert g[1]["delta_ms"] != pytest.approx(-20.0)


def test_early_great_tail_accepts_submillisecond_strict_cutoff_interval():
    cutoff = 906.5
    timestamps = np.asarray([0.0, 1.0], dtype=np.float32)
    trace = [{
        "section": 1,
        "activation_index": 0,
        "fever_end_index": 2,
        "forced_start_index": 0,
        "forced_run_start_index": 0,
        "forced_run_count": 0,
        "activation_judgment": "perfect",
        "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": cutoff,
        "early_great_start": 1,
        "early_great_end": 2,
    }]

    graph = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=2,
        timestamps=timestamps,
        note_types=np.ones(2, dtype=np.int16),
    )

    delta = float(graph[1]["delta_ms"])
    assert graph[1]["note_result"] == "Great"
    assert -94.0 <= delta < -93.5
    assert float(graph[1]["hit_time_ms"]) + delta < cutoff


def test_note_graph_displays_early_great_fever_end_tail_held_tail():
    from tests.trace_support import force_greats_note_graph

    n = 2
    cutoff = 133108.764
    ts = np.asarray([0.0, 133.201996], dtype=np.float32)
    nt = np.asarray([1, 3], dtype=np.int16)  # held tail doubles early-Great floor
    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "perfect",
            "activation_hit_offset_ms": 40.0,
            "fever_window_end_ms": cutoff,
            "early_great_start": 1,
            "early_great_end": 2,
        }
    ]

    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)
    assert g[1]["note_result"] == "Great"
    assert g[1]["delta_ms"] > -190.0
    assert g[1]["delta_ms"] < -40.0


def test_note_graph_early_great_fever_end_fails_loud_beyond_floor():
    n = 2
    # The fever cutoff comes before the note's earliest Great.
    cutoff = 133201.996 - 96.0
    ts = np.asarray([0.0, 133.201996], dtype=np.float32)
    nt = np.ones(n, dtype=np.int16)
    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 2,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "perfect",
            "activation_hit_offset_ms": 40.0,
            "fever_window_end_ms": float(cutoff),
            "early_great_start": 1,
            "early_great_end": 2,
        }
    ]

    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)


def test_early_great_tail_uses_prior_perfect_endpoint_delta_for_monotonicity(theoretical_windows):
    _early_great_tail_uses_prior_perfect_endpoint_delta_for_monotonicity()


def test_precise_rejects_tight_early_great_tail_uses_prior_perfect_endpoint_delta_for_monotonicity():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _early_great_tail_uses_prior_perfect_endpoint_delta_for_monotonicity()


def _early_great_tail_uses_prior_perfect_endpoint_delta_for_monotonicity():
    from tests.trace_support import force_greats_note_graph

    n = 3
    cutoff = 1240.0
    ts = np.asarray([0.0, 1.250, 1.330], dtype=np.float32)
    nt = np.ones(n, dtype=np.int16)

    trace = [
        {
            "section": 1,
            "activation_index": 0,
            "fever_end_index": 3,
            "forced_start_index": 0,
            "forced_run_start_index": 0,
            "forced_run_count": 0,
            "activation_judgment": "perfect",
            "activation_hit_offset_ms": 40.0,
            "fever_window_end_ms": cutoff,
            "early_great_start": 2,
            "early_great_end": 3,
        }
    ]

    g = _exact_force_greats_note_graph(
        frontier_trace=trace,
        total_notes=n,
        timestamps=ts,
        note_types=nt,
    )

    assert g[1]["note_result"] == "Perfect"
    assert -20.0 < g[1]["delta_ms"] <= 40.0
    assert g[1]["hit_time_ms"] + g[1]["delta_ms"] < cutoff
    assert g[1]["delta_ms"] != 0.0

    assert g[2]["note_result"] == "Great"
    assert -95.0 < g[2]["delta_ms"] < -20.0
    assert g[2]["hit_time_ms"] + g[2]["delta_ms"] < cutoff

    assert g[1]["hit_time_ms"] + g[1]["delta_ms"] <= g[2]["hit_time_ms"] + g[2]["delta_ms"]


@pytest.mark.parametrize("start,great,kind,tied,count,delta", [
    (0, 0, 1, True, 1, -20.0 - FRAME_MARGIN_MS), (101, 101, 3, True, 1, -40.0 - FRAME_MARGIN_MS),
    (0, 1, 1, True, 1, 41.0), (0, 0, 1, False, 1, 41.0), (0, 0, 1, True, 2, 41.0),
])
def test_non_precise_early_great_only_precedes_first_perfect_in_tie(start, great, kind, tied, count, delta):
    n = max(start, great) + 3
    ts = np.arange(n, dtype=np.float64)
    if tied:
        ts[start + 1] = ts[start]
    nt = np.ones(n, dtype=np.int16)
    nt[great] = kind
    trace = [{"section": 1, "activation_index": n - 1, "fever_end_index": n,
              "forced_start_index": 0, "forced_run_start_index": great, "forced_run_count": count,
              "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0}]
    graph = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts,
                                         note_types=nt, timing_mode="non-precise")
    assert graph[great]["delta_ms"] == pytest.approx(delta)
    assert all(note["delta_ms"] == 0.0 for note in graph if note["note_result"] == "Perfect")


def _non_precise_forced_graph(ts_ms, lanes, note_types, forced):
    n = len(ts_ms)
    trace = [{"section": 1, "activation_index": n - 1, "fever_end_index": n,
              "forced_start_index": 0, "forced_run_start_index": forced[0], "forced_run_count": len(forced),
              "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0}]
    return _exact_force_greats_note_graph(
        frontier_trace=trace, total_notes=n, timestamps=np.asarray(ts_ms, dtype=np.float64) / 1000.0,
        note_types=np.asarray(note_types, dtype=np.int16), lanes=np.asarray(lanes, dtype=np.int32),
        timing_mode="non-precise",
    )


@pytest.mark.parametrize("ts_ms,lanes,note_types,forced,early", [
    # A held tail's late release (+81) would follow its lane's next press, a tie's leading Great early (Back Out (Hard)).
    ([0, 300, 395, 395, 1000, 1500], [1, 1, 1, 2, 3, 4], [2, 3, 1, 1, 1, 1], range(3), {1: -40.0 - FRAME_MARGIN_MS, 2: -20.0 - FRAME_MARGIN_MS}),
    # A held tail's late release (+81) would follow the next note's Perfect in the combo ramp (Devotion (Hard)).
    ([0, 198, 273, 1000, 1500], [1, 1, 4, 3, 2], [2, 3, 1, 1, 1], range(2), {1: -40.0 - FRAME_MARGIN_MS}),
    # The same with the hold's head too close to move the tail alone: the head moves with it.
    ([150, 198, 273, 1000, 1500], [1, 1, 4, 3, 2], [2, 3, 1, 1, 1], range(2), {0: -20.0 - FRAME_MARGIN_MS, 1: -40.0 - FRAME_MARGIN_MS}),
])
def test_non_precise_late_great_that_must_precede_an_input_is_planned_early(ts_ms, lanes, note_types, forced, early):
    graph = _non_precise_forced_graph(ts_ms, lanes, note_types, forced)
    for index in forced:
        assert graph[index]["delta_ms"] == pytest.approx(early.get(index, 81.0 if note_types[index] == 3 else 41.0))
    inputs = [note["hit_time_ms"] + note["delta_ms"] for note in graph]
    assert sorted(range(len(graph)), key=lambda i: (inputs[i], i)) == list(range(len(graph)))


def test_non_precise_tail_great_goes_early_past_its_head():
    # The held tail's Great must precede the Perfect at 130 ms and its head is a Perfect 60 ms before it: its early release
    # keeps after that press, and a hold's release may share its press's frame.
    graph = _non_precise_forced_graph([0, 60, 130, 1000, 1500], [1, 1, 4, 3, 2], [2, 3, 1, 1, 1], range(1, 2))
    assert [note["delta_ms"] for note in graph] == [0.0, pytest.approx(-40.0 - FRAME_MARGIN_MS), 0.0, 0.0, 0.0]


def test_non_precise_note_graph_does_not_apply_fever_end_guidance():
    """non-precise mode must not inherit Perfect-window guidance deltas (issue #66)."""
    from tests.trace_support import (
        base_note_graph,
        force_greats_note_graph,
    )

    cutoff = 61340.14382457733
    n = 4
    ts = np.asarray([0.0, 61.167, 61.339, 61.339], dtype=np.float32)
    trace_with_tight_fever_end = [{
        "section": 1, "activation_index": 0, "fever_start_note_index": 0, "fever_end_index": 4,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": cutoff,
    }]
    nt = np.ones(n, dtype=np.int16)

    fg_graph = force_greats_note_graph(
        frontier_trace=trace_with_tight_fever_end,
        total_notes=n,
        timestamps=ts,
        note_types=nt, lanes=np.arange(n, dtype=np.int32), timing_mode="non-precise",
        perfect_time=0,
    )
    assert all(note["delta_ms"] in (0.0, None) for note in fg_graph)
    assert fg_graph[0]["is_activation_witness"] is False

    pw_graph = _exact_force_greats_note_graph(
        frontier_trace=trace_with_tight_fever_end,
        total_notes=n,
        timestamps=ts,
        note_types=nt,
        timing_mode="precise",
    )
    assert pw_graph[2]["delta_ms"] != 0.0 or pw_graph[0]["delta_ms"] != 0.0

    base_graph = timeline_frontier_note_graph(total_notes=n, timestamps=ts, frontier_trace=trace_with_tight_fever_end, note_types=nt, timing_mode="non-precise")
    assert all(note["delta_ms"] in (0.0, None) for note in base_graph)
    assert base_graph[0]["is_activation_witness"] is False


def test_fever_end_cluster_same_chart_time_keeps_its_chart_time_when_it_can():
    n = 8
    cutoff = 1240.0
    ts = np.asarray([0.0, 0.2, 0.4, 0.6, 1.220, 1.220, 1.4, 1.6], dtype=np.float32)
    trace = [{
        "section": 1, "activation_index": 3, "fever_end_index": 6,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": cutoff,
    }]
    nt = np.ones(n, dtype=np.int16)
    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)

    assert g[5]["is_fever_end_witness"] is True
    assert g[4]["delta_ms"] == g[5]["delta_ms"] == 0.0
    assert _press(g[5]) <= g[5]["fever_end_ms"] - FRAME_MARGIN_MS


def test_fever_end_cluster_held_tail_intersection():
    from tests.trace_support import force_greats_note_graph

    n = 7
    cutoff = 1230.0
    ts = np.asarray([0.0, 0.2, 0.4, 0.6, 1.220, 1.220, 1.5], dtype=np.float32)
    trace = [{
        "section": 1, "activation_index": 3, "fever_end_index": 6,
        "forced_start_index": 0, "forced_run_start_index": 0, "forced_run_count": 0,
        "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": cutoff,
    }]
    nt = np.asarray([1, 1, 1, 1, 1, 3, 1], dtype=np.int16)
    g = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=n, timestamps=ts, note_types=nt)

    shared = g[5]["delta_ms"]
    assert g[4]["delta_ms"] == pytest.approx(shared)
    assert shared > -20.0
    assert shared <= 40.0
    assert g[5]["delta_ms"] > -40.0
    assert g[5]["delta_ms"] <= 80.0




def test_fever_end_decoy_replay_at_cluster_delta_keeps_sequential_fever(theoretical_windows):
    _fever_end_decoy_replay_at_cluster_delta_keeps_sequential_fever()


def test_precise_rejects_tight_fever_end_decoy_replay_at_cluster_delta_keeps_sequential_fever():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _fever_end_decoy_replay_at_cluster_delta_keeps_sequential_fever()


def _fever_end_decoy_replay_at_cluster_delta_keeps_sequential_fever():
    from gear_optimizer.chart import load_chart
    from tests.trace_support import phase_replays
    from tools.verify.game_sim import NoteChart, Press, _fever_decay_rate, replay_schedule
    from tools.verify.loadout_oracle_replay import _statsdict_for_oracle
    from tools.verify.verify_fg_game_oracle import score_from_game_source

    chart = load_chart("Data/Normal/Decoy World VIP by INTERCOM feat Park Avenue [Monstercat].txt")
    # T1 version of the T5 build 119a8004344fe7ce725553ca3a74e28f, with +5 Rush.
    stats = {"Rush": 718, "Vibe": 158, "Perfect Points": 112, "Combo Multiplier": 66,
             "Fever Multiplier": 76, "Fever Fill Rate": 49, "Fever Time": 52}
    gear, colors = _statsdict_for_oracle(stats, chart.primary, chart.secondary)
    # GearStats.get_powerbar_base_decay_time_seconds applies the decay rate once.
    seconds = chart.last_note_time + 1
    duration = seconds * _fever_decay_rate(gear) * 1000
    sections = stored_sections([
        dict(section=1, activation_index=48, activation_judgment="late_great", activation_hit_offset_ms=180,
             forced_run_start_index=0, forced_run_count=2, fever_end_index=184, fever_duration_ms=duration),
        dict(section=2, activation_index=232, activation_hit_offset_ms=20, forced_start_index=185,
             preactivation_order=[*range(185, 204), 205, 204, *range(206, 232)],
             fever_end_index=385, fever_duration_ms=duration),
    ], chart.timestamps)
    for section in sections:
        chart_ms = round(chart.timestamps[section["activation_index"]] * 1000)
        section["fever_window_end_ms"] = chart_ms + section["activation_hit_offset_ms"] + duration
    plan = production.force_greats_plan(
        frontier_trace=sections, total_notes=chart.total_notes, timestamps=chart.timestamps,
        lanes=chart.lanes, note_types=chart.note_types, timing_mode=PRECISE, perfect_time=0,
    )

    # Both taps at 61,339 ms have to land early. The first outside note adds no fill.
    hits = plan.hit_ms + plan.delta
    assert plan.fever_ends[183] == pytest.approx(hits[48] + duration)
    assert plan.delta[182] == plan.delta[183]
    assert -20 < plan.delta[183] < 0
    assert hits[183] < plan.fever_ends[183] <= hits[184]
    indices = np.arange(chart.total_notes)
    fever = ((48 <= indices) & (indices < 184)) | (indices >= 232)
    great = np.isin(indices, [0, 1, 48])
    np.testing.assert_array_equal(plan.fever, fever)
    np.testing.assert_array_equal(plan.great, great)
    expected = score_from_game_source(
        stats=stats, primary_color="Rush", secondary_color="Vibe", fever_mask=fever, great_mask=great,
    )
    assert expected == 8_147_726

    replay = replay_schedule(
        NoteChart(plan.hit_ms.tolist(), chart.lanes.tolist(), chart.note_types.tolist()), gear, colors,
        [Press(chart.lanes[i], hits[i], chart.note_types[i] == 3) for i in np.argsort(plan.input_order)],
        dict(hitCount=chart.total_notes, hitObjectsCount=chart.total_notes - chart.long_notes, lastNoteTimeSec=seconds),
    )
    assert replay.score == expected
    assert len(replay.registered) == chart.total_notes
    for hit in replay.registered:
        assert hit.fever == fever[hit.note_index]
        assert hit.result == ("great" if great[hit.note_index] else "perfect")

    # At 60 Hz the activation can arrive after +190 and become an Okay.
    # The JS reference independently scores that sequence at 8,129,042.
    outcomes = set()
    for play in phase_replays(chart, stats, 0, plan.delta):
        assert (play.perfect, play.miss, play.forged) == (382, 0, 0)
        outcomes.add((play.great, play.okay, play.score, play.max_combo))
        expected_fever = fever.copy()
        expected_fever[48] = play.okay == 0
        assert play.fever_positions == np.flatnonzero(expected_fever).tolist()
    assert outcomes == {(3, 0, expected, 385), (2, 1, 8_129_042, 384)}


def test_note_graph_lower_edges_are_reachable_not_the_exclusive_edge():
    """BUG-1 regression: the note-graph endpoint-early bounds must be the earliest REACHABLE hit
    (exclusive edge + 1ms), never the edge value itself. The engine judge is strict-`>`, so a hit at
    exactly the perfect-lower (-20/-40) is a Great and at the great-lower (-95/-190) is an Okay --
    replaying those through the oracle would certify illegal timings. Keep in lockstep with the
    production timing_envelope.py floor builders."""
    # Perfect lower bound: earliest reachable Perfect is -19 (tap) / -39 (tail), NOT -20 / -40.
    p_tap_lo, p_tap_hi = judgment_bounds(1).perfect
    p_tail_lo, p_tail_hi = judgment_bounds(2).perfect
    assert p_tap_lo == -19 and p_tail_lo == -39, (p_tap_lo, p_tail_lo)
    assert p_tap_hi == 40 and p_tail_hi == 80, (p_tap_hi, p_tail_hi)   # upper edge inclusive, unchanged
    assert p_tap_lo > -20 and p_tail_lo > -40                          # strictly past the exclusive edge

    # Early-Great lower bound: earliest reachable early-Great is -94 (tap) / -189 (tail), NOT -95 / -190.
    g_tap_lo, g_tap_hi = judgment_bounds(1).early_great
    g_tail_lo, g_tail_hi = judgment_bounds(2).early_great
    assert g_tap_lo == -94 and g_tail_lo == -189, (g_tap_lo, g_tail_lo)
    assert g_tap_lo > -95 and g_tail_lo > -190                         # strictly past the exclusive edge
    # Early-Great-only region tops out at the latest legal early-Great (-20 / -40, inclusive), a full
    # ms below the Perfect-low (-19 / -39): a visible gap, and never overlapping the Perfect band.
    assert g_tap_hi == -20 and g_tail_hi == -40, (g_tap_hi, g_tail_hi)
    assert g_tap_hi < p_tap_lo and g_tail_hi < p_tail_lo


def test_preemptor_delay_reaches_partners_behind_delayed_sibling() -> None:
    """Regression (Aurora 47,502,676 witness): press times are not monotone over chart order once a witness is delayed.
    The chord partners behind a delayed same-time forced Great must still wait for the activation, or they steal the fill
    crossing, and a note past every reach stays on time."""
    ts = np.asarray([96.017, 96.017, 96.180, 96.180, 97.0], dtype=np.float64)
    trace = [{"section": 1, "activation_index": 0, "fever_end_index": 5, "forced_start_index": 0,
              "forced_run_start_index": 0, "forced_run_count": 2, "activation_judgment": "late_great",
              "activation_hit_offset_ms": 189.999, "preactivation_order": []}]
    graph = _exact_force_greats_note_graph(frontier_trace=trace, total_notes=5, timestamps=ts, note_types=np.ones(5, dtype=np.int16))

    for index in (1, 2, 3):
        assert _press(graph[index]) >= _press(graph[0])
    assert graph[2]["delta_ms"] <= 40.0 and graph[3]["delta_ms"] <= 40.0  # stays a legal Perfect
    assert graph[4]["delta_ms"] == 0.0


def test_persisted_activation_schedule_orders_cross_lane_followers_after_activation():
    trace = [{"section": 1, "activation_index": 0, "fever_end_index": 2, "forced_start_index": 0, "preactivation_order": [],
              "activation_judgment": "late_great", "activation_hit_offset_ms": 190.0}]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace, total_notes=2, timestamps=np.asarray([1.0, 1.16]), note_types=np.ones(2, dtype=np.int16),
        lanes=np.asarray([1, 2], dtype=np.int32),
    )

    assert graph[0]["input_order"] < graph[1]["input_order"]
    assert _press(graph[1]) >= _press(graph[0]) + FRAME_MARGIN_MS


def test_persisted_activation_schedule_jointly_fits_same_time_boundary_and_prefix(theoretical_windows):
    _persisted_activation_schedule_jointly_fits_same_time_boundary_and_prefix()


def test_precise_rejects_tight_persisted_activation_schedule_jointly_fits_same_time_boundary_and_prefix():
    with pytest.raises(UnplayableTrace, match="frame clearance"):
        _persisted_activation_schedule_jointly_fits_same_time_boundary_and_prefix()


def _persisted_activation_schedule_jointly_fits_same_time_boundary_and_prefix():
    trace = [{"section": 1, "activation_index": 3, "fever_end_index": 4, "forced_start_index": 1,
              "forced_run_start_index": 1, "forced_run_count": 1, "preactivation_order": [1, 2],
              "activation_judgment": "perfect", "activation_hit_offset_ms": 0.0}]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace, total_notes=4, timestamps=np.asarray([1.0, 1.0, 1.0, 1.1]),
        note_types=np.asarray([3, 1, 2, 1], dtype=np.int16), lanes=np.asarray([0, 1, 2, 3], dtype=np.int32),
    )

    assert [note["input_order"] for note in graph] == [0, 1, 2, 3]
    presses = [_press(note) for note in graph]
    assert presses == sorted(presses)
    assert graph[1]["note_result"] == "Great" and -94.0 <= graph[1]["delta_ms"] < -20.0
    assert graph[0]["delta_ms"] >= -39.0
    assert graph[2]["delta_ms"] == 0.0


def test_persisted_activation_schedule_chains_postactivation_notes_per_lane():
    trace = [{"section": 1, "activation_index": 0, "fever_end_index": 3, "forced_start_index": 0, "preactivation_order": [],
              "forced_run_start_index": 0, "forced_run_count": 2, "activation_judgment": "late_great",
              "activation_hit_offset_ms": 100.0}]
    graph = _exact_force_greats_note_graph(
        frontier_trace=trace, total_notes=3, timestamps=np.asarray([1.0, 1.0, 1.137]), note_types=np.ones(3, dtype=np.int16),
        lanes=np.asarray([1, 2, 3], dtype=np.int32),
    )

    assert graph[0]["input_order"] < graph[1]["input_order"]
    assert graph[0]["input_order"] < graph[2]["input_order"]
    assert _press(graph[2]) >= _press(graph[0]) + FRAME_MARGIN_MS


def test_physical_replay_validates_exact_surface_and_event_time_fever() -> None:
    from gear_optimizer.trace.physical_replay import (
        validate_force_greats_physical_replay,
    )
    from gear_optimizer.domain.frontier_types import FgResponseSurface

    trace = [{
        "section": 1,
        "activation_index": 0,
        "fever_end_index": 2,
        "forced_start_index": 0,
        "forced_run_start_index": 0,
        "forced_run_count": 0,
        "activation_judgment": "perfect",
        "activation_hit_offset_ms": 0.0,
        "fever_window_end_ms": 10_000.0,
        "fever_duration_ms": 10_000.0,
        "activation_schedule_schema_version": 1,
        "preactivation_order": [],
        "preactivation_lane_prefixes": [
            {"lane": 0, "count": 0},
            {"lane": 1, "count": 0},
        ],
        "preactivation_fill_half_units": 0,
        "preactivation_event_count": 0,
        "preactivation_great_count": 0,
    }]
    replay = validate_force_greats_physical_replay(
        frontier_trace=stored_sections(trace, np.asarray([0.0, 0.1], dtype=np.float32)),
        surface=FgResponseSurface(3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        timestamps=np.asarray([0.0, 0.1], dtype=np.float32),
        note_types=np.ones(2, dtype=np.int16),
        lanes=np.asarray([0, 1], dtype=np.int32),
        fever_fill_denominator=1.0,
        real_fever_time=10.0,
        timing_mode="precise",
        perfect_time=0,
    )
    assert replay.event_order == (0, 1)
    assert replay.fever_mask == (True, True)


def test_physical_replay_preserves_exact_body_cross_lane_prefix_swap() -> None:
    from gear_optimizer.trace.physical_replay import (
        validate_force_greats_physical_replay,
    )
    from gear_optimizer.domain.frontier_types import FgResponseSurface

    n = 104
    timestamps = np.concatenate(
        (np.arange(100, dtype=np.float32) * np.float32(0.001), np.full(4, 0.1, np.float32))
    )
    lanes = np.arange(10_000, 10_000 + n, dtype=np.int32)
    lanes[100:] = np.asarray([2_000, 2_001, 2_002, 2_001], dtype=np.int32)
    preactivation_order = [*range(100), 101, 103]
    lane_prefixes = [
        *({"lane": int(lanes[index]), "count": 1} for index in range(100)),
        {"lane": 2_000, "count": 0},
        {"lane": 2_001, "count": 2},
        {"lane": 2_002, "count": 0},
    ]
    trace = [{
        "section": 1,
        "activation_index": 102,
        "fever_end_index": 104,
        "forced_start_index": 0,
        "forced_run_start_index": 104,
        "forced_run_count": 0,
        "activation_judgment": "perfect",
        "activation_hit_offset_ms": 20.0,
        "fever_window_end_ms": 1_140.0,
        "fever_duration_ms": 1_000.0,
        "activation_schedule_schema_version": 1,
        "preactivation_order": preactivation_order,
        "preactivation_lane_prefixes": lane_prefixes,
        "preactivation_fill_half_units": 204,
        "preactivation_event_count": 102,
        "preactivation_great_count": 0,
    }]

    replay = validate_force_greats_physical_replay(
        frontier_trace=stored_sections(trace, timestamps),
        surface=FgResponseSurface(0, 0, 0, 0, 0, 0, 0, 0, 2, 0, 0),
        timestamps=timestamps,
        note_types=np.ones(n, dtype=np.int16),
        lanes=lanes,
        fever_fill_denominator=102.5,
        real_fever_time=1.0,
        timing_mode="precise",
        perfect_time=0,
    )

    assert replay.event_order[-4:] == (101, 103, 102, 100)
    assert replay.fever_mask[100:] == (True, False, True, False)


def test_physical_replay_models_one_wasted_exit_hit_without_frame_extension() -> None:
    from gear_optimizer.trace.physical_replay import (
        _PERFECT_CODE,
        _REPLAY_OK,
        _fever_walk,
    )

    fever = np.zeros(4, dtype=np.int8)
    status = _fever_walk(
        np.arange(4, dtype=np.int64),
        np.asarray([0.0, 100.0, 1_200.0, 1_300.0]),
        np.full(4, _PERFECT_CODE, dtype=np.int8),
        2.0,
        1.0,
        fever,
    )
    assert status == _REPLAY_OK
    assert fever.tolist() == [0, 1, 0, 0]


def test_oracle_uses_the_scheduled_activation_and_checks_the_early_great_hit():
    from tools.verify.verify_fg_game_oracle import measured_legality_checks

    # The proposed activation at 1010 ms closes fever before the second note
    # can be a Great. Scheduling the activation at 1030 ms admits its 1120 ms hit.
    trace = [{"activation_index": 0, "activation_judgment": "perfect", "activation_hit_ms": 1010,
              "activation_hit_offset_ms": 10, "activation_hit_window_lower_ms": 1000,
              "activation_hit_window_upper_ms": 1040, "fever_duration_ms": 100, "fever_window_end_ms": 1110,
              "early_great_start": 1, "early_great_end": 2}]

    def verify(activation, hit):
        return measured_legality_checks(
            trace=trace, chart_ms=np.array([1000, 1210]), scheduled_ms=np.array([activation, hit]),
            note_types=np.array([1, 1]), fever_mask=np.array([True, True]), great_mask=np.array([False, True]),
        )

    assert verify(1030, 1120)["early_tail_notes"] == 1
    with pytest.raises(ValueError, match="early-Great note"):
        verify(1010, 1120)
    with pytest.raises(ValueError, match="early-Great note"):
        verify(1030, 1130)
    with pytest.raises(ValueError, match="outside its witness"):
        verify(1041, 1120)


@pytest.mark.parametrize(("note_type", "scale"), [(1, 1), (3, 2)])
def test_game_oracle_perfect_lower_edge_is_exclusive(note_type, scale):
    from tools.verify.verify_fg_game_oracle import measured_legality_checks

    def verify(delta):
        section = dict(activation_index=0, activation_judgment="perfect", activation_hit_offset_ms=delta,
                       activation_hit_ms=1000 + delta, activation_hit_window_lower_ms=900,
                       activation_hit_window_upper_ms=1100)
        measured_legality_checks(
            trace=[section], chart_ms=np.array([1000]), scheduled_ms=np.array([1000 + delta]),
            note_types=np.array([note_type]), fever_mask=np.array([True]), great_mask=np.array([False]),
        )

    verify(-20 * scale + 1)
    verify(40 * scale)
    with pytest.raises(ValueError, match="Perfect window"):
        verify(-20 * scale)


@pytest.mark.parametrize("kind, scale", [(1, 1), (3, 2)])
def test_game_oracle_checks_scheduled_hits_even_without_an_early_great(kind, scale):
    from tools.verify.verify_fg_game_oracle import measured_legality_checks

    # The proposed midpoint is legal. Moving the actual input across either
    # edge must fail even when the trace contains no early-Great extension.
    def check(offset, **kwargs):
        measured_legality_checks(
            trace=[dict(activation_index=0, activation_judgment="perfect", activation_hit_offset_ms=0,
                        activation_hit_ms=1000, activation_hit_window_lower_ms=900, activation_hit_window_upper_ms=1200)],
            chart_ms=np.array([1000]), scheduled_ms=np.array([1000 + offset]), note_types=np.array([kind]),
            fever_mask=np.array([True]), great_mask=np.array([False]), **kwargs,
        )

    check(40 * scale)
    for offset in (-20 * scale, 40 * scale + 1):
        with pytest.raises(ValueError, match="scheduled"):
            check(offset)
    check(60 * scale, perfect_time=40)
