"""Effective loadout selection handed from Base search to FG."""

import numpy as np

from gear_optimizer.solver.loadout_selection import effective_tables, select_top_effective
from tests.gpu_support import PRIMARY, SECONDARY, registry


def _pack(*entries: tuple[int, list[int]]):
    genomes = np.asarray([ids for _score, ids in entries], dtype=np.int32)
    results = np.asarray([[score, 1, 2, 3, 4, 5, 6] for score, _ids in entries], dtype=np.int32)
    base_stats = np.tile(np.asarray([10, 11, 12, 13, 14, 15, 16], dtype=np.int32), (len(entries), 1))
    return genomes, results, base_stats


_IDS = list(range(1, 10))
_NO_FOLD = np.arange(200, dtype=np.int32)


def test_the_best_score_comes_first_and_heads_the_selection():
    selection = select_top_effective(*_pack((10, [100 + i for i in range(9)]), (100, [50 + i for i in range(9)])), _NO_FOLD, _NO_FOLD, 256)
    assert selection.best_score == 100
    assert selection.best_genome.tolist() == [50 + i for i in range(9)]
    assert selection.best_results.tolist() == [100, 1, 2, 3, 4, 5, 6]
    assert selection.scores.tolist() == [100, 10]
    assert selection.base_stats[0].tolist() == [10, 11, 12, 13, 14, 15, 16]


def test_rows_without_a_score_are_not_candidates():
    selection = select_top_effective(*_pack((5, _IDS), (0, [9] * 9), (-1, [8] * 9)), _NO_FOLD, _NO_FOLD, 256)
    assert selection.scores.tolist() == [5]


def test_equivalent_loadouts_keep_their_best_row_the_first_on_a_tie():
    gear_rank, mini_sig = _NO_FOLD.copy(), _NO_FOLD.copy()
    gear_rank[[1, 11]] = 500
    other = [11, *_IDS[1:]]
    selection = select_top_effective(*_pack((7, _IDS), (9, other), (9, _IDS)), gear_rank, mini_sig, 256)
    assert selection.scores.tolist() == [9]
    assert selection.genomes[0].tolist() == other


def test_gear_order_does_not_tell_loadouts_apart():
    swapped = [2, 1, *_IDS[2:]]
    selection = select_top_effective(*_pack((7, _IDS), (8, swapped)), _NO_FOLD, _NO_FOLD, 256)
    assert selection.scores.tolist() == [8]


def test_equal_scores_rank_by_ids_descending():
    low, high = [1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 5, 7, 7, 8, 9]
    selection = select_top_effective(*_pack((5, low), (5, high)), _NO_FOLD, _NO_FOLD, 256)
    assert selection.genomes.tolist() == [high, low]


def test_the_limit_cuts_after_the_dedup():
    rows = [(100 - i, [i + 1, *_IDS[1:]]) for i in range(10)]
    assert len(select_top_effective(*_pack(*rows), _NO_FOLD, _NO_FOLD, 4).scores) == 4


def test_duplicate_prefix_expands_through_the_entire_cutoff_tie():
    first = [1, 2, 3, 4, 5, 6, 7, 8, 0]
    same = [2, 1, 3, 4, 5, 6, 8, 0, 7]
    tied = [[i, *first[1:]] for i in range(10, 20)]
    entries = [(99, first), (99, same), *((80, row) for row in tied), (79, [199] * 9)]
    selection = select_top_effective(*_pack(*entries), _NO_FOLD, _NO_FOLD, 2)
    assert selection.genomes.tolist() == [first, tied[-1]]
    assert selection.scores.tolist() == [99, 80]


def test_gear_rank_is_a_name_equivalence_and_mini_sig_a_stat_equivalence():
    items = registry()
    rank, sig = effective_tables(items, PRIMARY, SECONDARY)
    mini_start = int(items.slot_start[6])
    assert rank[0] == 0 and sig[0] == 0
    assert len(set(rank[1:mini_start].tolist())) == len({items.id_to_item[i].name for i in range(1, mini_start)})
    assert rank[mini_start:].max() == 0
    assert sig[1:mini_start].max() == 0
    assert sig[mini_start:].min() >= 1
