from __future__ import annotations

from pathlib import Path

import numpy as np

from tests.trace_support import phase_replays
from gear_optimizer.chart import load_chart
from gear_optimizer.domain.timing_envelope import fever_axes, time_song
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.domain.fever_timeline import (
    calculate_fever_timeline_indices,
    calculate_fever_timeline_surface_grid,
    intern_fixed_timing_surfaces,
)


def _timeline_transitions(fn) -> list[int]:
    # Boundary from In Time (Hard): the old on-disk Numba kernel kept four same-time events in
    # fever even though the current source formula ends before their 56.752s timestamp.
    timestamps = np.asarray(
        [20.163] * 133
        + [56.597] * 365
        + [56.752] * 4
        + [56.907 + i * 0.155 for i in range(688)],
        dtype=np.float32,
    )
    mask = np.zeros(timestamps.size, dtype=np.bool_)
    # 133 Perfects fill the bar; fever lasts 36.5767729088601 s (the song's fill and duration at those stats).
    fn(timestamps, int(timestamps.size), 133, 36.5767729088601, mask)
    return np.flatnonzero(mask[1:] != mask[:-1]).tolist()


def test_cached_fever_kernel_matches_current_python_formula() -> None:
    assert _timeline_transitions(calculate_fever_timeline_indices) == _timeline_transitions(
        calculate_fever_timeline_indices.py_func
    )


