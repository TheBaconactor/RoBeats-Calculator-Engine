#!/usr/bin/env python3
"""Verify persisted FG winners with the decompiled game scoring rules.

This tool is investigation-oriented and intentionally fail-loud. For each song:

1. Resolve and optionally solve the chart into an isolated DB.
2. Read the top persisted FG row from `team_buff_fg_loadouts`.
3. Rebuild the per-note Fever/Great witness from the persisted frontier trace.
4. Prove that witness matches the persisted response surface head bits/body counts.
5. Re-score the same witness with a direct port of the decompiled game score path.

The score check uses GearStats.get_perfect_points, get_great_points and
get_continuous_combo_multiplier_for_combo. For the split-color floors and
the final floor after combo and Fever, see the intact WebPort source dump
(Avatar/GearStats.lua 458-484 and Shared/PlayerScore.lua 217-228).

This check scores the supplied Fever mask. Test its timing separately with
frame_play (ServerPlayerNoteSequenceInfo.lua 288-309). Both decompiles lack
get_powerbar_noteresult_fill, so that replay uses the reference port's formula.

Hidden source fields that are not present in optimizer-visible loadouts are
treated at their baseline 0 value. MEASURED on the Calamity Fortune anchor:
`ComboThreshold=0` matches the persisted FG score exactly; wiring the visible
Combo Multiplier stat into ComboThreshold does not.
"""

from __future__ import annotations

import argparse
import itertools
import math
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from gear_optimizer.data.game_export import load_catalog
from gear_optimizer.trace.note_graph import force_greats_plan
from gear_optimizer.chart import load_chart, read_header
from gear_optimizer.core.time_quantize import quantize_to_int_ms
from gear_optimizer.gamedata import STATS, perfect_time_of, stat_curves
from gear_optimizer.settings import paths
from gear_optimizer.solver.scoring.exact_rescore import score_force_greats_response_surface_exact
from gear_optimizer.domain.frontier_types import FgResponseSurface
from gear_optimizer.domain.timing_envelope import time_song
from gear_optimizer.core.timing_modes import TIMING_MODES
from gear_optimizer.store import schema
from gear_optimizer.store.db import load_boards, load_traces
from gear_optimizer.store.records import Loadout
from tools.verify.game_sim import (
    _JUDGE_EDGES_TAP, _JUDGE_EDGES_TAIL, _NOTE_REMOVE_MS, _judge_with_edges, _note_times, _statsdict_from,
)


DIFF_FOLDERS = {"easy": "Easy", "normal": "Normal", "hard": "Hard"}
TAIL_NOTE_TYPE = 3
HIDDEN_COMBO_THRESHOLD_STAT = 0
HIDDEN_GREAT_POINTS_STAT = 0


def _fail(msg: str) -> NoReturn:
    raise SystemExit(f"[verify_fg_game_oracle] {msg}")


def parse_song_arg(arg: str) -> tuple[str, str]:
    if "|" not in arg:
        _fail(f"bad SONG arg {arg!r}; expected 'NAME|DIFFICULTY'")
    name_q, diff_raw = (part.strip() for part in arg.rsplit("|", 1))
    diff_key = diff_raw.lower()
    if diff_key not in DIFF_FOLDERS:
        _fail(f"bad difficulty {diff_raw!r} in {arg!r}; expected Easy|Normal|Hard")
    if not name_q:
        _fail(f"empty song name in {arg!r}")
    return name_q, DIFF_FOLDERS[diff_key]


def resolve_chart(name_q: str, difficulty: str) -> tuple[str, Path]:
    diff_dir = paths().chart_dir(difficulty)
    if not diff_dir.is_dir():
        _fail(f"missing chart folder: {diff_dir}")
    q = name_q.lower()
    matches: list[tuple[str, Path]] = []
    for fp in sorted(diff_dir.glob("*.txt")):
        song_name = read_header(fp).get("Song Name", "")
        if song_name and q in song_name.lower():
            matches.append((song_name, fp))
    if not matches:
        _fail(f"no chart in Data/{difficulty}/ matches {name_q!r}")
    if len(matches) > 1:
        listing = "\n".join(f"      - {song_name}" for song_name, _fp in matches)
        _fail(f"{len(matches)} charts match {name_q!r} in {difficulty}; be more specific:\n{listing}")
    return matches[0]


