"""A run's queue: the solves (one chart in one timing mode) of its charts, unsolved first, then least recently solved.

Charts: Data/<Difficulty>/*.txt for config.ini's Difficulty, kept when their Song Name contains Song_Name and their
colors are among TargetPrimary / TargetSecondary (comma, pipe or slash lists; All, Any or * for every color). A chart is
solved in its Timing Mode header's mode, else in both, Precise first. The results database orders the solves: the
ones it has not stored (by chart), then the stored ones by when they were last solved, so a stopped run continues
where it stopped. Each solve runs SongRepeats times; SongQueueLimit keeps the first N runs (0: all).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from gear_optimizer import settings
from gear_optimizer.chart import Chart, parse_chart, read_header
from gear_optimizer.core.timing_modes import NON_PRECISE, TIMING_MODES
from gear_optimizer.domain.jobs import SharedRunContext, SongTask
from gear_optimizer.settings import DIFFICULTIES, RunSettings
from gear_optimizer.store import db, schema

logger = logging.getLogger(__name__)

_SOLVE_ORDER = tuple(mode for mode in TIMING_MODES if mode != NON_PRECISE) + (NON_PRECISE,)


def build_queue(run: RunSettings, context: SharedRunContext) -> list[SongTask]:
    """The run's solves in queue order, each SongRepeats run a task."""
    charts = [chart for difficulty in _difficulties(run) for chart in _charts(difficulty, run)]
    last_solved = _last_solved(charts)
    solves = [(chart, mode) for chart in charts for mode in _modes(chart, run)]
    solves.sort(key=lambda solve: _queue_key(solve, last_solved))
    tasks = _tasks(solves, run, context)
    if run.song_queue_limit:
        tasks = tasks[: run.song_queue_limit]
    unsolved = sum(1 for chart, mode in solves if (mode, chart.name) not in last_solved)
    logger.info(f"[Queue] {len(tasks)} run(s) of {len(solves)} solve(s) ({unsolved} never stored) from {len(charts)} "
                f"chart(s) (Difficulty={run.difficulty}, SongQueueLimit={run.song_queue_limit})")
    return tasks


def chart_tasks(path: Path, run: RunSettings, context: SharedRunContext) -> list[SongTask]:
    """One chart's solves, for a caller that picks the chart itself (the service)."""
    chart = _Chart(path, "Hard", read_header(path))
    return _tasks([(chart, mode) for mode in _modes(chart, run)], run, context)


def chart_tasks_from_text(
    chart_text: str, run: RunSettings, context: SharedRunContext, *, source: str = "<memory>"
) -> list[SongTask]:
    """One in-memory chart's solves without touching disk (the service worker's hot path)."""
    parsed = parse_chart(chart_text, source=source)
    chart = _Chart(source, "Hard", parsed.header, parsed=parsed)
    return _tasks([(chart, mode) for mode in _modes(chart, run)], run, context)


class _Chart:
    __slots__ = ("path", "name", "difficulty", "header", "parsed")

    def __init__(self, path: Path | str, difficulty: str, header, *, parsed: Chart | None = None):
        name = header.get("Song Name", "")
        if not name:
            raise ValueError(f"{path}: chart has no Song Name header")
        self.path, self.name, self.difficulty, self.header, self.parsed = str(path), name, difficulty, header, parsed


def _difficulties(run: RunSettings) -> tuple[str, ...]:
    wanted = run.difficulty.strip().capitalize()
    return (wanted,) if wanted in DIFFICULTIES else DIFFICULTIES


def _color_filter(raw: str) -> set[str] | None:
    """The colors a target allows, lowercased; None when it allows every color."""
    colors = {token.strip().lower() for token in re.split(r"[,|/]", raw or "") if token.strip()}
    return None if not colors or colors & {"all", "any", "*"} else colors


def _charts(difficulty: str, run: RunSettings) -> list[_Chart]:
    name_filter = run.song_name.strip().lower()
    primary, secondary = _color_filter(run.target_primary), _color_filter(run.target_secondary)
    folder = settings.paths().chart_dir(difficulty)
    out = []
    for path in sorted(folder.glob("*.txt")) if folder.is_dir() else ():
        chart = _Chart(path, difficulty, read_header(path))
        colors = (chart.header.get("Primary Color", "").strip().lower(),
                  chart.header.get("Secondary Color", "").strip().lower())
        if name_filter in chart.name.lower() and (primary is None or colors[0] in primary) and (
            secondary is None or colors[1] in secondary
        ):
            out.append(chart)
    return out


def _modes(chart: _Chart, run: RunSettings) -> tuple[str, ...]:
    """The timing modes a chart is solved in: its Timing Mode header's (a custom solve's), else both."""
    mode = chart.header.get("Timing Mode", "").strip().lower()
    return (mode,) if mode else (run.precise_mode, NON_PRECISE)


def _last_solved(charts: list[_Chart]) -> dict[tuple[str, str], float]:
    """(mode, song) -> when the results database last stored a solve of it."""
    names = {chart.name for chart in charts}
    conn = schema.connect(settings.paths().database)
    try:
        return {(mode, name): when for mode in _SOLVE_ORDER for name, when in db.last_updated(conn, mode, names).items()}
    finally:
        conn.close()


def _queue_key(solve: tuple[_Chart, str], last_solved: dict[tuple[str, str], float]) -> tuple:
    chart, mode = solve
    when = last_solved.get((mode, chart.name))
    return (when is not None, when or 0.0, chart.name.casefold(), DIFFICULTIES.index(chart.difficulty), chart.path,
            _SOLVE_ORDER.index(mode))


def _tasks(solves: list[tuple[_Chart, str]], run: RunSettings, context: SharedRunContext) -> list[SongTask]:
    return [
        SongTask(chart.path, chart.name, mode, context, repeat, run.song_repeats, chart=chart.parsed)
        for chart, mode in solves
        for repeat in range(1, run.song_repeats + 1)
    ]
