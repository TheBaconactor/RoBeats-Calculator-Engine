"""The score reverse-lookup, through its public entry point, on an official chart and the game's catalog."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from dataclasses import asdict
from math import ceil

import numpy as np
import pytest

from gear_optimizer.chart import load_chart
from gear_optimizer.data.game_export import load_catalog
from gear_optimizer.domain.frontier_types import FgResponseSurface
from gear_optimizer.gamedata import STATS, empty_stats, perfect_time_of, stat_curves
from gear_optimizer.reverse.fever_reach import fever_surfaces
from gear_optimizer.reverse.timelines import PlayInfo, lost_quarters, warm_song
from gear_optimizer.reverse.song_prep import prepare_song
from gear_optimizer.reverse.lookup import reverse_score, shared_lines
from gear_optimizer.score import best_timeline_score, factors, fg_surface_score
from gear_optimizer.settings import paths
from gear_optimizer.domain.fever_timeline import calculate_fever_timeline_surface_grid, fixed_timeline_cell
from gear_optimizer.domain.timing_envelope import fever_axes, judgment_edges
from tools.verify.frame_play import Plan, frame_clock, play
from tools.verify.fake_players import fake_player, gear_power, play_info

CHART = "Aether (Easy) by Geoxor.txt"
STORED = dict(zip(STATS, (85, 59, 71, 66, 63, 35, 135, 73, 34, 707)))
pytestmark = pytest.mark.gpu


@pytest.fixture(scope="module")
def song():
    chart = load_chart(paths().chart_dir("Easy") / CHART)
    return prepare_song(chart, load_catalog(paths().game_export), stat_curves())


def test_catalog_suffix_and_team_masks_match_integer_sums(song):
    """Enumerate the relaxed two-mini suffix directly, then translate every root bit by each team bonus."""
    tables, space = song.tables, song.space
    minis = slice(*space.starts[-2:])
    gains = np.diag(space.gems[:5, :5])
    stats = space.items[minis, :5]
    residues = np.ravel_multi_index((stats[:, None] + stats[None, :]).T, gains, mode="wrap").T
    digits = np.array(np.unravel_index(np.arange(tables.layers.shape[2]), gains))
    for e, values in enumerate(tables.values):
        sums = values[minis, None] + values[None, minis]
        suffix = np.unpackbits(tables.layers[e, -3].view(np.uint8), axis=1, bitorder="little")
        expected = np.zeros_like(suffix)
        expected[residues, sums] = 1
        np.testing.assert_array_equal(suffix, expected)
        root = np.unpackbits(tables.layers[e, 0].view(np.uint8), axis=1, bitorder="little")
        for f, fixed in enumerate(song.fixed_rows):
            translated = np.ravel_multi_index(digits + fixed[:5, None], gains, mode="wrap")
            shift = tables.shifts[e, f]
            actual = (tables.teams[e] >> f) & 1
            np.testing.assert_array_equal(actual[translated, shift : shift + root.shape[1]], root)
            assert actual.sum() == root.sum()


def test_chart_time_timelines_are_among_the_reachable(song):
    """Every cell's timeline at chart time (domain.fever_timeline) is one the walk reaches."""
    chart, surfaces = song.chart, fever_surfaces(song.chart, song.curves, 0)
    durations, thresholds = fever_axes(chart.total_notes, chart.long_notes, chart.last_note_time, song.curves)
    fills = np.ceil(thresholds).astype(np.int64)
    fever, normal = np.zeros((161, 161), np.int32), np.zeros((161, 161), np.int32)
    words = np.zeros((161, 161, 4), np.uint32)
    extra = np.zeros((161, 161), np.int32), np.zeros((161, 161), np.int32)
    calculate_fever_timeline_surface_grid(chart.timestamps, chart.total_notes, durations, fills, (fever, normal, words, *extra))
    reached = set()
    for u in range(surfaces.body_fever.shape[0]):
        for cell in surfaces.cells[surfaces.cell_start[u] : surfaces.cell_start[u + 1]].tolist():
            reached.add((cell, tuple(surfaces.words[surfaces.pattern[u], :4].tolist()), int(surfaces.body_fever[u])))
    for ft, ff in ((0, 0), (11, 73), (63, 66), (160, 160)):
        assert (ft * 161 + ff, tuple(words[ft, ff].tolist()), int(fever[ft, ff])) in reached


def test_wider_windows_reach_every_timeline_of_narrower_ones(song):
    wider = fever_surfaces(song.chart, song.curves, 13)
    assert wider.body_fever.shape[0] >= fever_surfaces(song.chart, song.curves, 0).body_fever.shape[0]


