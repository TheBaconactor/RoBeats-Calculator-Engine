import pytest

from gear_optimizer.solver.song_config import baseline_fixed_stats
from tests.songs_support import make_chart

_ELEMENTS = ("Chill", "Flow", "Rush", "Beat", "Vibe")


def _song(primary: str):
    return make_chart([0.0], primary=primary)


def test_baseline_fixed_stats_are_the_t5_team_buff_on_the_song_primary():
    assert baseline_fixed_stats(_song("Rush")) == {
        "Perfect Points": 25,
        "Combo Multiplier": 0,
        "Fever Multiplier": 0,
        "Fever Fill Rate": 0,
        "Fever Time": 0,
        "Chill": 0,
        "Flow": 0,
        "Rush": 30,
        "Beat": 0,
        "Vibe": 0,
    }


@pytest.mark.parametrize("primary", ["", "NotARealColor"])
def test_baseline_fixed_stats_use_blue_when_the_primary_is_unknown(primary):
    stats = baseline_fixed_stats(_song(primary))
    assert stats["Perfect Points"] == 25
    # GearStats.playerblob_get_team_buff_statmodifierobj starts with ElementalColor.Blue.
    assert stats["Chill"] == 30
    assert all(stats[element] == 0 for element in _ELEMENTS if element != "Chill")
