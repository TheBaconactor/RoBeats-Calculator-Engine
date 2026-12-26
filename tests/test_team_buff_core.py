from gear_optimizer.core.team_buff import team_buff_effect


def test_team_buff_effect_matches_rank_cutoff_table():
    assert team_buff_effect("NONE", "Rush") == {}
    assert team_buff_effect("T1", "Rush") == {"Perfect Points": 25, "Rush": 35}
    assert team_buff_effect("T5", "Rush") == {"Perfect Points": 25, "Rush": 30}
    assert team_buff_effect("T10", "Rush") == {"Perfect Points": 20, "Rush": 25}
    assert team_buff_effect("T20", "Rush") == {"Perfect Points": 15, "Rush": 20}
    assert team_buff_effect("T50", "Rush") == {"Perfect Points": 10, "Rush": 15}
    assert team_buff_effect("T51", "Rush") == {"Perfect Points": 5, "Rush": 10}


def test_team_buff_uses_chill_for_an_invalid_color():
    # GearStats.playerblob_get_team_buff_statmodifierobj defaults to ElementalColor.Blue.
    for color in ("NotARealColor", "Perfect Points", "", None):
        assert team_buff_effect("T5", color) == {"Perfect Points": 25, "Chill": 30}
        assert team_buff_effect("T51", color) == {"Perfect Points": 5, "Chill": 10}
        assert team_buff_effect("NONE", color) == {}


def test_valid_team_colors_keep_their_element():
    for color in ("Chill", "Rush", "Flow", "Vibe", "Beat"):
        assert team_buff_effect("T5", color.lower()) == {"Perfect Points": 25, color: 30}