def test_a_stored_meta_build_is_found_from_its_score_alone(song):
    """Precise Meta #1 of the chart, from a results database: a known set and its score."""
    reply = reverse_score(PlayInfo(score=4_666_274), song, limit=64)
    assert reply.verdict == "sets"
    line = ("Combo Multiplier", "Fever Multiplier", "Fever Fill Rate", "Fever Time")
    found = [row for row in reply.sets if tuple(row.stats[stat] for stat in line) == (59, 71, 66, 63)]
    assert found and all(row.gear[0] == "The Games: Hidden Shine" for row in found)
    assert {"Shaii", "Electroman", "Doppelganger Roxie"} == set(found[0].minis)
    chart = song.chart
    for row in reply.sets:
        scored = factors(row.stats, song.curves, chart.primary, chart.secondary)
        assert fg_surface_score(scored, row.surface, chart.total_notes) == 4_666_274


def test_gear_power_keeps_only_the_sets_that_show_it(song):
    chart = song.chart

    def power(stats):
        five = ("Perfect Points", "Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate")
        return 5 * sum(stats[key] for key in five) + 4 * stats[chart.primary] + 2 * stats[chart.secondary]

    reply = reverse_score(PlayInfo(score=4_666_274, gear_power=power(STORED)), song)
    assert reply.sets and all(power(row.stats) == power(STORED) for row in reply.sets)


def test_a_score_past_every_released_set_is_not_given_a_set(song):
    reply = reverse_score(PlayInfo(score=10**9), song)
    assert reply.verdict in ("unreleased", "exploited")
    assert reply.ceiling is not None and reply.ceiling < 10**9


def test_a_casual_score_no_clean_play_reaches_is_exploited(song):
    casual = fg_surface_score(
        factors(empty_stats(), song.curves, song.chart.primary, song.chart.secondary),
        FgResponseSurface(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0), song.chart.total_notes,
    )
    reply = reverse_score(PlayInfo(score=4_666_274, casual_score=casual, accuracy=100.0), song)
    assert reply.verdict == "exploited" and reply.evidence


def test_a_casual_score_without_shown_judgments_proves_nothing(song):
    assert reverse_score(PlayInfo(score=4_666_274, casual_score=1), song).verdict == "sets"


def test_a_casual_match_is_never_called_exploited_on_its_casual_score(song):
    reply = reverse_score(PlayInfo(score=4_666_274, casual_score=1, accuracy=100.0, match_mode="Casual"), song)
    assert reply.verdict == "sets"


def _simulated(song, stats, plan, seed=1):
    frames = frame_clock(np.random.default_rng(seed), float(song.chart.timestamps[-1]) * 1000.0, 60.0, 0.0)
    return play(song.chart, stats, 0, plan, frames)


def test_the_frame_simulator_at_a_1_ms_clock_is_the_chart_time_replay(song):
    """Nothing to judge late at a 1 ms clock: an autoplay is the engine's Non-Precise timeline, note for note."""
    chart = song.chart
    durations, thresholds = fever_axes(chart.total_notes, chart.long_notes, chart.last_note_time, song.curves)
    fill = ceil(thresholds[STORED["Fever Fill Rate"]])
    cell = fixed_timeline_cell(chart.timestamps, fill_notes=fill, fever_duration=float(durations[STORED["Fever Time"]]))
    expected = best_timeline_score(factors(STORED, song.curves, chart.primary, chart.secondary), cell, chart.total_notes)[0]
    clock = np.arange(-1000.0, float(chart.timestamps[-1]) * 1000.0 + 2000.0, 1.0)
    assert play(chart, STORED, 0, Plan(np.zeros(chart.total_notes)), clock).score == expected


def test_a_set_far_below_the_top_gets_sets_that_give_its_score_exactly(song):
    player = fake_player(random.Random(4), song, dict(load_catalog(paths().game_export).minis), "solid", "pro")
    played = _simulated(song, player.stats, Plan(np.zeros(song.chart.total_notes)))
    reply = reverse_score(PlayInfo(score=played.score), song)
    assert reply.verdict == "sets"
    chart = song.chart
    for row in reply.sets:
        scored = factors(row.stats, song.curves, chart.primary, chart.secondary)
        assert fg_surface_score(scored, row.surface, chart.total_notes) == played.score


def _late_on_lone_taps(chart):
    """A press in the Great window on every other tap with no note of its lane within 200 ms: such a press loses no note."""
    times = np.asarray(chart.timestamps, dtype=np.float64) * 1000.0
    lanes = np.asarray(chart.lanes)
    lone = np.asarray(chart.note_types) == 1
    for lane in np.unique(lanes):
        rows = np.flatnonzero(lanes == lane)
        close = np.diff(times[rows]) < 200.0
        lone[rows[:-1][close]] = False
        lone[rows[1:][close]] = False
    offsets = np.zeros(chart.total_notes)
    offsets[np.flatnonzero(lone)[::2]] = 100.0
    return offsets


def test_a_fever_hack_shows_in_its_casual_score_and_an_honest_play_does_not(song):
    """Presses in Great windows stated Perfect: a Perfect's points, a Great's fill."""
    chart = song.chart
    hacked_plan = Plan(_late_on_lone_taps(chart), states_perfect=True)
    hacked = _simulated(song, STORED, hacked_plan)
    assert (hacked.great, hacked.okay, hacked.miss) == (0, 0, 0)
    honest = _simulated(song, STORED, Plan(np.zeros(chart.total_notes)))
    for played, verdicts in ((hacked, ("exploited",)), (honest, ("sets", "unresolved"))):
        shown = PlayInfo(score=played.score, casual_score=played.casual, accuracy=100.0)
        assert reverse_score(shown, song).verdict in verdicts


