"""The :8765 service's lookup process: one JSON request per stdin line, a framed header and JSON body per stdout line, in arrival order.

A process of its own has its own GPU context and so its own command queue. A lookup waits for the command buffer the GPU is
running, never for a turn on the solve worker's executor, and it runs at normal priority where the solve worker runs in the
background. Its main thread is its GPU owner, as macOS asks. Prepared songs stay warm, the most recently used first.

A request with "prepare" readies its song, and with an accuracy the walk a lookup at that accuracy starts with: the website
sends it while the player types the row. The process compiles its kernels on lookups of its own before it reads a request.
"""

from __future__ import annotations

import contextlib
import orjson
import os
from pathlib import Path
import sys
from collections import OrderedDict
from dataclasses import replace
from typing import Any

import numpy as np

from gear_optimizer.chart import load_chart
from gear_optimizer.data.game_export import Catalog, load_catalog
from gear_optimizer.domain.frontier_types import FgResponseSurface
from gear_optimizer.gamedata import StatCurves, stat_curves
from gear_optimizer.score import factors, fg_surface_score
from gear_optimizer.settings import paths

from .loadouts import PRICED
from .timelines import PlayInfo, warm_song
from .song_prep import ReverseSong, prepare_song
from .lookup import Reverse, reverse_score
from .partial_sets import guess_set

_SONGS_KEPT = 8
# The share of a song's top the start-up lookup asks about: a bare score there was some released set's on 24 of 24 charts
# spread over the catalog's sizes (21 at 0.97, 12 at 0.98, 1 at 0.99).
_WARM_HEIGHT = 0.95


def _song(path: str, songs: OrderedDict[str, ReverseSong], catalog: Catalog, curves: StatCurves) -> ReverseSong:
    if path not in songs:
        songs[path] = prepare_song(load_chart(Path(path)), catalog, curves)
        while len(songs) > _SONGS_KEPT:
            songs.popitem(last=False)
    songs.move_to_end(path)
    return songs[path]


def answer(request: dict[str, Any], songs: OrderedDict[str, ReverseSong], catalog: Catalog, curves: StatCurves) -> Reverse | dict[str, bool]:
    song = _song(request["chartPath"], songs, catalog, curves)
    if request.get("prepare"):
        warm_song(song, request.get("accuracy"))
        return {"prepared": True}
    play = PlayInfo(request["score"], request.get("accuracy"), request.get("casualScore"), request.get("gearMultiplier"), request.get("gearPower"), request.get("matchMode", "Compete"))
    return reverse_score(play, song)


def _compile_kernels(catalog: Catalog, curves: StatCurves) -> None:
    """Lookups on the first Easy chart that reach the lookup's kernels, so no player's lookup compiles one (the GPU's take ~1 s,
    numba's of the files a deploy changed half a minute): a bare score a little under the chart's top, where released sets
    play; the first set it names played with Greats on its first four head notes, placed by its Casual score and then by its
    Gear Multiplier, which leaves the hundreds of places the narrow rows pass takes; and a guess below max level. Left for a
    player's lookup: the hit order of a Force Great plan (trace.hit_schedule.input_order), which no made-up play reaches."""
    chart = load_chart(min(paths().chart_dir("Easy").glob("*.txt")))
    song = prepare_song(chart, catalog, curves)
    for found in reverse_score(PlayInfo(int(_WARM_HEIGHT * song.top)), song).sets[:1]:
        power = 5 * sum(found.stats[stat] for stat in PRICED) + 4 * found.stats[chart.primary] + 2 * found.stats[chart.secondary]
        score = fg_surface_score(factors(found.stats, curves, chart.primary, chart.secondary), found.surface._replace(great0=15), chart.total_notes)
        a, b, c, d = song.chart_head[0].tolist()
        casual = fg_surface_score(song.naked, FgResponseSurface(a, b, c, d, 15, 0, 0, 0, int(song.chart_fever[0]), 0), chart.total_notes)
        played = PlayInfo(score, 100.0 - 100.0 / chart.total_notes, casual, None, power)
        reverse_score(played, song)
        reverse_score(replace(played, casual_score=None, gear_multiplier=round(score / casual, 2)), song)
    guess_set(song.partial, np.zeros(6, dtype=np.int64), 1)


def main() -> int:
    from gear_optimizer.core.logging_config import configure_default_logging
    from gear_optimizer.core.memory import (
        compute_memory_guard_limit,
        memory_release_requested,
        set_memory_watchdog_limit,
    )
    from gear_optimizer.settings import read_run_settings

    answers = sys.stdout.buffer
    with open(os.devnull, "w", encoding="utf-8") as devnull, contextlib.redirect_stdout(devnull):
        sys.__stdout__ = devnull
        configure_default_logging()
        from gear_optimizer.gpu.executor import is_fatal_gpu_error

        catalog, curves = load_catalog(paths().game_export), stat_curves()
        _compile_kernels(catalog, curves)
        set_memory_watchdog_limit(compute_memory_guard_limit(read_run_settings()))
        songs: OrderedDict[str, ReverseSong] = OrderedDict()
        for line in sys.stdin.buffer:
            request = orjson.loads(line)
            data = b""
            try:
                # Surface named tuples are JSON arrays. Hit offsets use integer note indices.
                data = orjson.dumps(answer(request, songs, catalog, curves), default=list,
                                    option=orjson.OPT_NON_STR_KEYS | orjson.OPT_SERIALIZE_NUMPY)
                reply = {"ok": True}
            except Exception as exc:
                # A failed request leaves nothing behind; the process keeps serving unless its GPU is gone.
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "restart": is_fatal_gpu_error(exc)}
            except BaseException as exc:
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "restart": True}
            reply["id"] = request["id"]
            if memory_release_requested():
                reply["restart"] = True
            answers.write(orjson.dumps(reply) + b"\t" + data + b"\n")
            answers.flush()
            if reply.get("restart") or memory_release_requested():
                break
    return 0


if __name__ == "__main__":
    from gear_optimizer.gpu.reverse_lines import finalize_taichi

    try:
        raise SystemExit(main())
    finally:
        finalize_taichi("reverse worker shutdown")