def run_solve(song_name: str, difficulty: str, db_path: Path, repeats: int, idx: int) -> None:
    cfg_path = db_path.parent / f"_oracle_cfg_{idx}.ini"
    cfg_path.write_text(
        "[CalculateSong]\n"
        f"Song_Name = {song_name}\n"
        f"Difficulty = {difficulty}\n"
        "TargetPrimary = All\n"
        "TargetSecondary = All\n"
        "LoopForever = false\n\n"
        "[IterationEngine]\n"
        f"SongRepeats = {repeats}\n",
        encoding="utf-8",
    )
    log_path = db_path.parent / f"_oracle_log_{idx}.log"
    env = dict(os.environ)
    env["EVOLUTION_DB_PATH"] = str(db_path)
    env["METAFINDER_CONFIG_PATH"] = str(cfg_path)
    env.setdefault("FG_RESPONSE_FRONTIER_CACHE_DIR", str(db_path.parent / "oracle_fg_cache"))
    env.setdefault("TIMELINE_FRONTIER_CACHE_DIR", str(db_path.parent / "oracle_timeline_cache"))
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.run([sys.executable, str(REPO / "main.py")], env=env, stdout=log, stderr=subprocess.STDOUT)
    cfg_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
        _fail(f"solve failed for {song_name!r} (exit {proc.returncode}); log tail:\n{tail}")
    log_path.unlink(missing_ok=True)


def bits_for_head(mask: np.ndarray, head_len: int) -> list[int]:
    words: list[int] = []
    for word_idx in range(4):
        word = 0
        for bit_idx in range(32):
            i = word_idx * 32 + bit_idx
            if i < head_len and bool(mask[i]):
                word |= 1 << bit_idx
        words.append(int(word))
    return words