def test_a_play_near_the_top_leaves_no_room_for_a_wide_perfect_window(song):
    """A Casual score only a Perfect Time past 13 reaches: honest far below the song's top, where gems can buy that window."""
    casual = 153_285
    assert reverse_score(PlayInfo(score=4_666_274, casual_score=casual, accuracy=100.0), song).verdict == "exploited"
    assert reverse_score(PlayInfo(score=2_000_000, casual_score=casual, accuracy=100.0), song).verdict != "exploited"


def test_a_gear_multiplier_stands_in_for_the_casual_score(song):
    honest = _simulated(song, STORED, Plan(np.zeros(song.chart.total_notes)))
    multiplier = round(honest.score / honest.casual, 2)
    assert reverse_score(PlayInfo(score=honest.score, gear_multiplier=multiplier, accuracy=100.0), song).evidence == ()
    reply = reverse_score(PlayInfo(score=honest.score, gear_multiplier=multiplier * 1.3, accuracy=100.0), song)
    assert reply.verdict == "exploited" and reply.evidence


def test_accuracy_leaves_its_rounding_of_quarters():
    low, high = lost_quarters(PlayInfo(score=1, accuracy=99.5), 2000)
    assert low <= 40 <= high
    assert lost_quarters(PlayInfo(score=1, accuracy=100.0), 6000) == (0, 1)
    assert lost_quarters(PlayInfo(score=1, accuracy=99.91), 279) == (1, 1)


def test_a_play_with_greats_is_found_from_its_play_info(song):
    """Two Greats where a Force Great plan has them, from what the row and its View button show."""
    chart = song.chart
    offsets = np.zeros(chart.total_notes)
    offsets[0], offsets[19] = 60.0, 140.0
    played = _simulated(song, STORED, Plan(offsets))
    assert played.great == 2
    five = ("Perfect Points", "Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate")
    power = 5 * sum(STORED[key] for key in five) + 4 * STORED[chart.primary] + 2 * STORED[chart.secondary]
    info = PlayInfo(played.score, round(played.accuracy * 100.0, 2), played.casual, round(played.score / played.casual, 2), power)
    reply = reverse_score(info, song)
    assert reply.verdict == "sets"
    line = ("Combo Multiplier", "Fever Multiplier", "Fever Fill Rate", "Fever Time")
    assert any(tuple(row.stats[stat] for stat in line) == tuple(STORED[stat] for stat in line) for row in reply.sets)
    for row in reply.sets:
        scored = factors(row.stats, song.curves, chart.primary, chart.secondary)
        assert fg_surface_score(scored, row.surface, chart.total_notes) == played.score


def test_shared_lines_require_gear_power_before_search(song):
    with pytest.raises(ValueError, match="Gear Power"):
        shared_lines([(PlayInfo(4_666_274), song)])


def test_rows_of_one_set_on_two_songs_share_its_stats(song):
    """A set a player wore on two charts of other colors: each row leaves many lines, both leave few, the truth among them."""
    other = prepare_song(load_chart(paths().chart_dir("Hard") / "Bermuda Triangle (Hard) by Camellia feat The8BitDrummer.txt"), load_catalog(paths().game_export), stat_curves())
    five = ("Perfect Points", "Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate")
    rows = []
    for each in (song, other):
        chart = each.chart
        played = _simulated(each, STORED, Plan(np.zeros(chart.total_notes)))
        power = 5 * sum(STORED[key] for key in five) + 4 * STORED[chart.primary] + 2 * STORED[chart.secondary]
        rows.append((PlayInfo(played.score, 100.0, played.casual, gear_power=power), each))
    assert [59, 71, 63, 66, 85] in shared_lines(rows).tolist()


def test_a_player_below_max_gets_their_stat_line_with_no_set_to_name(song):
    """Minis below max: no released max-level set need reach the line, and the line still comes back."""
    player = fake_player(random.Random(9), song, dict(load_catalog(paths().game_export).minis), "solid", "machine")
    played = _simulated(song, player.stats, Plan(np.zeros(song.chart.total_notes)))
    chart = song.chart
    five = ("Perfect Points", "Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate")
    power = 5 * sum(player.stats[key] for key in five) + 4 * player.stats[chart.primary] + 2 * player.stats[chart.secondary]
    reply = reverse_score(PlayInfo(played.score, 100.0, played.casual, gear_power=power), song, limit=4096)
    wanted = tuple(player.stats[key] for key in ("Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate", "Perfect Points"))
    assert wanted in [(line.combo_multiplier, line.fever_multiplier, line.fever_time, line.fever_fill_rate, line.perfect_points) for line in reply.stat_lines]


