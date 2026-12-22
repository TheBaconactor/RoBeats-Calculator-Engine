"""Match visible stat lines to equipped sets and replay candidates."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from itertools import islice
from math import comb, floor

import numpy as np

from gear_optimizer.core.team_buff import team_buff_effect
from gear_optimizer.domain.frontier_types import FgResponseSurface
from gear_optimizer.gamedata import ELEMENTS, worn_mini_stats
from gear_optimizer.gpu.reverse_lines import (
    MAX_CLASSES,
    MAX_ROWS,
    LineQuery,
    line_rows,
    scan_order,
)
from gear_optimizer.score import Factors, factors, fg_surface_score
from gear_optimizer.stats import GEM_KINDS, apply_gems, named_loadout_stats, total

from . import loadouts, partial_sets
from .greats import (
    ROW_COLUMNS,
    cell_lines,
    explanation_costs,
    great_points_fit,
    head_witness,
)
from .partial_sets import guess_set
from .ranking import gap_cost, line_costs, select_lines
from .song_prep import _AXIS, _ITEMS_PER_TARGET, ReverseSong, Timelines
from .timelines import _GREATS_SEARCHED, PlayInfo, _classes_of, _great_losses, _timelines_of

# Budgets in (surface, CM, FM, base) tuples. Planned fever timings can occur late near the ceiling.
_LINE_BASES = 5_000_000
_TOP_LINE_BASES = 90_000_000
_LINES_HELD = 1024
_WIDE_UNDER = 4096
_PLAN_HEIGHT = 0.95
_HEAD_CHANCE = 0.01  # and leaves out head Greats beyond what chance gives this share of plays
_UNNAMED_AT_TOP = 50.0  # up there a line no released max-level set reaches comes last: gear below max does not get there
_LOG_FACTORIAL = np.concatenate(([0.0], np.cumsum(np.log(np.arange(1, _GREATS_SEARCHED + 2)))))

# Weigh candidates in widening bands of shortfall and replay the most plausible sets first.
_SETS_PER_LINE = 16
_SETS_WEIGHED = 64
_FIRST_BAND = 0.005
_SHORTFALL_COST = 0.5
_SETS_TRIED = 512
_ROWS_PER_SET = 32

# Gear triple probes and bucket matches per search and per line.
_GUESS_LINE_WORK = 24_000
_GUESS_WORK = 8 * _GUESS_LINE_WORK
_SEARCH_ITEMS = 8_000_000
_PLAN_SEARCH_ITEMS = 80_000_000  # at a song's top few lines have a loadout, and the one a plan wears can lie anywhere among them

# --- the stat lines of a score ---------------------------------------------------


@dataclass(frozen=True, slots=True, eq=False)
class FoundLines:
    """Lines in item search order. The span of each line indexes its supporting rows in held."""

    timelines: Timelines
    query: LineQuery
    targets: np.ndarray
    plays: np.ndarray
    costs: np.ndarray
    offsets: np.ndarray
    max_level_weight: float  # how strongly a full loadout predicts this score
    rows: np.ndarray
    held: np.ndarray
    spans: np.ndarray
    complete: bool
    surfaces: dict = field(default_factory=dict)


def stat_keys(rows: np.ndarray) -> np.ndarray:
    """Encode CM, FM, FT, FF and PP in their shared sort and intersection order."""
    return rows[:, 1] * _AXIS**4 + rows[:, 2] * _AXIS**3 + rows[:, 3] * _AXIS**2 + rows[:, 4] * _AXIS + rows[:, 7]


def _stat_lines(song: ReverseSong, timelines: Timelines, query: LineQuery) -> FoundLines:
    """The lines of a query, the plausible first: a play near chart time, gems a player would leave alone."""
    points = song.curves.f64["Perfect Points"]
    packed, complete = line_rows(song.gpu, timelines.tables, query)
    # Restore deterministic order by (surface, CM, FM, base) and the scan within each GPU thread.
    thread = (packed[:, 0].astype(np.int64) << 36) | (packed[:, 1].astype(np.int64) << 20) | packed[:, 2]
    packed = packed[scan_order(packed, thread, query.classes, points)]
    rows = np.empty((packed.shape[0], ROW_COLUMNS), dtype=np.int64)
    rows[:, 0], rows[:, 1], rows[:, 2], rows[:, 3] = packed[:, 0], packed[:, 1] >> 8, packed[:, 1] & 255, packed[:, 2]
    rows[:, 4], rows[:, 5], rows[:, 6], rows[:, 7] = packed[:, 3] >> 16, packed[:, 4], packed[:, 5], packed[:, 3] & 65535
    held, written = cell_lines(
        rows,
        query.power,
        points,
        (timelines.bands, timelines.cell_start, timelines.cells),
        (song.vertex_values, song.vertex_prices),
        MAX_ROWS,
    )
    complete = complete and written <= MAX_ROWS
    keys = (stat_keys(held) + 1) * (1 << 16) + held[:, 5]
    ordered = np.argsort(keys, kind="stable")
    held, keys = held[ordered], keys[ordered]
    first = np.flatnonzero(np.concatenate(([True], keys[1:] != keys[:-1])))[: None if keys.shape[0] else 0]
    targets = np.column_stack((rows[held[first, 0], 0], held[first, 1:8]))
    spans = np.column_stack((first, np.concatenate((first[1:], [keys.shape[0]]))[: first.shape[0]]))
    plays = np.empty(targets.shape[0])
    explanation_costs(held, rows, query.classes, (song.chart_fever, timelines.tables.body_fever, *song.notes[::-1], _LOG_FACTORIAL), spans, plays)
    costs, offsets, weight = line_costs(targets, song.space.gems, song.score_tables, plays, query.greats, query.power, query.score / song.top)
    shuffled = np.random.default_rng(0).permutation(costs.shape[0])
    plausible = shuffled[np.argsort(costs[shuffled], kind="stable")]
    return FoundLines(timelines, query, targets[plausible], plays[plausible], costs[plausible], offsets[plausible], weight, rows, held, spans[plausible], complete)


# --- the sets that reach a line ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FoundSet:
    """A released set that reproduces the score on its surface. The gem gap measures the best one-gem improvement."""

    gear: tuple[str, ...]
    minis: tuple[str, ...]
    gems: dict[str, int]
    element: str
    team_buff: str
    team_color: str
    stats: dict[str, int]
    surface: FgResponseSurface
    gem_gap: float
    cost: float = 0.0  # ranking cost of the loadout, lower first
    hits: dict[int, float] | None = None  # the play's hit offsets in ms, per note off its chart time (replay.play_offsets)
    mini_states: tuple[tuple[int, int, int], ...] = ()  # per mini (rank, level, ascension) of a guessed set; none at max


@dataclass(frozen=True, slots=True)
class StatLine:
    """Final stats that give the score; cost: how far-fetched the likeliest play behind them is, lower first; named: a released
    max-level set reaches them."""

    combo_multiplier: int
    fever_multiplier: int
    fever_time: int
    fever_fill_rate: int
    perfect_points: int  # negative when the row shows no Gear Power
    base: int
    cost: float
    named: bool


def _head_of(song: ReverseSong, line: tuple[int, int, int, int], worn: Factors, words: list[int]) -> list[int] | None:
    """The head notes a class loses its head Greats on, exact to the point, or None: a class that holds only their sum finds
    notes outside fever by a walk. line: (class's head Greats, its lowest and highest Casual loss, the score they lose)."""
    held, casual_low, casual_high, wanted = line
    head = song.notes[0]
    gear = _great_losses(worn, head)
    gear[np.unpackbits(np.asarray(words, dtype="<u4").view(np.uint8), bitorder="little")[:head].astype(bool)] = -1
    out = np.empty(held, dtype=np.int64)
    return out.tolist() if head_witness(gear, _great_losses(song.naked, head), held, (wanted, casual_low, casual_high), out) else None


def _played_surface(song: ReverseSong, scored: Factors, row: np.ndarray, lines: FoundLines) -> FgResponseSurface | None:
    """The surface of a row at a loadout's own stats, if its class gives the score: a play's timeline and Greats."""
    u, c, fevered = int(row[0]), int(row[4]), int(row[7])
    tables, classes = lines.timelines.tables, lines.query.classes
    words = tables.words[u].tolist()
    body_fever = int(tables.body_fever[u])
    perfect = FgResponseSurface._make((*words, 0, 0, 0, 0, body_fever, 0, 0))
    if classes.shape[0] == 0:
        return perfect
    clean = fg_surface_score(scored, perfect, song.chart.total_notes)
    spec = classes[c].tolist()
    held, body = spec[0], spec[1]
    body_loss = fevered * (floor(scored.base * scored.combo * scored.fever) - floor(float(scored.great_base) * scored.combo * scored.fever))
    body_loss += (body - fevered) * (floor(scored.base * scored.combo) - floor(float(scored.great_base) * scored.combo))
    notes = [note for note in spec[4:7] if note >= 0]
    if held and spec[4] < 0:
        notes = _head_of(song, (held, spec[7], spec[8], clean - lines.query.score - body_loss), scored, words)
    if notes is None:
        return None
    great_words = [0, 0, 0, 0]
    for note in notes:
        great_words[note >> 5] |= 1 << (note & 31)
    return FgResponseSurface._make((*words, *great_words, body_fever, body, fevered))


def _matching_surface(song: ReverseSong, stats: dict[str, int], lines: FoundLines, t: int) -> FgResponseSurface | None:
    """Find the surface reproducing this score before constructing a released set."""
    chart = song.chart
    scored = factors(stats, song.curves, chart.primary, chart.secondary)
    rows = lines.rows[lines.held[lines.spans[t, 0] : lines.spans[t, 1], 0]]
    fitting = rows if lines.query.classes.shape[0] == 0 else rows[rows[:, 5] == scored.great_base]
    for row in fitting[:_ROWS_PER_SET]:
        key = (*row.tolist(), scored.great_base)
        if key not in lines.surfaces:
            lines.surfaces[key] = _played_surface(song, scored, row, lines)
        surface = lines.surfaces[key]
        if surface is not None and fg_surface_score(scored, surface, chart.total_notes) == lines.query.score:
            return surface
    return None


def _named_set(song: ReverseSong, found: np.ndarray, lines: FoundLines, gem_gap: float) -> FoundSet | None:
    """A search's loadout (a loadouts.search_targets row), if a row of its line gives the score at the loadout's own Great points."""
    gear = tuple(song.space.names[i] for i in found[:6].tolist())
    minis = tuple(song.space.names[i] for i in found[6:9].tolist())
    pp, cm, fm, ft, ff, element_gems, element_row = found[9:16].tolist()
    colors = {loadouts.PRIMARY: song.space.primary, loadouts.SECONDARY: song.space.secondary}
    element = colors.get(element_row, next(color for color in ELEMENTS if color not in colors.values()))
    gems = dict(zip(GEM_KINDS, (pp, cm, fm, ft, ff, element_gems)))
    fixed = song.fixed[found[17]]
    stats = named_loadout_stats(team_buff_effect(fixed.tier, fixed.team_color), gear, minis, song.gears, song.minis, gems, element)
    surface = _matching_surface(song, stats, lines, int(found[16]))
    if surface is None:
        return None
    return FoundSet(gear, minis, gems, element, fixed.tier, fixed.team_color, stats, surface, gem_gap)


def _guessed_set(song: ReverseSong, lines: FoundLines, t: int, budget: int) -> tuple[FoundSet | None, int]:
    """partial_sets' guess at line t, one no max-level set reaches, within `budget` gear probes and matches, and how many it visited;
    None without the line's Perfect Points stat (a row with no Gear Power) or a guess that fits."""
    chart, space, line = song.chart, song.partial, lines.targets[t]
    stat = int(line[7])
    if stat < 0:
        return None, 0
    elements = int(line[5]) - int(song.curves.f64["Perfect Points"][stat])
    row, used = guess_set(space, np.asarray([stat, *line[1:5].tolist(), elements], dtype=np.int64), budget)
    if row is None:
        return None, used
    gear = tuple(space.names[i] for i in row[partial_sets.GEAR].tolist() if i >= 0)
    minis = tuple(space.mini_names[i] for i in row[partial_sets.MINIS].tolist() if i >= 0)
    worn = tuple(zip(row[partial_sets.RANKS].tolist(), row[partial_sets.LEVELS].tolist(), row[partial_sets.ASCENSIONS].tolist()))[:len(minis)]
    gems = dict(zip(GEM_KINDS, (*row[partial_sets.GEMS].tolist(), int(row[partial_sets.ELEMENT_GEMS]))))
    element = chart.primary if row[partial_sets.ELEMENT_ROW] == loadouts.PRIMARY else song.space.secondary
    fixed = song.fixed[int(row[partial_sets.FIXED])]
    items = [song.gears[name].stats for name in gear] + [worn_mini_stats(song.catalog_minis[name], state, chart.name, chart.primary, chart.secondary) for name, state in zip(minis, worn)]
    stats = apply_gems(total(team_buff_effect(fixed.tier, fixed.team_color), *items), gems, element)
    surface = _matching_surface(song, stats, lines, t)
    if surface is None:
        return None, used
    return FoundSet(gear, minis, gems, element, fixed.tier, fixed.team_color, stats, surface, 0.0, mini_states=worn), used


def _ranked_sets(song: ReverseSong, lines: FoundLines, t: int, cost: float, found: np.ndarray, gaps: np.ndarray, shortfall: float) -> Iterator[FoundSet]:
    """Compare sets across lines by color rank, one-gem improvement and item shortfall at the line's prices."""
    target = lines.targets[t]
    items = found[:, :9]
    given = song.vertices[2][target[6], items].sum(axis=1) / target[5]
    penalty = song.space.color_cost[items].sum(axis=1) + 1000 * gaps + 100 * given
    for r in np.argsort(gaps + shortfall * given, kind="stable").tolist():
        made = _named_set(song, found[r], lines, float(gaps[r]))
        if made is not None:
            yield replace(made, cost=float(penalty[r]) if lines.query.power >= 0 else cost)


def _shortlist(lines: FoundLines, ids: np.ndarray, gaps: np.ndarray, reached: int, at_top: bool) -> Iterator[tuple[int, float, int, int]]:
    """IDs are ordered by line then gap. A real set carries more evidence when few lines have one."""
    first = np.flatnonzero(np.diff(ids, prepend=-1))
    changed = ids[first]
    actual = gap_cost(lines.plays[changed], gaps[first], lines.query.greats)
    updated = actual + lines.offsets[changed] - np.log((reached + 1.0) / (len(changed) + 1.0))
    weight = lines.max_level_weight
    updated = weight * updated + (1 - weight) * lines.costs[changed]
    chosen, costs = select_lines(lines.costs, changed, updated, _UNNAMED_AT_TOP if at_top else 0.0, _SETS_TRIED)
    return zip(chosen.tolist(), costs.tolist(), np.searchsorted(ids, chosen), np.searchsorted(ids, chosen, side="right"))


def _sets_of(play: PlayInfo, song: ReverseSong, greats: int, limit: int) -> tuple[list[FoundSet], list[StatLine], int, bool]:
    """The likeliest lines of a full combo with this many Greats and the sets that reach them: sets, lines, how many lines there
    are, and whether every line was searched."""
    power = -1 if play.gear_power is None else play.gear_power
    at_top = play.score >= _PLAN_HEIGHT * song.top
    bases = _TOP_LINE_BASES if at_top else _LINE_BASES
    every = _classes_of(play, song, greats)
    if every is None:
        return [], [], 0, False
    classes = every
    # Planned fever shifts near the ceiling require a wide search even for a few Greats.
    near = greats > 0 and not at_top
    if near:
        share = song.notes[0] / max(song.chart.total_notes, 1)
        chance = np.cumsum([comb(greats, held) * share**held * (1.0 - share) ** (greats - held) for held in range(greats + 1)])
        classes = every[every[:, 0] <= int(np.searchsorted(chance, 1.0 - _HEAD_CHANCE))]
    if classes.shape[0] > MAX_CLASSES:
        return [], [], 0, False
    lines = _stat_lines(song, _timelines_of(song, greats, near), LineQuery(play.score, power, greats, classes, bases))
    if near and lines.targets.shape[0] < _WIDE_UNDER and every.shape[0] <= MAX_CLASSES:
        wider = _stat_lines(song, _timelines_of(song, greats, False), LineQuery(play.score, power, greats, every, bases))
        if wider.targets.shape[0] >= lines.targets.shape[0]:
            lines, near = wider, False
    if lines.targets.shape[0] == 0:
        return [], [], 0, lines.complete and not near
    budget = _PLAN_SEARCH_ITEMS if at_top else _SEARCH_ITEMS
    found, reached, complete = song.search(lines.targets, power, budget, _LINES_HELD, _SETS_PER_LINE, np.inf)
    gaps, great_points = song.loadout_gaps(found)
    if greats:
        fits = np.empty(found.shape[0], dtype=bool)
        great_points_fit(found, great_points, lines.held, lines.rows, lines.spans, fits)
        found, gaps = found[fits], gaps[fits]
    tries = np.lexsort((gaps, found[:, 16]))
    named: dict[int, list[FoundSet]] = {}
    listed: dict[int, float] = {}
    for t, cost, start, stop in _shortlist(lines, found[tries, 16], gaps[tries], reached, at_top):
        if start < stop:
            idx = tries[start:stop]
            matches = _ranked_sets(song, lines, t, cost, found[idx], gaps[idx], 0.0)
            first = next(matches, None)
            if first is None:
                continue
            step = _FIRST_BAND * float(lines.targets[t, 5])
            best, _, _ = song.search(lines.targets[t : t + 1], power, _ITEMS_PER_TARGET, 1, _SETS_WEIGHED, step)
            best[:, 16] = t
            ranked = _ranked_sets(song, lines, t, cost, best, song.loadout_gaps(best)[0], _SHORTFALL_COST)
            named[t] = list(islice(ranked, _SETS_PER_LINE)) or [first, *matches]
            if not greats and power > 0:
                # A low-cost full build supports its stat line. Count the strongest witness once,
                # independent of how many interchangeable sets the bounded search happened to list.
                cost -= lines.max_level_weight * max(0.0, 25.0 - min(row.cost for row in named[t])) / 4.0
        listed[t] = cost
        if len(listed) >= limit:
            break
    # Far below the ceiling, a max-level match on another line need not explain the likeliest stats.
    budget = _GUESS_LINE_WORK if named and lines.max_level_weight < 1 else 0
    if not at_top and not named:
        budget = _GUESS_WORK
    for t in listed:
        if budget <= 0 or t in named:
            break
        guess, used = _guessed_set(song, lines, t, min(budget, _GUESS_LINE_WORK))
        budget -= used
        if guess is not None:
            named[t] = [replace(guess, cost=listed[t])]
            break
    stat_lines = []
    for t, cost in listed.items():
        cm, fm, ft, ff, base, _, pp = lines.targets[t, 1:8].tolist()
        stat_lines.append(StatLine(cm, fm, ft, ff, pp, base, cost, t in named))
    return [row for t in listed for row in named.get(t, ())], stat_lines, lines.targets.shape[0], lines.complete and complete and not near
