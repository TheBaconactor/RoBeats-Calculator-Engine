"""Hand-written trace sections in the store's full schema: a test names only the fields it is about."""

from __future__ import annotations

import numpy as np

from gear_optimizer.trace import note_graph as production
from gear_optimizer.trace.note_graph import base_note_graph  # noqa: F401  (the tests import the graph API from here)


def stored_sections(frontier_trace, timestamps):
    """The sections as a solve stores them: a section's activation hits default to its witnessed hit, its schedule to
    chart order and its cutoff to the first note past its fever."""
    chart_ms = np.asarray(timestamps, dtype=np.float64).reshape(-1) * 1000.0
    n = int(chart_ms.shape[0])
    sections = []
    for source in frontier_trace:
        row = dict(source)
        activation = int(row["activation_index"])
        offset = float(row.get("activation_hit_offset_ms") or 0.0)
        hit_ms = float(chart_ms[activation]) + offset
        center = float(row.get("activation_hit_ms") or hit_ms)
        row["activation_hit_offset_ms"] = offset
        row.setdefault("section", 0)
        row.setdefault("activation_judgment", "perfect")
        for side in ("lower", "upper"):
            edge = row.get(f"activation_hit_offset_{side}_ms")
            window = center if edge is None else float(chart_ms[activation]) + float(edge)
            row.setdefault(f"activation_hit_window_{side}_ms", window)
        row.setdefault("forced_start_index", 0)
        row.setdefault("forced_run_start_index", -1)
        row.setdefault("forced_run_count", 0)
        row.setdefault("early_great_start", -1)
        row.setdefault("early_great_end", -1)
        row.setdefault("preactivation_order", list(range(int(row["forced_start_index"]), activation)))
        if row.get("fever_window_end_ms") is None:
            fever_end = int(row.get("fever_end_index", n))
            in_chart = 0 <= fever_end < n
            row["fever_window_end_ms"] = (
                float(chart_ms[fever_end]) if in_chart else max(hit_ms + 1.0, float(chart_ms[-1]) + 1000.0)
            )
        row.setdefault("fever_duration_ms", float(row["fever_window_end_ms"]) - hit_ms)
        sections.append(row)
    return sections


def perfect_notes(total_notes, timestamps):
    """A chart's notes, each a Perfect on its chart time."""
    return base_note_graph(total_notes=total_notes, timestamps=timestamps, is_fever_mask=[False] * total_notes)


def columns_of(notes):
    """A plan's note columns from notes as a graph writes them; a hand-written note names only what a test is about."""
    n = len(notes)
    plan = production._empty_plan(np.zeros(n))
    for position, note in enumerate(notes):
        index = note.get("note_index", position)
        plan.hit_ms[index] = note.get("hit_time_ms", 0.0)
        plan.delta[index] = note.get("delta_ms", 0.0)
        plan.great[index] = note.get("note_result") == "Great"
        plan.fever[index] = bool(note.get("fever", False))
        plan.activation_witness[index] = note.get("is_activation_witness", False)
        plan.section[index] = note.get("section", 0)
        plan.input_order[index] = note.get("input_order", index)
        if note.get("is_fever_end_witness"):
            plan.fever_ends[index] = note["fever_end_ms"]
    return plan


def reconcile_base_note_graph(graph, *, response_surface):
    production.reconcile_base_plan(columns_of(graph), response_surface)


def reconcile_force_greats_note_graph(graph, **surface):
    production.reconcile_force_greats_plan(columns_of(graph), **surface)


def force_greats_note_graph(
    *, frontier_trace, timestamps, total_notes, note_types=None, lanes=None, timing_mode="precise", perfect_time=0
):
    return production.force_greats_note_graph(
        frontier_trace=stored_sections(frontier_trace, timestamps),
        timestamps=timestamps,
        total_notes=total_notes,
        note_types=np.zeros(total_notes, dtype=np.int32) if note_types is None else note_types,
        lanes=np.arange(total_notes, dtype=np.int32) if lanes is None else lanes,
        timing_mode=timing_mode,
        perfect_time=perfect_time,
    )


def timeline_frontier_note_graph(
    *, frontier_trace, timestamps, total_notes, note_types=None, lanes=None, timing_mode="precise", perfect_time=0
):
    return production.timeline_frontier_note_graph(
        frontier_trace=stored_sections(frontier_trace, timestamps),
        timestamps=timestamps,
        total_notes=total_notes,
        note_types=np.zeros(total_notes, dtype=np.int32) if note_types is None else note_types,
        lanes=np.arange(total_notes, dtype=np.int32) if lanes is None else lanes,
        timing_mode=timing_mode,
        perfect_time=perfect_time,
    )


def phase_replays(chart, stats, perfect_time, offsets):
    """Replay every 60 Hz phase boundary and each open interval between boundaries."""
    from gear_optimizer.core.time_quantize import quantize_to_int_ms
    from tools.verify.frame_play import Plan, play

    # In thirds of a millisecond one frame spans 50 units. Server clock
    # floors change on integer ms and fractional presses add their own cuts.
    presses = quantize_to_int_ms(chart.timestamps) + offsets
    edges = np.unique(np.r_[np.arange(51), (presses * 3) % 50])
    ticks = 50 * np.arange(-60, round(chart.last_note_time * 60) + 120)
    for phase in np.r_[edges[:-1], (edges[:-1] + edges[1:]) / 2]:
        yield play(chart, stats, perfect_time, Plan(offsets), (ticks + phase) / 3)