def test_a_low_score_with_many_greats_ends_at_its_budget(song):
    """Far below the top with Greats a pair holds many base values: the search stops before a chunk would pass its budget."""
    reply = reverse_score(PlayInfo(int(0.3 * song.top), 99.0, 60_000, gear_power=2000), song)
    assert not reply.finished or reply.lines == 0


def test_near_lines_a_cut_wider_search_cannot_beat_keep_their_sets(song):
    """A play with Greats is searched near chart time first and, finding few lines there, on every timeline. Far below the top
    that search's budget leaves it fewer lines than the near one found: the near lines stay, and their sets are confirmed on the
    timelines and Great places those lines came from, each giving the row's score exactly."""
    player = fake_player(random.Random(4), song, dict(load_catalog(paths().game_export).minis), "any", "machine")
    offsets = np.zeros(song.chart.total_notes)
    offsets[150] = -70.0  # an early Great for a tap and a hold tail alike
    played = _simulated(song, player.stats, Plan(offsets))
    reply = reverse_score(play_info(played, gear_power(player.stats, song.chart), "Compete"), song)
    assert played.great == 1 and reply.verdict == "sets" and not reply.finished
    chart = song.chart
    for row in reply.sets:
        scored = factors(row.stats, song.curves, chart.primary, chart.secondary)
        assert fg_surface_score(scored, row.surface, chart.total_notes) == played.score


def _read_lookup_frame(line, expected_id):
    header, sep, body = line.partition("\t")
    assert sep, line
    reply = json.loads(header)
    assert reply.pop("id") == expected_id
    if body.strip():
        reply["reverse"] = json.loads(body)
    return reply