def test_batched_surface_grid_matches_every_canonical_scalar_cell() -> None:
    timestamps = np.round(np.arange(137, dtype=np.float32) * np.float32(0.137), 4)
    fever_durations = np.asarray([1.0, 2.3, 3.7, 5.9])
    fill_notes = np.asarray([3, 6, 10, 15, 21], dtype=np.int64)
    shape = (len(fever_durations), len(fill_notes))
    body_fever = np.zeros(shape, dtype=np.int32)
    body_normal = np.zeros(shape, dtype=np.int32)
    mask_words = np.full((*shape, 4), np.iinfo(np.uint32).max, dtype=np.uint32)
    activations = np.zeros(shape, dtype=np.int32)
    last_end = np.zeros(shape, dtype=np.int32)

    calculate_fever_timeline_surface_grid(timestamps, len(timestamps), fever_durations, fill_notes, (body_fever, body_normal, mask_words, activations, last_end))

    mask_buffer = np.zeros(len(timestamps), dtype=np.bool_)
    for ft_idx, duration in enumerate(fever_durations):
        for ff_idx, fill in enumerate(fill_notes):
            head, scalar_fever, scalar_normal, scalar_activations, scalar_last_end = (
                calculate_fever_timeline_indices(timestamps, len(timestamps), int(fill), float(duration), mask_buffer)
            )
            scalar_words = np.zeros(4, dtype=np.uint32)
            for note_idx in np.flatnonzero(head):
                scalar_words[note_idx // 32] |= np.uint32(1) << np.uint32(note_idx % 32)
            assert body_fever[ft_idx, ff_idx] == scalar_fever
            assert body_normal[ft_idx, ff_idx] == scalar_normal
            assert activations[ft_idx, ff_idx] == scalar_activations
            assert last_end[ft_idx, ff_idx] == scalar_last_end
            np.testing.assert_array_equal(mask_words[ft_idx, ff_idx], scalar_words)


def test_batched_surface_grid_handles_duplicate_axes_and_short_charts() -> None:
    fever_durations = np.asarray([1.5, 1.5, 3.2, 3.2, 5.0])
    fill_notes = np.asarray([4, 4, 9, 9, 15], dtype=np.int64)
    shape = (len(fever_durations), len(fill_notes))
    for n in (0, 47, 100, 145):
        timestamps = np.round(np.arange(n, dtype=np.float32) * np.float32(0.11), 4)
        body_fever = np.zeros(shape, dtype=np.int32)
        body_normal = np.zeros(shape, dtype=np.int32)
        mask_words = np.zeros((*shape, 4), dtype=np.uint32)
        activations = np.zeros(shape, dtype=np.int32)
        last_end = np.zeros(shape, dtype=np.int32)
        calculate_fever_timeline_surface_grid(
            timestamps, n, fever_durations, fill_notes, (body_fever, body_normal, mask_words, activations, last_end)
        )
        mask_buffer = np.zeros(n, dtype=np.bool_)
        for ft_idx, duration in enumerate(fever_durations):
            for ff_idx, fill in enumerate(fill_notes):
                head, bf, bn, act, lfe = calculate_fever_timeline_indices(
                    timestamps, n, int(fill), float(duration), mask_buffer
                )
                scalar_words = np.zeros(4, dtype=np.uint32)
                for note_idx in np.flatnonzero(head):
                    scalar_words[note_idx // 32] |= np.uint32(1) << np.uint32(note_idx % 32)
                assert (body_fever[ft_idx, ff_idx], body_normal[ft_idx, ff_idx]) == (bf, bn)
                assert (activations[ft_idx, ff_idx], last_end[ft_idx, ff_idx]) == (act, lfe)
                np.testing.assert_array_equal(mask_words[ft_idx, ff_idx], scalar_words)


def test_intern_fixed_timing_surfaces_matches_ft_major_first_cell_order() -> None:
    timestamps = np.round(np.arange(180, dtype=np.float32) * np.float32(0.12), 4)
    fever_durations = np.linspace(1.0, 6.0, 20)
    fill_notes = np.arange(5, 25, dtype=np.int64)
    shape = (len(fever_durations), len(fill_notes))
    body_fever = np.zeros(shape, dtype=np.int32)
    body_normal = np.zeros(shape, dtype=np.int32)
    mask_words = np.zeros((*shape, 4), dtype=np.uint32)
    activations = np.zeros(shape, dtype=np.int32)
    last_end = np.zeros(shape, dtype=np.int32)
    calculate_fever_timeline_surface_grid(
        timestamps, len(timestamps), fever_durations, fill_notes,
        (body_fever, body_normal, mask_words, activations, last_end),
    )
    offsets, pool_bf, pool_masks, pool_used = intern_fixed_timing_surfaces(
        body_fever, mask_words, activations, last_end, 1024
    )
    flat = np.column_stack((
        body_fever.reshape(-1),
        mask_words.reshape(-1, 4),
        activations.reshape(-1),
        last_end.reshape(-1),
    ))
    _, first_idx, inverse = np.unique(flat, axis=0, return_index=True, return_inverse=True)
    order = np.argsort(first_idx)
    rank = np.empty_like(order)
    rank[order] = np.arange(order.size)
    first_cells = first_idx[order]
    assert pool_used == int(order.size)
    np.testing.assert_array_equal(offsets, rank[inverse].reshape(shape).astype(np.int32))
    np.testing.assert_array_equal(pool_bf, body_fever.reshape(-1)[first_cells])
    np.testing.assert_array_equal(pool_masks, mask_words.reshape(-1, 4)[first_cells])


def test_first_hit_fever_matches_server_at_each_frame_phase():
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.solver.scoring.exact_rescore import score_stats_fixed_timing_exact

    chart = load_chart(Path("Data/Normal/Welcome to Monday Night (DebugFill 1) by debug.txt"))
    song = time_song(chart, "non-precise")
    curves = stat_curves()
    durations, fills = fever_axes(chart.total_notes, chart.long_notes, chart.last_note_time, curves)
    grid = build_timeline_payload(song, curves)
    for ff in (67, 68):
        mask = np.empty(chart.total_notes, dtype=np.bool_)
        calculate_fever_timeline_indices(song.hit_timestamps, chart.total_notes, int(np.ceil(fills[ff])), durations[0], mask)
        score = score_stats_fixed_timing_exact({"Fever Fill Rate": ff}, song, curves)
        for replay in phase_replays(chart, {"Fever Fill Rate": ff}, 0, np.zeros(chart.total_notes)):
            assert replay.score == score
            assert replay.perfect == chart.total_notes
            assert np.flatnonzero(mask).tolist() == replay.fever_positions
            assert grid.grid_fever_masks_bits[0, 0, ff, 0] == sum(1 << i for i in replay.fever_positions)


def test_great_below_full_bar_cannot_start_fever():
    from gear_optimizer.frontier.fill_crossing import late_great_prefix_is_legal

    chart = load_chart(Path("Data/Easy/Do (Easy) by garlagan.txt"))
    _, fills = fever_axes(chart.total_notes, chart.long_notes, chart.last_note_time, stat_curves())
    offsets = np.zeros(chart.total_notes)
    offsets[106] = 80  # Great throughout the frame, after 16 Perfects following the wasted hit at 89
    for replay in phase_replays(chart, {"Fever Time": 44, "Fever Fill Rate": 80}, 0, offsets):
        assert (replay.perfect, replay.great) == (175, 1)
        assert 106 not in replay.fever_positions and 107 in replay.fever_positions
        assert late_great_prefix_is_legal(106 - 89, 0, fills[80], False) == (106 in replay.fever_positions)


def test_fill_threshold_keeps_possible_orderings_and_perfect_ceiling():
    from gear_optimizer.domain.timing_envelope import fever_fill_thresholds

    # At 13.5 the same amount of fill can land on either side of 1.
    # At 16.5 no order fills it. At 28 the all-Perfect walk needs hit 29.
    bars = set()
    for pos in range(14):
        bar = 0.0
        for hit in range(14):
            bar += 1 / 27 if hit == pos else 1 / 13.5
        bars.add(bar)
    assert min(bars) < 1 <= max(bars)
    assert fever_fill_thresholds(np.array([13.5, 16.5, 28.0])).tolist() == [13.5, 17.0, 28.5]


def test_cache_separates_corrected_fill_from_previous_bundle():
    from gear_optimizer.core.array_signature import array_sig16
    from gear_optimizer.frontier.fg_cache_keys import fg_response_frontier_bundle_cache_key

    curves = stat_curves()
    previous = array_sig16(curves.f32["Fever Fill Rate"])
    for chart_path, changed in (("Easy/Do (Easy) by garlagan.txt", True),
                                ("Normal/Welcome to Monday Night (DebugFill 1) by debug.txt", False)):
        chart = load_chart(Path("Data") / chart_path)
        for mode in ("precise", "non-precise"):
            key = fg_response_frontier_bundle_cache_key(time_song(chart, mode), curves)
            assert (key[3] != previous) == changed


def test_prebuild_replaces_stale_first_hit_timeline_in_current_manifest(tmp_path):
    import json
    from gear_optimizer.core.array_signature import array_sig16
    from gear_optimizer.frontier.cache import prebuild_frontier_cache
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.frontier.timeline_cache import (
        TIMELINE_FRONTIER_CACHE as cache, build_or_load_timeline_frontier_payload, build_timeline_payload,
    )
    from gear_optimizer.frontier.timeline_cache_serde import encode_payload_npz
    from gear_optimizer.frontier.timeline_prebuild import TIMELINE_FRONTIER_PREBUILD

    curves = stat_curves()
    mode = "non-precise"
    # The previous manifest ratified an older file at the unchanged chart/axes key.
    # Put the affected chart beyond the sample of eight entries checked for drift.
    short = "Data/Normal/Welcome to Monday Night (DebugFill 1) by debug.txt"
    control = "Data/Easy/Do (Easy) by garlagan.txt"
    charts = [control]
    for i in range(1, 8):
        copy = tmp_path / f"control-{i}.txt"
        copy.write_bytes(Path(control).read_bytes() + b"\n" * i)
        charts.append(str(copy))
    charts.append(short)
    with temporary_frontier_cache_scope(tmp_path):
        cache.directory().mkdir()
        plan = cache.manifest_plan(charts, curves, timing_mode=mode, persist=False)
        entries = {}
        for path in charts:
            song = time_song(load_chart(Path(path)), mode)
            version = "exact-frontier-v12+logic-82c968dfb744"
            legacy = cache.file_path((version, song.timeline_key, array_sig16(curves.f32["Fever Time"]),
                                      array_sig16(curves.f32["Fever Fill Rate"])))
            grid = build_timeline_payload(song, curves)
            if path == short:
                grid.grid_fever_masks_bits[0, 0, 68, 0] = 0  # predecessor rejected activation at index zero
            legacy.write_bytes(encode_payload_npz(grid, version))
            entries[plan.key_by_path[path]] = {"cache_file": str(legacy), "cache_size": legacy.stat().st_size}
        cache.manifest_path().write_text(json.dumps({
            "schema": 2, "frontier_version": cache.version(), "entries": entries,
        }))

        probe = cache.manifest_plan(charts, curves, timing_mode=mode, persist=False)
        assert probe.missing_paths == (short,)
        summary = prebuild_frontier_cache(
            TIMELINE_FRONTIER_PREBUILD, charts_by_mode={mode: charts}, curves=curves,
        )
        result = build_or_load_timeline_frontier_payload(time_song(load_chart(Path(short)), mode), curves)
        # PlayerScore fills before scoring the triggering hit. Hits 1–8 fall inside
        # the first window at FF68. FF67 needs the second hit at the same timestamp.
        assert result.payload.grid_fever_masks_bits[0, 0, 67:69, 0].tolist() == [0b11111110, 0b11111111]
        assert summary.built == 1 and summary.failures == 0
        updated = cache.manifest_entries()
        assert updated[plan.key_by_path[short]]["cache_file"] == str(result.disk_path)
        key = plan.key_by_path[control]
        assert updated[key]["cache_file"] == entries[key]["cache_file"]
        assert cache.manifest_plan(charts, curves, timing_mode=mode).hit_paths == tuple(charts)
