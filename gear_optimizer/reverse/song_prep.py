"""Prepare item prices, timeline bounds and song-specific lookup state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property

import numpy as np

from gear_optimizer.chart import Chart
from gear_optimizer.core.jit_setup import jit
from gear_optimizer.core.team_buff import TEAM_BUFF_TIER_ORDER
from gear_optimizer.data.game_export import Catalog
from gear_optimizer.domain.fever_timeline import calculate_fever_timeline_surface_grid
from gear_optimizer.domain.timing_envelope import fever_axes
from gear_optimizer.frontier.fg_cache_patterns import surface_head_coeffs
from gear_optimizer.gamedata import Gear, Mini, SongMini, StatCurves, empty_stats, song_minis
from gear_optimizer.gpu.reverse_lines import SongTables, SurfaceTables
from gear_optimizer.rules import MAX_STAT
from gear_optimizer.score import HEAD_NOTES, Factors, factors
from gear_optimizer.solver.lagrangian_dual import gem_price_caps, peak_target, reverse_intercept, timing_relief

from . import loadouts
from .fever_reach import FeverSurfaces, fever_surfaces
from .invert import score_ceiling
from .partial_sets import PartialSpace, partial_space

_AXIS = MAX_STAT + 1
_STAT_PRICE_SHARES = (1.0, 0.7)
_POINTS_PRICES = (0.6, 1.5)
_SHARPENING_ROUNDS = 6
_BOUND_STEPS = 100
_PREFERRED_TIER = "T5"
_ITEMS_PER_TARGET = 500_000
_ITEMS_PER_SETUP = 3_000
# The widest Perfect window and the gem counts used to sample its score ceiling.
_WIDEST_PERFECT_TIME = MAX_STAT
_TIME_GEM_COUNTS = (1, 2, 4, 8, 16, 32)


@jit(nopython=True, cache=True)
def _cell_relief(cell_start, cells, prices, relief=None):
    """Per surface and vertex, the most a cell of the surface gives back at the vertex's FT and FF prices."""
    if relief is None:
        relief = np.empty((cell_start.shape[0] - 1, prices.shape[0]))
    relief.fill(-np.inf)
    for u in range(relief.shape[0]):
        for k in range(cell_start[u], cell_start[u + 1]):
            ft, ff = cells[k] // _AXIS, cells[k] % _AXIS
            for j in range(prices.shape[0]):
                relief[u, j] = max(relief[u, j], timing_relief(prices[j], ft, ff))
    return relief