def test_the_lookup_worker_answers_each_line_and_outlives_a_bad_request(song):
    """The service's lookup process, its own process and GPU context: a request it cannot serve costs only that answer."""
    environment = {**os.environ, "EVOLUTION_DB_PATH": "/nonexistent"}
    worker = subprocess.Popen(
        [sys.executable, "-m", "gear_optimizer.reverse.worker"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=environment,
    )
    try:
        chart = str(paths().chart_dir("Easy") / CHART)
        requests = ({"chartPath": "/nonexistent.txt", "score": 1}, {"chartPath": chart, "prepare": True, "accuracy": 99.9}, {"chartPath": chart, "score": 4_666_274})
        answers = []
        for token, request in enumerate(requests):
            worker.stdin.write(json.dumps(dict(request, id=token)) + "\n")
            worker.stdin.flush()
            answers.append(_read_lookup_frame(worker.stdout.readline(), token))
        assert not answers[0]["ok"] and not answers[0]["restart"]
        assert answers[1] == {"ok": True, "reverse": {"prepared": True}}
        assert answers[2]["ok"] and answers[2]["reverse"]["verdict"] == "sets"
        assert isinstance(answers[2]["reverse"]["sets"][0]["surface"], list)
    finally:
        worker.stdin.close()
        worker.wait(timeout=30)


_WORKER_PROBE = """
import json, sys
import numba
from gear_optimizer.gpu import reverse_lines as gpu_lines, reverse_loadouts as gpu_loadouts
from gear_optimizer.reverse import worker


def compiled():
    counts = {f"{name}.{key}": len(value.signatures) for name, module in sys.modules.items() if name.startswith("gear_optimizer.reverse.")
              for key, value in vars(module).items() if isinstance(value, numba.core.dispatcher.Dispatcher)}
    for module in (gpu_lines, gpu_loadouts):
        counts.update({key: len(value._primal.compiled_kernels) for key, value in vars(module).items() if hasattr(value, "_primal")})
    return counts


class Requests:
    def __init__(self, lines):
        self.lines = lines
        self.buffer = self

    def __iter__(self):
        self.before = compiled()
        return iter(self.lines)


sys.stdin = requests = Requests(sys.stdin.read().splitlines())
worker.main()
after = compiled()
print(json.dumps({"idle": sorted(key for key, count in requests.before.items() if "." not in key and not count), "late": sorted(key for key in after if after[key] != requests.before[key])}))
"""


def test_the_lookup_worker_compiles_its_kernels_before_it_reads_a_request(song):
    """When the worker starts to read requests every GPU kernel of the lookup has run, and a stored build's score, a play with
    Greats and a row below max level then compile no kernel of the lookup: after a deploy no player waits for a compiler."""
    chart = song.chart
    offsets = np.zeros(chart.total_notes)
    offsets[0], offsets[19] = 60.0, 140.0
    great = _simulated(song, STORED, Plan(offsets))
    player = fake_player(random.Random(0), song, dict(load_catalog(paths().game_export).minis), "casual", "machine")
    below = play(chart, player.stats, player.perfect_time, Plan(np.zeros(chart.total_notes)), np.arange(-1000.0, float(chart.timestamps[-1]) * 1000.0 + 2000.0, 1.0))
    path = str(paths().chart_dir("Easy") / CHART)
    requests = [{"chartPath": path, "score": 4_666_274}] + [
        {"chartPath": path, "score": played.score, "accuracy": round(played.accuracy * 100.0, 2), "casualScore": played.casual, "gearPower": gear_power(stats, chart)}
        for played, stats in ((great, STORED), (below, player.stats))
    ]
    done = subprocess.run(
        [sys.executable, "-c", _WORKER_PROBE], input="".join(json.dumps(dict(request, id=i)) + "\n" for i, request in enumerate(requests)), capture_output=True, text=True,
        env={**os.environ, "EVOLUTION_DB_PATH": "/nonexistent"}, timeout=900,
    )
    assert done.returncode == 0, done.stderr
    *frames, last = done.stdout.splitlines()
    answers = [_read_lookup_frame(line, i) for i, line in enumerate(frames)]
    probe = json.loads(last)
    assert [answer["reverse"]["verdict"] for answer in answers] == ["sets", "sets", "sets"]
    assert any(row["mini_states"] for row in answers[2]["reverse"]["sets"])
    assert probe == {"idle": [], "late": []}


def test_warming_a_song_changes_no_answer(song):
    """warm_song walks ahead every timeline a lookup at that accuracy may read, near chart time and wide, since only the score
    tells which: the lookup after it walks nothing more and answers byte for byte the same."""
    offsets = np.zeros(song.chart.total_notes)
    offsets[150] = -70.0  # an early Great for a tap and a hold tail alike
    played = _simulated(song, STORED, Plan(offsets))
    shown = play_info(played, gear_power(STORED, song.chart), "Compete")
    assert played.great >= 1
    catalog = load_catalog(paths().game_export)
    cold, warmed = prepare_song(song.chart, catalog, song.curves), prepare_song(song.chart, catalog, song.curves)
    warm_song(warmed, shown.accuracy)
    walked = set(warmed.timelines)
    assert asdict(reverse_score(shown, warmed)) == asdict(reverse_score(shown, cold))
    assert set(cold.timelines) <= walked


def test_a_clean_rows_set_plays_its_meta_run(song):
    """A row with no Greats plays as the song page plans a Meta build's run (the Base trace, in Precise), and that run replays
    frame by frame to the row's exact score."""
    clock = np.arange(-1000.0, float(song.chart.timestamps[-1]) * 1000.0 + 2000.0, 1.0)
    played = play(song.chart, STORED, 0, Plan(np.zeros(song.chart.total_notes)), clock)
    found = reverse_score(play_info(played, gear_power(STORED, song.chart), "Compete"), song).sets[0]
    hits = np.zeros(song.chart.total_notes)
    for note, delta in found.hits.items():
        hits[note] = delta
    replayed = play(song.chart, found.stats, perfect_time_of(found.gear, load_catalog(paths().game_export).gears), Plan(hits), clock)
    assert replayed.score == played.score


def test_a_partly_upgraded_players_row_names_a_partly_upgraded_set(song):
    """A row no max-level set gives comes back with a guess below max, minis at a rank, level and ascension and up to 90 gems,
    whose own stats replay frame by frame to the row's exact score."""
    catalog = load_catalog(paths().game_export)
    player = fake_player(random.Random(0), song, dict(catalog.minis), "casual", "machine")
    clock = np.arange(-1000.0, float(song.chart.timestamps[-1]) * 1000.0 + 2000.0, 1.0)
    played = play(song.chart, player.stats, player.perfect_time, Plan(np.zeros(song.chart.total_notes)), clock)
    reply = reverse_score(play_info(played, gear_power(player.stats, song.chart), "Compete"), song)
    guessed = next(row for row in reply.sets if row.mini_states)
    _check_partial_replay(song.chart, catalog, guessed, played.score, clock)


def _check_partial_replay(chart, catalog, guessed, score, clock):
    assert len(guessed.mini_states) == len(set(guessed.minis)) == len(guessed.minis)
    assert sum(guessed.gems.values()) <= 15 * len(guessed.gear)
    assert all(1 <= rank <= 4 and 1 <= level <= 20 + 10 * (rank - 1) and 0 <= ascension <= 10 for rank, level, ascension in guessed.mini_states)
    hits = np.zeros(chart.total_notes)
    for note, delta in guessed.hits.items():
        hits[note] = delta
    replayed = play(chart, guessed.stats, perfect_time_of(guessed.gear, catalog.gears), Plan(hits), clock)
    assert replayed.score == score


def test_a_lines_sets_come_likeliest_first(song):
    """Hundreds of max-level sets share a top player's stat line. A line's sets come by gem gap and by what their items give up
    against each slot's best, so a set of best items with its gems placed leads its line: this player's own gear is the first
    set named (in walk order it was not among the 100 listed)."""
    player = fake_player(random.Random(20), song, dict(load_catalog(paths().game_export).minis), "top", "machine")
    clock = np.arange(-1000.0, float(song.chart.timestamps[-1]) * 1000.0 + 2000.0, 1.0)
    played = play(song.chart, player.stats, player.perfect_time, Plan(np.zeros(song.chart.total_notes)), clock)
    reply = reverse_score(play_info(played, gear_power(player.stats, song.chart), "Compete"), song)
    assert set(reply.sets[0].gear) == set(player.gear)
    assert tuple(reply.sets[0].stats[stat] for stat in STATS[:5]) == tuple(player.stats[stat] for stat in STATS[:5])


def test_a_named_sets_hits_replay_the_rows_score(song):
    """The hit offsets a named set carries replay, frame by frame in the game's port, to the row's exact score and Casual
    score: the play behind the score, Greats and fever where they were."""
    offsets = np.zeros(song.chart.total_notes)
    offsets[150] = -70.0  # an early Great for a tap and a hold tail alike
    played = _simulated(song, STORED, Plan(offsets))
    reply = reverse_score(play_info(played, gear_power(STORED, song.chart), "Compete"), song)
    assert reply.verdict == "sets"
    found = reply.sets[0]
    assert found.hits is not None
    hits = np.zeros(song.chart.total_notes)
    for note, delta in found.hits.items():
        hits[note] = delta
    frames = frame_clock(np.random.default_rng(1), float(song.chart.timestamps[-1]) * 1000.0, 60.0, 0.0)
    replayed = play(song.chart, found.stats, perfect_time_of(found.gear, load_catalog(paths().game_export).gears), Plan(hits), frames)
    assert (replayed.score, replayed.casual) == (played.score, played.casual)


def _row_with_greats(song, catalog, rng, greats):
    """The Play Info of a simulated player's full combo with this many Greats, on taps past the head."""
    player = fake_player(rng, song, dict(catalog.minis), "any", "average")
    taps = np.flatnonzero(song.chart.note_types == 1)
    offsets = np.zeros(song.chart.total_notes)
    offsets[rng.sample(sorted(taps[taps >= 100].tolist()), greats)] = float(np.floor(judgment_edges(player.perfect_time)[2])) + 1.0
    clock = frame_clock(np.random.default_rng(0), float(song.chart.timestamps[-1]) * 1000.0, 240.0, 0.0)
    played = play(song.chart, player.stats, player.perfect_time, Plan(offsets), clock)
    assert played.great == greats
    return play_info(played, gear_power(player.stats, song.chart), "Compete")


@pytest.mark.filterwarnings("error:overflow encountered in scalar multiply:RuntimeWarning")
def test_near_timelines_walked_for_eight_greats_do_not_serve_more(song):
    """The near timelines of up to _GREATS_WALKED Greats share a cell's head with its chart-time timeline; more need not.
    Both used to sit in one cache slot keyed by the walk alone, so whichever Great count looked up first served the other
    and a row's answer turned on which rows the song had already seen."""
    catalog = load_catalog(paths().game_export)
    eight, more = _row_with_greats(song, catalog, random.Random(75), 8), _row_with_greats(song, catalog, random.Random(3), 14)
    answers = []
    for pair in ((("eight", eight), ("more", more)), (("more", more), ("eight", eight))):
        fresh = prepare_song(song.chart, catalog, song.curves)
        answers.append({name: asdict(reverse_score(r, fresh)) for name, r in pair})
    assert answers[0] == answers[1]


def test_a_row_that_lost_more_than_sixteen_quarters_gets_no_line_and_no_set(song):
    """With 20 Greats a row has too many exact lines for its own to be told (none was listed on the dev benchmark's 220 rows
    past 16 lost quarters, and 118 of them showed lines or sets): the lookup does not search it, and says only that an honest
    play reaches the score."""
    reply = reverse_score(_row_with_greats(song, load_catalog(paths().game_export), random.Random(5), 20), song)
    assert (reply.verdict, reply.sets, reply.stat_lines, reply.lines) == ("unresolved", (), (), 0)


def test_a_force_great_plan_at_the_top_keeps_its_line_and_names_its_gear():
    """The site's precise Force Great plan on this chart, played through the simulator: 3 Greats, its fever notes off chart
    time, so its timeline comes late in the top search's walk. The row's numbers name the plan's own gear first."""
    other = prepare_song(load_chart(paths().chart_dir("Easy") / "Sayonara (Easy) by Wanko Ni Mero Mero [Just Dance].txt"), load_catalog(paths().game_export), stat_curves())
    info = PlayInfo(13_954_875, 99.84, 335_921, 41.54, 6257)
    assert info.score >= 0.95 * other.top
    reply = reverse_score(info, other)
    assert reply.verdict == "sets"
    assert reply.sets[0].gear == ("Autumnal Adept's Bloom", "Adventure Scarf", "Legendary Marshall's Mask", "Legendary Marshall's Coat", "No-Scope Loadout", "Legendary Marshall's Trousers")
    assert set(reply.sets[0].minis) == {"Adventure Starlet", "Lester", "Tokyo Machine"}
    scored = factors(reply.sets[0].stats, other.curves, other.chart.primary, other.chart.secondary)
    assert fg_surface_score(scored, reply.sets[0].surface, other.chart.total_notes) == info.score


def test_listed_casual_classes_deduplicate_across_timelines():
    from gear_optimizer.reverse.greats import HEAD_LISTED, casual_classes
    from gear_optimizer.reverse.timelines import _casual_window

    losses = np.array([60, 80, 100, 120], dtype=np.int64)
    timelines = [(10_000, losses), (10_200, losses), (10_400, losses)]
    classes = casual_classes((9_500.0, 9_950.0), timelines, greats=2, listed_up_to=HEAD_LISTED)
    keys = [tuple(row[:7].tolist()) for row in classes]
    assert len(keys) == len(set(keys))
    low, high = _casual_window(PlayInfo(score=100, gear_multiplier=0.005))
    assert 0.0 < low < high and np.isinf(high)


def test_small_positive_gear_multipliers_complete_reverse_classification(song):
    """0 < gearMultiplier <= 0.005 with Gear Power and no explicit casualScore produces an unbounded upper Casual
    window; the complete reverse_score path (both _classes_of and _no_great_place) classifies without OverflowError."""
    power = gear_power(STORED, song.chart)
    n = song.chart.total_notes
    acc_1 = round(100.0 * (1.0 - 1.0 / (4.0 * n)), 2)
    acc_2 = round(100.0 * (1.0 - 2.0 / (4.0 * n)), 2)
    acc_5 = round(100.0 * (1.0 - 5.0 / (4.0 * n)), 2)
    assert lost_quarters(PlayInfo(score=500, accuracy=acc_1), n) == (1, 1)
    in_range = reverse_score(
        PlayInfo(score=500, accuracy=acc_1, gear_multiplier=0.004, gear_power=power, match_mode="Compete"),
        song,
    )
    assert in_range.verdict in ("sets", "lines", "unresolved", "exploited")

    # Multi-Great listed classes (2 Greats) and spanned classes (5 Greats) with 0 < gearMultiplier <= 0.005.
    assert lost_quarters(PlayInfo(score=500, accuracy=acc_2), n) == (2, 2)
    two_greats = reverse_score(
        PlayInfo(score=500, accuracy=acc_2, gear_multiplier=0.005, gear_power=power, match_mode="Compete"),
        song,
    )
    assert two_greats.verdict in ("sets", "lines", "unresolved", "exploited")

    assert lost_quarters(PlayInfo(score=500, accuracy=acc_5), n) == (5, 5)
    five_greats = reverse_score(
        PlayInfo(score=500, accuracy=acc_5, gear_multiplier=0.003, gear_power=power, match_mode="Compete"),
        song,
    )
    assert five_greats.verdict in ("sets", "lines", "unresolved", "exploited")

    # Lower bound above every reachable Casual score -> _casual_evidence / _no_great_place returns "exploited".
    over = reverse_score(
        PlayInfo(score=5_000, accuracy=acc_1, gear_multiplier=0.005, gear_power=power, match_mode="Compete"),
        song,
    )
    assert over.verdict == "exploited" and over.evidence


def test_clean_single_color_lines_have_whole_nonnegative_color_stats():
    """On a one-color chart both color bonuses come from the same stat. Zero is possible without gear."""
    chart = load_chart(paths().chart_dir("Normal") / "Report 4 New World by coda.txt")
    song = prepare_song(chart, load_catalog(paths().game_export), stat_curves())
    assert chart.primary == chart.secondary
    for info in (PlayInfo(904_610, 100.0, 439_297, 2.06, 322), PlayInfo(439_297, 100.0, 439_297, 1.0, 0)):
        reply = reverse_score(info, song, limit=64)
        assert reply.stat_lines
        for line in reply.stat_lines:
            color = line.base - int(song.curves.f64["Perfect Points"][line.perfect_points])
            stats = line.perfect_points + line.combo_multiplier + line.fever_multiplier + line.fever_time + line.fever_fill_rate
            assert color >= 0 and color % 3 == 0
            assert 5 * stats + 2 * color == info.gear_power


def test_clean_row_recovers_the_players_stats_from_one_chart():
    """Dev simulator, seed 20261106, Report 4, casual inventory with machine timing."""
    chart = load_chart(paths().chart_dir("Normal") / "Report 4 New World by coda.txt")
    song = prepare_song(chart, load_catalog(paths().game_export), stat_curves())
    info = PlayInfo(4_945_890, 100.0, 439_297, 11.26, 2033, "Casual")
    first = reverse_score(info, song).stat_lines[0]
    assert (first.perfect_points, first.combo_multiplier, first.fever_multiplier, first.fever_time, first.fever_fill_rate) == (44, 21, 38, 37, 41)


def test_one_song_ranks_equipment_across_stat_lines():
    """Dev simulator, seed 20261106, Arcade Blasters, top inventory with pro timing."""
    chart = load_chart(paths().chart_dir("Normal") / "Arcade Blasters by Shruggle, Velocity Music [Sound Space].txt")
    song = prepare_song(chart, load_catalog(paths().game_export), stat_curves())
    info = PlayInfo(9_732_848, 100.0, 318_497, 30.56, 4606)
    answer = reverse_score(info, song)
    line = answer.stat_lines[0]
    assert (line.perfect_points, line.combo_multiplier, line.fever_multiplier, line.fever_time, line.fever_fill_rate) == (96, 65, 91, 37, 69)
    first = answer.sets[0]
    assert set(first.gear) == {f"Legendary Rush Chieftan's {slot}" for slot in ("Aura Band", "Beads", "Garb", "Hat", "Mask", "Pants")}
    assert gear_power(first.stats, chart) == info.gear_power
    scored = factors(first.stats, song.curves, chart.primary, chart.secondary)
    assert fg_surface_score(scored, first.surface, chart.total_notes) == info.score


def test_score_only_keeps_the_search_order_for_lines_with_no_banded_results():
    """Both lines here exhaust the narrower band walk. The initial walk orders its sets by gem gap."""
    chart = load_chart(paths().chart_dir("Normal") / "Arcade Blasters by Shruggle, Velocity Music [Sound Space].txt")
    song = prepare_song(chart, load_catalog(paths().game_export), stat_curves())
    reply = reverse_score(PlayInfo(6_923_256), song)
    assert reply.sets
    assert [(row.cost, row.gem_gap) for row in reply.sets] == sorted((row.cost, row.gem_gap) for row in reply.sets)


def test_partial_loadouts_have_room_for_their_gems():
    """Dev simulator, seed 20261106. A partial set must fit its gems on the gear it actually wears."""
    chart = load_chart(paths().chart_dir("Hard") / "Chartreuse Green (Hard) by t+pazolite.txt")
    prepared = prepare_song(chart, load_catalog(paths().game_export), stat_curves())
    info = PlayInfo(28_693_397, 99.88, 1_218_597, 23.55, 3570)
    reply = reverse_score(info, prepared)
    assert reply.sets
    for row in reply.sets:
        assert sum(row.gems.values()) <= 15 * len(row.gear)
        assert gear_power(row.stats, chart) == info.gear_power


@pytest.mark.parametrize(
    ("difficulty", "filename", "info", "mini_count"),
    [
        ("Hard", "Part of History (Hard) by Tobu.txt", PlayInfo(1_508_363, 100.0, 486_897, 3.10, 542), 0),
        ("Normal", "Report 4 New World by coda.txt", PlayInfo(904_610, 100.0, 439_297, 2.06, 322), 1),
        ("Hard", "Chartreuse Green (Hard) by t+pazolite.txt", PlayInfo(2_932_862, 100.0, 1_219_297, 2.41, 496), 2),
    ],
)
def test_partial_loadouts_replay_with_empty_mini_slots(difficulty, filename, info, mini_count):
    """Dev rows covering all three partial mini counts. Each suggested build has to play its own score."""
    chart = load_chart(paths().chart_dir(difficulty) / filename)
    catalog = load_catalog(paths().game_export)
    reply = reverse_score(info, prepare_song(chart, catalog, stat_curves()))
    matches = [found for found in reply.sets if len(found.minis) == mini_count]
    assert matches
    clock = np.arange(-1000.0, float(chart.timestamps[-1]) * 1000.0 + 2000.0, 1.0)
    for row in matches:
        assert gear_power(row.stats, chart) == info.gear_power
        _check_partial_replay(chart, catalog, row, info.score, clock)


def test_prepared_song_shares_catalog_and_packed_surface_storage():
    catalog = load_catalog(paths().game_export)
    chart = load_chart(paths().chart_dir("Easy") / CHART)
    song = prepare_song(chart, catalog, stat_curves())
    warm_song(song, 100.0)
    assert song.gears is catalog.gears and song.catalog_minis is catalog.minis
    for timeline in song.timelines.values():
        tables = timeline.tables
        assert np.shares_memory(tables.words, tables.bits)
        assert np.shares_memory(tables.body_fever, tables.counts)
        bits = np.unpackbits(tables.bits[:, 4:].view(np.uint8), axis=1, bitorder="little")
        assert bits.any(axis=1).all()
        np.testing.assert_array_equal(tables.counts[:, 1], bits.argmax(axis=1))
        np.testing.assert_array_equal(tables.counts[:, 2], bits.shape[1] - 1 - bits[:, ::-1].argmax(axis=1))


def test_gpu_scratch_size_does_not_change_search_prefix(song, monkeypatch):
    from gear_optimizer.gpu import reverse_lines as gpu_lines

    plays = [PlayInfo(4_666_274), PlayInfo(2_000_000)]
    expected = [asdict(reverse_score(play, song)) for play in plays]
    assert expected[0]["sets"] and not expected[1]["finished"]
    tables, ti = gpu_lines.tables, gpu_lines.ti
    assert tables.pairs.shape[0] * 8 + tables.rows.shape[0] * 16 <= 36 << 20
    # Force both sizing passes with real device buffers, including on a budget-limited search.
    monkeypatch.setattr(tables, "pairs", ti.Vector.ndarray(2, dtype=ti.i32, shape=1 << 17))
    monkeypatch.setattr(tables, "rows", ti.Vector.ndarray(4, dtype=ti.i32, shape=1))
    assert [asdict(reverse_score(play, song)) for play in plays] == expected
