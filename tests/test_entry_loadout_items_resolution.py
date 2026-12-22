"""Replay native name records through the catalog, including a custom job catalog."""

from dataclasses import replace

import pytest

from gear_optimizer.data.game_export import Catalog, load_catalog
from gear_optimizer.gamedata import ASCENSION_PERFECT_POINTS, Gear, SongMini
from gear_optimizer.pipeline.team_buff_tiers import _entry_loadout_items
from gear_optimizer.settings import paths
from tests.items_support import make_song_mini
from tests.songs_support import make_chart
from tests.store_support import loadout, meta_result

# No mini targets this song, so every mini only gains the flat ascension Perfect Points.
_CHART = make_chart([1.0, 2.0], name="Untargeted Test Song", primary="Rush", secondary="Flow")


def _real_gear_and_mini_names():
    gears = load_catalog(paths().game_export).gears
    minis = load_catalog(paths().game_export).minis
    gear_names = list(gears)[:6]
    return gear_names, list(minis)[:3]


def _assert_resolved(items, gear_names, mini_names):
    minis = load_catalog(paths().game_export).minis
    assert len(items) == 9, "must resolve exactly 6 gear + 3 minis"
    assert all(isinstance(item, Gear) for item in items[:6])
    assert [item.name for item in items[:6]] == list(gear_names), "gear order/identity preserved"
    assert all(isinstance(item, SongMini) for item in items[6:])
    for item, name in zip(items[6:], mini_names, strict=True):
        assert item.name == name
        assert item.stats["Perfect Points"] == minis[name].stats["Perfect Points"] + ASCENSION_PERFECT_POINTS


def _record(gear, minis):
    return replace(loadout("items", score=100, meta=meta_result()), gear=tuple(gear), minis=tuple((m,) for m in minis))


def test_entry_loadout_items_resolves_persisted_name_strings():
    gear, minis = _real_gear_and_mini_names()
    items = _entry_loadout_items(_record(gear, minis), _CHART, load_catalog(paths().game_export))
    _assert_resolved(items, gear, minis)


def test_entry_loadout_items_fails_loud_on_unresolvable_names():
    with pytest.raises(ValueError, match="6 gear"):
        _entry_loadout_items(_record(["missing"] * 6, ["unknown"] * 3), _CHART, load_catalog(paths().game_export))


def test_entry_loadout_items_resolves_the_jobs_own_catalog():
    gear, minis = _real_gear_and_mini_names()
    catalog = load_catalog(paths().game_export)
    item = replace(catalog.gears[gear[0]], name="Custom Hat")
    gear[0] = item.name
    custom = Catalog({**catalog.gears, item.name: item}, catalog.minis)
    items = _entry_loadout_items(_record(gear, minis), _CHART, custom)
    assert items[0] is item
    _assert_resolved(items, gear, minis)