def floor_envelopes_ms(chart_ms: np.ndarray, note_types: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    # SPUtil.timedelta_to_result excludes the early edge for each judgment.
    tail = note_types == TAIL_NOTE_TYPE
    _, _, _, perfect, great, _ = _JUDGE_EDGES_TAP
    _, _, _, tail_perfect, tail_great, _ = _JUDGE_EDGES_TAIL
    return (np.maximum.accumulate(chart_ms + np.where(tail, tail_perfect, perfect)),
            np.maximum.accumulate(chart_ms + np.where(tail, tail_great, great)))


def fever_great_masks_from_trace(
    trace: list[dict[str, object]],
    *,
    total_notes: int,
    surface: FgResponseSurface,
) -> tuple[np.ndarray, np.ndarray]:
    fever = np.zeros(total_notes, dtype=np.bool_)
    great = np.zeros(total_notes, dtype=np.bool_)
    for sec in trace:
        activation_index = int(sec["activation_index"])
        fever_end_index = int(sec["fever_end_index"])
        forced_start = int(sec.get("forced_run_start_index", sec["forced_start_index"]))
        forced_prefix = int(sec["forced_run_count"])
        if activation_index < 0 or fever_end_index < activation_index or fever_end_index > total_notes:
            raise ValueError("FG trace contains an invalid activation/fever interval")
        if forced_start < 0 or forced_start + forced_prefix > total_notes:
            raise ValueError("FG trace contains an invalid forced-prefix interval")
        fever[activation_index:fever_end_index] = True
        great[forced_start : forced_start + forced_prefix] = True
        if str(sec.get("activation_judgment") or "") == "late_great":
            great[activation_index] = True
        early_start = int(sec.get("early_great_start", -1))
        early_end = int(sec.get("early_great_end", -1))
        if early_start >= 0:
            if early_end <= early_start or early_end > total_notes:
                raise ValueError("FG trace contains an invalid early-Great tail interval")
            great[early_start:early_end] = True

    head_len = min(total_notes, 100)
    if bits_for_head(fever, head_len) != [int(surface.fever0), int(surface.fever1), int(surface.fever2), int(surface.fever3)]:
        raise ValueError("trace-derived Fever head mask does not match persisted response_surface")
    if bits_for_head(great, head_len) != [int(surface.great0), int(surface.great1), int(surface.great2), int(surface.great3)]:
        raise ValueError("trace-derived Great head mask does not match persisted response_surface")
    body_slice = slice(head_len, total_notes)
    body_counts = [
        int(np.count_nonzero(fever[body_slice])),
        int(np.count_nonzero(great[body_slice])),
        int(np.count_nonzero(np.logical_and(fever, great)[body_slice])),
    ]
    surface_counts = [int(surface.body_fever), int(surface.body_great), int(surface.body_fever_great)]
    if body_counts != surface_counts:
        raise ValueError(
            f"trace-derived body counts {body_counts} do not match persisted response_surface {surface_counts}"
        )
    return fever, great


@dataclass(frozen=True)
class BezierDist:
    x0: float
    y0: float
    x1: float
    y1: float
    x2: float
    y2: float
    x3: float
    y3: float
    segments: int = 10

    def _samples(self) -> list[tuple[float, float]]:
        samples = [(0.0, 0.0)]
        prev_x = float(self.x0)
        prev_y = float(self.y0)
        dist = 0.0
        t = 0.0
        for _ in range(int(self.segments)):
            t += 1.0 / float(self.segments)
            x = bezier_val(self.x0, self.x1, self.x2, self.x3, t)
            y = bezier_val(self.y0, self.y1, self.y2, self.y3, t)
            # SPVector.magnitude rounds the squared components before summing.
            dist += math.sqrt((x - prev_x) ** 2 + (y - prev_y) ** 2)
            samples.append((t, dist))
            prev_x = x
            prev_y = y
        return samples

    def get_y_for_distance_pct(self, pct: float) -> float:
        samples = self._samples()
        total_dist = float(samples[-1][1])
        target = max(0.0, min(1.0, float(pct))) * total_dist
        if target >= total_dist:
            t = 1.0
        else:
            lo = 0
            hi = len(samples) - 1
            while hi - lo > 1:
                mid = math.floor((lo + hi) * 0.5)
                if float(samples[mid][1]) < target:
                    lo = mid
                else:
                    hi = mid
            t0, d0 = samples[lo]
            t1, d1 = samples[hi]
            t = t0 if d1 == d0 else lerp(t0, t1, (target - d0) / (d1 - d0))
        return bezier_val(self.y0, self.y1, self.y2, self.y3, t)


NEG_80_40 = BezierDist(0, 0, 0.8, 0, 0.9, 0.8, 1, 1)
NEG_40_0 = BezierDist(0, 0, 0.4, 0.1, 1, 0.8, 1, 1)
POS_0_40 = BezierDist(0, 0, 0, 0.4, 0.7, 0.9, 1, 1)
POS_40_80 = BezierDist(0, 0, 0.2, 0.1, 0.4, 1, 1, 1)
POS_80_160 = BezierDist(0, 0, 0, 0.5, 0.6, 1, 1, 1)


def lerp(a: float, b: float, t: float) -> float:
    return (float(b) - float(a)) * float(t) + float(a)


def bezier_val(a: float, b: float, c: float, d: float, t: float) -> float:
    omt = 1.0 - float(t)
    return (omt * omt * omt * float(a)) + (3.0 * float(t) * omt * omt * float(b)) + (3.0 * float(t) * float(t) * omt * float(c)) + (float(t) * float(t) * float(t) * float(d))


def line_y_for_x(x1: float, y1: float, x2: float, y2: float, x: float) -> float:
    m = (float(y1) - float(y2)) / (float(x1) - float(x2))
    return (m * float(x)) + (float(y1) - (m * float(x1)))


def gear_curve(a: float, b: float, c: float, d: float, e: float, stat: int) -> float:
    v = max(-80, min(160, int(stat)))
    if v > 0:
        if v < 40:
            return lerp(c, d, POS_0_40.get_y_for_distance_pct(line_y_for_x(0, 0, 40, 1, v)))
        if v > 80:
            return lerp(e, e + (e - d) * 0.35, POS_80_160.get_y_for_distance_pct(line_y_for_x(80, 0, 160, 1, v)))
        return lerp(d, e, POS_40_80.get_y_for_distance_pct(line_y_for_x(40, 0, 80, 1, v)))
    if v < 0:
        if v > -40:
            return lerp(b, c, NEG_40_0.get_y_for_distance_pct(line_y_for_x(-40, 0, 0, 1, v)))
        return lerp(a, b, NEG_80_40.get_y_for_distance_pct(line_y_for_x(-80, 0, -40, 1, v)))
    return float(c)


def combo_multiplier_for_chain(combo_stat: int, chain: int) -> float:
    threshold3 = gear_curve(600, 450, 100, 20, 10, HIDDEN_COMBO_THRESHOLD_STAT)
    t1 = math.floor(threshold3 * 0.25)
    t2 = math.floor(threshold3 * 0.5)
    t3 = float(threshold3)
    v = gear_curve(0, 0.25, 1, 1.4, 1.6, combo_stat)
    m1 = 1.0 + (v * 0.25)
    m2 = 1.0 + (v * 0.5)
    m3 = 1.0 + v
    chain_f = float(chain)
    if chain_f <= t1:
        return line_y_for_x(0, 1, t1, m1, chain_f)
    if chain_f <= t2:
        return line_y_for_x(t1, m1, t2, m2, chain_f)
    if chain_f <= t3:
        return line_y_for_x(t2, m2, t3, m3, chain_f)
    return float(m3)


def score_from_game_source(
    *,
    stats: dict[str, int],
    primary_color: str,
    secondary_color: str,
    fever_mask: np.ndarray,
    great_mask: np.ndarray,
) -> int:
    pp_points = math.floor(gear_curve(50, 100, 200, 350, 450, int(stats["Perfect Points"])))
    fever_mul = gear_curve(1, 1.25, 3, 4.75, 5.25, int(stats["Fever Multiplier"]))
    single_color = not secondary_color or primary_color == secondary_color
    primary_val = int(stats.get(primary_color, 0))
    secondary_val = primary_val if single_color else int(stats.get(secondary_color, 0))
    perfect_base = int(pp_points + math.floor(2 * primary_val) + math.floor(secondary_val))
    great_points = math.floor(gear_curve(35, 75, 150, 225, 300, HIDDEN_GREAT_POINTS_STAT))
    elem_great = (
        2 * primary_val
        if single_color
        else math.floor((4.0 / 3.0) * primary_val) + math.floor((2.0 / 3.0) * secondary_val)
    )
    great_base = int(great_points + elem_great)

    score = 0
    total_notes = int(fever_mask.shape[0])
    for i in range(total_notes):
        chain = i + 1
        combo_mul = combo_multiplier_for_chain(int(stats["Combo Multiplier"]), chain)
        base_value = great_base if bool(great_mask[i]) else perfect_base
        if bool(fever_mask[i]):
            score += math.floor(float(base_value) * combo_mul * float(fever_mul))
        else:
            score += math.floor(float(base_value) * combo_mul)
    return int(score)


def measured_legality_checks(
    *,
    trace: list[dict[str, object]],
    fever_mask: np.ndarray,
    great_mask: np.ndarray,
    chart_ms: np.ndarray,
    scheduled_ms: np.ndarray,
    note_types: np.ndarray,
    perfect_time: int = 0,
) -> dict[str, int]:
    perfect_floor_ms, great_floor_ms = floor_envelopes_ms(chart_ms, note_types)
    tap = _note_times(_statsdict_from({"PerfectTime": perfect_time}))
    tail = tuple(edge * 2 for edge in tap)
    early_tail_notes = 0
    late_great_activations = 0
    held_tail_late_great_activations = 0
    for sec in trace:
        activation_index = int(sec["activation_index"])
        note_type = int(note_types[activation_index])
        offset_ms = float(sec.get("activation_hit_offset_ms", 0.0) or 0.0)
        edges = _JUDGE_EDGES_TAIL if note_type == TAIL_NOTE_TYPE else _JUDGE_EDGES_TAP
        result = _judge_with_edges(offset_ms, edges)
        judgment = str(sec.get("activation_judgment") or "")
        lower = float(sec.get("activation_hit_window_lower_ms", 0.0) or 0.0)
        upper = float(sec.get("activation_hit_window_upper_ms", 0.0) or 0.0)
        hit_ms = float(sec.get("activation_hit_ms", 0.0) or 0.0)
        if judgment == "late_great":
            late_great_activations += 1
            if note_type == TAIL_NOTE_TYPE:
                held_tail_late_great_activations += 1
            if result != "great" or offset_ms <= 0:
                raise ValueError(
                    f"late_great activation {activation_index} offset {offset_ms:.3f}ms is outside the legal raw late-Great window"
                )
        elif judgment == "perfect":
            if result != "perfect":
                raise ValueError(
                    f"perfect activation {activation_index} offset {offset_ms:.3f}ms is outside the legal Perfect window"
                )
        else:
            raise ValueError(f"unsupported activation_judgment {judgment!r}")
        if not (lower <= hit_ms <= upper):
            raise ValueError(
                f"activation {activation_index} hit_ms {hit_ms:.3f} is outside the persisted witness interval [{lower:.3f}, {upper:.3f}]"
            )

        # The search stores a nominal witness at zero Perfect Time. The final
        # schedule can move it, and the game judges that input with the worn gear.
        activation_ms = float(scheduled_ms[activation_index])
        delta = activation_ms - float(chart_ms[activation_index])
        scheduled_edges = tail if note_type == TAIL_NOTE_TYPE else tap
        actual = _judge_with_edges(delta, scheduled_edges)
        expected = "great" if judgment == "late_great" else "perfect"
        early_start = int(sec.get("early_great_start", -1))
        if early_start >= 0 and not lower <= activation_ms <= upper:
            raise ValueError(f"scheduled activation {activation_index} falls outside its witness interval")
        if not math.isfinite(delta) or actual != expected or delta > _NOTE_REMOVE_MS or (expected == "great" and delta <= 0):
            raise ValueError(f"scheduled activation {activation_index} at {delta:.3f}ms cannot be {judgment}")

        if early_start >= 0:
            early_end = int(sec.get("early_great_end", -1))
            fever_end_ms = activation_ms + float(sec["fever_duration_ms"])
            if early_end <= early_start:
                raise ValueError("invalid early-Great tail interval")
            for idx in range(early_start, early_end):
                early_tail_notes += 1
                if not bool(fever_mask[idx]) or not bool(great_mask[idx]):
                    raise ValueError(f"early-Great note {idx} is not marked as Fever+Great")
                edges = tail if note_types[idx] == TAIL_NOTE_TYPE else tap
                delta = float(scheduled_ms[idx]) - float(chart_ms[idx])
                if delta >= 0 or _judge_with_edges(delta, edges) != "great":
                    raise ValueError(f"early-Great note {idx} is outside the equipped early-Great window")
                if not (great_floor_ms[idx] < scheduled_ms[idx] < fever_end_ms <= perfect_floor_ms[idx]):
                    raise ValueError(
                        f"early-Great note {idx} does not satisfy great_floor < hit < fever_end <= perfect_floor"
                    )
    return {
        "early_tail_notes": int(early_tail_notes),
        "late_great_activations": int(late_great_activations),
        "held_tail_late_great_activations": int(held_tail_late_great_activations),
    }


def fetch_best_fg(conn: sqlite3.Connection, mode: str, song_name: str) -> tuple[Loadout, dict]:
    """The top native T5 result and its witness."""
    board = load_boards(conn, mode, song_name, "T5").fg
    if not board:
        raise ValueError(f"no persisted {mode} FG row found for {song_name}")
    best = board[0]
    trace = load_traces(conn, mode, song_name, "T5", [best.loadout_hash])[best.loadout_hash].fg
    return best, trace


def verify_song(conn: sqlite3.Connection, mode: str, song_name: str, chart_path: Path) -> dict[str, object]:
    best, fg_meta = fetch_best_fg(conn, mode, song_name)
    if not isinstance(fg_meta, dict):
        raise ValueError("FG board row has no witness")
    trace = list(fg_meta.get("frontier_trace") or [])
    if not trace:
        raise ValueError("FG row ForceGreats.frontier_trace is empty")

    song = time_song(load_chart(chart_path), mode)
    chart_ms = quantize_to_int_ms(song.chart.timestamps).astype(np.int32)
    note_types = song.chart.note_types
    total_notes = int(chart_ms.shape[0])
    surface = FgResponseSurface(*best.fg.surface)
    fever_mask, great_mask = fever_great_masks_from_trace(trace, total_notes=total_notes, surface=surface)
    stats = dict(zip(STATS, best.fg.stats, strict=True))
    perfect_time = perfect_time_of(best.gear, load_catalog(paths().game_export).gears)
    plan = force_greats_plan(
        frontier_trace=trace, total_notes=total_notes, timestamps=song.chart.timestamps,
        lanes=song.chart.lanes, note_types=note_types, timing_mode=mode,
        perfect_time=perfect_time,
    )
    measured = measured_legality_checks(
        trace=trace,
        fever_mask=fever_mask,
        great_mask=great_mask,
        chart_ms=chart_ms,
        scheduled_ms=plan.hit_ms + plan.delta,
        perfect_time=perfect_time,
        note_types=note_types,
    )

    curves = stat_curves()
    source_score = score_from_game_source(
        stats=stats,
        primary_color=best.primary,
        secondary_color=best.secondary,
        fever_mask=fever_mask,
        great_mask=great_mask,
    )
    exact_score = score_force_greats_response_surface_exact(stats, song, curves, surface)
    optimizer_fg = int(best.fg_score)
    if int(exact_score or 0) != optimizer_fg:
        raise ValueError(f"optimizer FG row {optimizer_fg} does not replay to the persisted exact_rescore {exact_score}")

    delta = optimizer_fg - source_score
    return {
        "song_name": song_name,
        "optimizer_fg": int(optimizer_fg),
        "oracle_fg": int(source_score),
        "delta": delta,
        "status": "LEGAL" if delta == 0 else "OVER-SCORED" if delta > 0 else "UNDER-SCORED",
        "team_buff": best.tier,
        "forced_counts": [int(section["forced_count"]) for section in trace],
        "great95_used": bool(int(measured["early_tail_notes"]) > 0),
        "trace_sections": len(trace),
        "early_tail_notes": int(measured["early_tail_notes"]),
        "late_great_activations": int(measured["late_great_activations"]),
        "held_tail_late_great_activations": int(measured["held_tail_late_great_activations"]),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify FG winners against a game-source score oracle.")
    ap.add_argument("songs", nargs="+", help="one or more 'NAME|DIFFICULTY' (e.g. \"Calamity Fortune|Hard\")")
    ap.add_argument("--db", default=".calc/oracle_verify.db", help="isolated DB path (default .calc/oracle_verify.db)")
    ap.add_argument("--repeats", type=int, default=1, help="SongRepeats per song (default 1)")
    ap.add_argument("--reuse-db", action="store_true", help="do not wipe the isolated DB before solving")
    ap.add_argument("--no-run", action="store_true", help="skip solving and verify the existing isolated DB")
    args = ap.parse_args(argv)

    specs = [parse_song_arg(arg) for arg in args.songs]
    resolved = [resolve_chart(name_q, difficulty) + (difficulty,) for name_q, difficulty in specs]
    db_path = Path(args.db) if os.path.isabs(args.db) else (REPO / args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    for song_name, chart_path, difficulty in resolved:
        print(f"resolved: {song_name} [{difficulty}] -> {chart_path}")

    if not args.no_run:
        if not args.reuse_db:
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(db_path) + suffix)
                if p.exists():
                    p.unlink()
        for idx, (song_name, _chart_path, difficulty) in enumerate(resolved):
            print(f"  solving: {song_name} ({difficulty}) [repeats={args.repeats}] ...", flush=True)
            run_solve(song_name, difficulty, db_path, args.repeats, idx)

    if not db_path.exists():
        _fail(f"DB not found: {db_path} (run without --no-run first)")

    conn = schema.connect(db_path)
    try:
        had_mismatch = False
        for (song_name, chart_path, _difficulty), mode in itertools.product(resolved, TIMING_MODES):
            result = verify_song(conn, mode, song_name, chart_path)
            print("=" * 78)
            print(f"SONG: {result['song_name']} ({mode})")
            print(
                f"  optimizer_fg = {int(result['optimizer_fg']):,}   oracle_fg = {int(result['oracle_fg']):,}   "
                f"delta = {int(result['delta']):,}   status = {result['status']}"
            )
            print(
                f"  team_buff={result['team_buff']}  forced_counts={result['forced_counts']}  "
                f"great95_used={result['great95_used']}  trace_sections={result['trace_sections']}"
            )
            print(
                f"  early_tail_notes={result['early_tail_notes']}  late_great_activations={result['late_great_activations']}  "
                f"held_tail_late_great_activations={result['held_tail_late_great_activations']}"
            )
            had_mismatch = had_mismatch or (str(result["status"]) != "LEGAL")
        return 1 if had_mismatch else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