@dataclass(frozen=True, eq=False)
class ReverseSong:
    """A song prepared for lookups: its loadouts and their ceiling over every TeamBuff, each cell's timeline at chart time, and
    what its lookups walked so far, each kept once."""

    chart: Chart
    curves: StatCurves
    gears: Mapping[str, Gear]
    minis: dict[str, SongMini]
    catalog_minis: Mapping[str, Mini]  # the catalog's minis, for a guess's minis below max
    space: loadouts.LoadoutSpace
    fixed: tuple[loadouts.FixedStats, ...]
    fixed_rows: np.ndarray
    tables: loadouts.ValueTables
    partial: PartialSpace  # what partial_sets' guess reads
    vertex_values: np.ndarray
    vertex_prices: np.ndarray
    top: float  # the most any line under the ceiling scores
    line_shape: np.ndarray  # per cell, its chart-time timeline's shape
    chart_fever: np.ndarray  # and its body fever
    chart_head: np.ndarray  # and its head mask
    naked: Factors  # a play's factors with no gear: its Casual score's
    gpu: SongTables
    walks: dict[tuple[int, int], FeverSurfaces]  # _walked
    timelines: dict[tuple, Timelines] = field(default_factory=dict)  # _timelines_of
    casual: dict[tuple, list | None] = field(default_factory=dict)  # _casual_timelines

    @cached_property
    def gear_time(self) -> int:
        strongest: dict[str, int] = {}
        for gear in self.gears.values():
            strongest[gear.slot] = max(strongest.get(gear.slot, 0), gear.perfect_time)
        return sum(strongest.values())

    @property
    def notes(self) -> tuple[int, int]:
        return min(self.chart.total_notes, HEAD_NOTES), max(0, self.chart.total_notes - HEAD_NOTES)

    @property
    def multipliers(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        return self.curves.f64["Combo Multiplier"], self.curves.combo_ramp, self.curves.f64["Fever Multiplier"]

    @property
    def score_tables(self) -> tuple[np.ndarray, ...]:
        return self.line_shape, self.gpu.combo, self.gpu.fever, self.gpu.points

    @cached_property
    def vertices(self) -> tuple[np.ndarray, ...]:
        """Each vertex prices the same catalog for every line and every search of this song."""
        rows = (loadouts.shortfalls(self.space.items, self.space.starts, price, self.fixed_rows, self.gpu.points) for price in self.vertex_prices)
        return self.vertex_values, self.vertex_prices, *map(np.stack, zip(*rows))

    def search(self, targets: np.ndarray, power: int, budget: int, limit: int, per_line: int, step: float) -> tuple[np.ndarray, int, bool]:
        found = np.empty((limit * per_line, 18), dtype=np.int64)
        space = self.space.items, self.space.starts, self.space.gems
        query = targets, power, budget, _ITEMS_PER_TARGET, _ITEMS_PER_SETUP, per_line, step
        done, reached, complete = loadouts.search_targets(space, tuple(self.tables), self.fixed_rows, self.gpu.points, self.vertices, query, found)
        return found[:done], reached, complete

    def loadout_gaps(self, found: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        gaps, greats = np.empty(len(found)), np.empty(len(found), dtype=np.int64)
        loadouts.gem_gaps(found, (self.space.items, self.space.gems), self.fixed_rows, self.score_tables, self.gpu.single_color, gaps, greats)
        return gaps, greats

    @cached_property
    def widest(self) -> tuple[tuple[np.ndarray, np.ndarray, np.ndarray], np.ndarray, list[float]]:
        """What the widest Perfect window needs, built when a prepare or a lookup first asks: its walk as score_ceiling reads
        it, its surfaces' relief, and the ceiling of a build with each count of _TIME_GEM_COUNTS Perfect Time gems."""
        surfaces = _walked(self, _WIDEST_PERFECT_TIME)
        arrays = surfaces.coeffs, surfaces.pattern, surfaces.body_fever
        relief = _cell_relief(surfaces.cell_start, surfaces.cells, self.vertex_prices)
        losses = loadouts.time_gem_losses(self.space, self.vertex_prices)
        return arrays, relief, [
            score_ceiling(arrays, self.multipliers[::2], self.notes, (self.vertex_values - gems * losses, self.vertex_prices, relief), 0.0, np.inf)[0]
            for gems in _TIME_GEM_COUNTS
        ]


def prepare_song(chart: Chart, catalog: Catalog, curves: StatCurves) -> ReverseSong:
    surfaces = fever_surfaces(chart, curves, 0)
    arrays = surfaces.coeffs, surfaces.pattern, surfaces.body_fever
    minis = song_minis(catalog.minis.values(), chart.name, chart.primary, chart.secondary)
    space = loadouts.loadout_space(catalog.gears.values(), minis, chart.primary, chart.secondary)
    items = space.items, space.starts, space.gems
    fixed = sorted(loadouts.fixed_stats(space, TEAM_BUFF_TIER_ORDER), key=lambda row: row.tier != _PREFERRED_TIER)
    fixed_rows = np.stack([row.row for row in fixed])
    points = curves.f64["Perfect Points"]
    combo, fever = curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]
    notes = min(chart.total_notes, HEAD_NOTES), max(0, chart.total_notes - HEAD_NOTES)
    # The ceiling's first vertices: a grid of prices, up to those a stat cannot pass while a gem buys it.
    caps = gem_price_caps(space.gems)
    grid = np.meshgrid(_POINTS_PRICES, *(caps[d] * np.asarray(_STAT_PRICE_SHARES) for d in range(1, 5)), indexing="ij")
    seeds = grid[0].size
    count = seeds + _SHARPENING_ROUNDS
    prices = np.empty((count, 5))
    values = np.empty(count)
    relief = np.empty((len(surfaces.cell_start) - 1, count))
    prices[:seeds] = np.stack([axis.ravel() for axis in grid], axis=1)
    gifts = 2.0 * fixed_rows[:, 5] + fixed_rows[:, 6] + prices[:seeds, :1] * fixed_rows[:, 0]
    values[:seeds] = loadouts.BOUND_ROUNDING + gifts.max(axis=1) + [
        reverse_intercept(*items, points, vertex) for vertex in prices[:seeds]
    ]
    _cell_relief(surfaces.cell_start, surfaces.cells, prices[:seeds], relief[:, :seeds])
    # Tighten the ceiling at its best remaining line, reusing each new vertex in the next round.
    for j in range(seeds, count):
        dual = values[:j], prices[:j], relief[:, :j]
        _, (u, cm, fm, _) = score_ceiling(arrays, (combo, fever), notes, dual, 0.0, np.inf)
        cells = surfaces.cells[surfaces.cell_start[u] : surfaces.cell_start[u + 1]]
        target, initial = peak_target(cm, fm, cells // _AXIS, cells % _AXIS, values[:j], prices[:j])
        prices[j] = initial
        bound = loadouts.lowest_at(items, fixed_rows, points, target, prices[j], _BOUND_STEPS)
        values[j] = bound + float(prices[j, 1:] @ target[1:])
        _cell_relief(surfaces.cell_start, surfaces.cells, prices[j:j + 1], relief[:, j:j + 1])
    top = score_ceiling(arrays, (combo, fever), notes, (values, prices, relief), 0.0, np.inf)[0]
    shapes, chart_fever, chart_head = _chart_timelines(chart, curves)
    return ReverseSong(
        chart, curves, catalog.gears, {mini.name: mini for mini in minis}, catalog.minis,
        space, tuple(fixed), fixed_rows, loadouts.value_tables(space, fixed_rows), partial_space(catalog, space, fixed_rows, chart.name),
        values, prices, top, shapes, chart_fever, chart_head, factors(empty_stats(), curves, chart.primary, chart.secondary),
        SongTables(combo, curves.combo_ramp, fever, points, values, prices[:, 1:3], *notes, chart.primary == chart.secondary),
        {(0, 0): surfaces},
    )


def _chart_timelines(chart: Chart, curves: StatCurves) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per (Fever Time, Fever Fill) cell its chart-time timeline: the bound shape a set plain-scores by, body fever, head mask."""
    durations, thresholds = fever_axes(chart.total_notes, chart.long_notes, chart.last_note_time, curves)
    fever, normal = np.zeros((_AXIS, _AXIS), np.int32), np.zeros((_AXIS, _AXIS), np.int32)
    words = np.zeros((_AXIS, _AXIS, 4), np.uint32)
    extra = np.zeros((_AXIS, _AXIS), np.int32), np.zeros((_AXIS, _AXIS), np.int32)
    calculate_fever_timeline_surface_grid(chart.timestamps, chart.total_notes, durations, np.ceil(thresholds).astype(np.int64), (fever, normal, words, *extra))
    head = min(chart.total_notes, HEAD_NOTES)
    coeffs = surface_head_coeffs(words.reshape(-1, 4), head_len=head)
    body_fever, body_normal = fever.ravel(), normal.ravel()
    ramp_fever, ramp_normal = coeffs[:, 3] * 0.01, coeffs[:, 2] * 0.01
    shapes = np.column_stack((body_fever + ramp_fever, body_normal + ramp_normal, coeffs[:, 1] - ramp_fever, coeffs[:, 0] - ramp_normal))
    return shapes, fever.reshape(-1).astype(np.int64), words.reshape(-1, 4)


# --- the timelines a search walks ----------------------------------------------


@dataclass(frozen=True, slots=True, eq=False)
class Timelines:
    """The surfaces a search walks, likeliest first: by the fewest notes their body fever lies off a cell's chart-time timeline, so
    a search its budget cuts keeps the timelines a play is likeliest to have taken. tables: the GPU's tables of them, each one's
    head mask and body fever among them; bands: per surface the first and last + 1 walked surface in its band, whose cells are
    cells[cell_start[w] : cell_start[w + 1]], sorted by FT + FF."""

    tables: SurfaceTables
    bands: np.ndarray
    cell_start: np.ndarray
    cells: np.ndarray


def _walked(song: ReverseSong, perfect_time: int, greats: int = 0) -> FeverSurfaces:
    """The timelines of a play at this Perfect Time with at most this many Greats: walked the first time a lookup needs them."""
    if (perfect_time, greats) not in song.walks:
        song.walks[perfect_time, greats] = fever_surfaces(song.chart, song.curves, perfect_time, greats)
    return song.walks[perfect_time, greats]
