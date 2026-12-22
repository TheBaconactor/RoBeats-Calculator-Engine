"""Effective identity, bulk FG scoring and primal seeds."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from heapq import nlargest
from operator import itemgetter
from typing import Any

import numpy as np

from gear_optimizer.core.jit_setup import jit

from .base_stats import color_weights, unpack_totals
from .exact_bnb import _FG_SEED_CHUNK, DualState, ExactFgSolve, FgBatchEvaluator, FgSearchContext
from .exact_dfs import _sorted_minis
from .loadout_selection import LoadoutSelection, effective_keys
from .search_inputs import SearchInputs


@jit(nopython=True, cache=True)
def _one_swap_batch(centers, starts, item_ids):
    """Generate all valid 1-swap neighbors of `centers` with sorted mini triples."""
    n_c = centers.shape[0]
    m0_start, m_end = starts[6], starts[7]
    per = m0_start + 3 * (m_end - m0_start)
    out = np.empty((n_c * per, 9), dtype=np.int32)
    w = 0
    for ci in range(n_c):
        c0, c1, c2, c3, c4, c5 = centers[ci, 0], centers[ci, 1], centers[ci, 2], centers[ci, 3], centers[ci, 4], centers[ci, 5]
        m0, m1, m2 = _sorted_minis(centers[ci, 6], centers[ci, 7], centers[ci, 8])
        for s in range(6):
            cur = centers[ci, s]
            for k in range(starts[s], starts[s + 1]):
                item_id = item_ids[k]
                if item_id != cur:
                    out[w, 0], out[w, 1], out[w, 2] = c0, c1, c2
                    out[w, 3], out[w, 4], out[w, 5] = c3, c4, c5
                    out[w, s] = item_id
                    out[w, 6], out[w, 7], out[w, 8] = m0, m1, m2
                    w += 1
        for k in range(m0_start, m_end):
            item_id = item_ids[k]
            if item_id != m0 and item_id != m1 and item_id != m2:
                for rep in range(3):
                    a = item_id if rep == 0 else m0
                    b = item_id if rep == 1 else m1
                    d = item_id if rep == 2 else m2
                    out[w, 0], out[w, 1], out[w, 2] = c0, c1, c2
                    out[w, 3], out[w, 4], out[w, 5] = c3, c4, c5
                    out[w, 6], out[w, 7], out[w, 8] = _sorted_minis(a, b, d)
                    w += 1
    return out[:w]


def _fresh_eff_with_keys(
    genomes: np.ndarray, gear_rank: np.ndarray, mini_sig: np.ndarray, scored_eff: set[bytes]
) -> tuple[list[int], list[bytes]]:
    """Claim each new key once, preserving first occurrence across batches."""
    keep_idx, keep_ek = [], []
    for idx, key in enumerate(effective_keys(genomes, gear_rank, mini_sig)):
        if key not in scored_eff:
            scored_eff.add(key)
            keep_idx.append(idx)
            keep_ek.append(key)
    return keep_idx, keep_ek


def _refresh_tk(elig: dict, tk_box: list[float], limit: int) -> None:
    if len(elig) >= limit:
        scores = np.fromiter(map(itemgetter(0), elig.values()), dtype=np.int64, count=len(elig))
        scores.partition(-limit)
        tk_box[0] = float(scores[-limit]) - 1.0e-3


def _record_fg_winners(
    batch: tuple[np.ndarray, np.ndarray, np.ndarray],
    keys: Iterable[tuple[bytes, tuple[int, ...]]],
    state: tuple[dict, dict, set, dict, list[float]],
    cutoff: int,
    limit: int,
) -> None:
    genomes, base_res, base_stats = batch
    elig, all_fg, _, _, tk_box = state
    if not all_fg:
        return
    base_scores = base_res[:, 0].tolist()
    get_fg = all_fg.get
    changed = False
    for idx, (eff_key, stat_key) in enumerate(keys):
        winner = get_fg(stat_key)
        if winner is None:
            continue
        score = int(winner.inner_row[0])
        if score > base_scores[idx] and score >= cutoff:
            prev = elig.get(eff_key)
            if prev is None or score > prev[0]:
                elig[eff_key] = (score, stat_key, tuple(genomes[idx].tolist()), base_res[idx].copy(), base_stats[idx].copy())
                changed = True
    if changed:
        _refresh_tk(elig, tk_box, limit)


def _genomes_base_stats7(genomes: np.ndarray, inputs: SearchInputs) -> np.ndarray:
    """Compute exact pre-gem `[PP, CM, FM, primary, secondary, FT, FF]` for `(N, 9)` genomes on CPU."""
    st = inputs.base_fixed_stats_arr[None, :] + inputs.item_stats[genomes].sum(axis=1)
    out = np.empty((genomes.shape[0], 7), dtype=np.int32)
    out[:, :3] = st[:, :3]
    out[:, 3:5] = st[:, 5:10] @ color_weights(inputs.color_flags)
    out[:, 5:7] = st[:, 3:5]
    return out


def _score_and_record_fg(
    genomes: np.ndarray,
    evaluators: FgSearchContext,
    eff_tables: tuple[np.ndarray, np.ndarray],
    state: tuple[dict, dict, set, dict, list[float]],
    min_fg_floor: int,
    limit: int,
    inputs: SearchInputs,
    pre_eks: list[bytes] | None = None,
) -> None:
    """Use Base floors for bulk scoring. Once the board is full, small batches can screen FG first."""
    if genomes.shape[0] == 0:
        return
    evaluate_batch, evaluate_fg = evaluators.evaluate_batch, evaluators.evaluate_fg
    elig, all_fg, scored_eff, checked_floor, tk_box = state
    eks = pre_eks
    if eks is None:
        eks = effective_keys(genomes, *eff_tables)
        scored_eff.update(eks)
    bulk = min_fg_floor <= 0 or len(genomes) >= _FG_SEED_CHUNK
    if bulk:
        base_res, base_stats, winners = evaluators.evaluate_bulk(genomes, min_fg_floor)
        all_fg.update(winners)
        # Only small batches consult the miss cache. Retaining every streamed
        # miss would make memory grow with the exhaustive search.
        stat_keys = unpack_totals(base_stats)
        if len(genomes) < _FG_SEED_CHUNK:
            stat_keys = list(stat_keys)
            req_scores = np.maximum(min_fg_floor, base_res[:, 0].astype(np.int64) + 1).tolist()
            for key, req in zip(stat_keys, req_scores, strict=True):
                if key not in all_fg and req < checked_floor.get(key, 1 << 60):
                    checked_floor[key] = req
        cutoff = max(min_fg_floor, int(tk_box[0] + 0.5))
        _record_fg_winners((genomes, base_res, base_stats), zip(eks, stat_keys, strict=True), state, cutoff, limit)
        return

    base_stats = _genomes_base_stats7(genomes, inputs)
    stat_keys = list(unpack_totals(base_stats))
    cf_get = checked_floor.get
    pending: dict[tuple[int, ...], int] = {}
    for i, key in enumerate(stat_keys):
        if key not in all_fg and key not in pending and cf_get(key, 1 << 60) > min_fg_floor:
            pending[key] = i
    if pending:
        idx = list(pending.values())
        floors = np.full(len(idx), min_fg_floor, dtype=np.int64)
        all_fg.update(evaluate_fg(base_stats[idx], floors))
        for key in pending:
            if key not in all_fg:
                checked_floor[key] = min_fg_floor

    cutoff = max(min_fg_floor, int(tk_box[0] + 0.5))
    get_fg = all_fg.get
    survivors = [i for i, key in enumerate(stat_keys) if (w := get_fg(key)) is not None and w.inner_row[0] >= cutoff]
    if survivors:
        cand_genomes = genomes[survivors]
        cand_base_res, cand_base_stats = evaluate_batch(cand_genomes, 0, None)
        cand_keys = ((eks[i], stat_keys[i]) for i in survivors)
        _record_fg_winners((cand_genomes, cand_base_res, cand_base_stats), cand_keys, state, cutoff, limit)


def _seed_fg_eligible(
    inputs: SearchInputs,
    selection: LoadoutSelection,
    evaluators: FgSearchContext,
    eff_tables: tuple[np.ndarray, np.ndarray],
    state: tuple[dict, dict, set, dict, list[float]],
    limit: int,
    *,
    neighbors: tuple[np.ndarray, np.ndarray],
) -> None:
    """Fast 1-swap FG-guided seeding to establish initial `FG > Base` incumbents."""
    elig, _all_fg, scored_eff, _checked, tk_box = state
    gear_rank, mini_sig = eff_tables
    n_centers = 10
    centers = [v[2] for v in nlargest(n_centers, elig.values(), key=itemgetter(0))]
    if len(centers) < n_centers:
        for row in selection.genomes[:n_centers].tolist():
            key = (*row[:6], *sorted(row[6:9]))
            if key not in centers:
                centers.append(key)
                if len(centers) >= n_centers:
                    break
    for _ in range(3):
        nb = _one_swap_batch(np.asarray(centers, dtype=np.int32), *neighbors)
        keep_idx, keep_ek = _fresh_eff_with_keys(nb, gear_rank, mini_sig, scored_eff)
        if not keep_idx:
            break
        old_tk = tk_box[0]
        floor_i = int(old_tk + 0.5) if len(elig) >= limit else 0
        _score_and_record_fg(nb[keep_idx], evaluators, eff_tables, state, floor_i, limit, inputs, keep_ek)
        if len(elig) >= limit and tk_box[0] <= old_tk + 0.5:
            break
        centers = [v[2] for v in nlargest(n_centers, elig.values(), key=itemgetter(0))]
        if not centers:
            break


def _seed_elig_from_base(
    selection: LoadoutSelection, all_fg: dict[tuple[int, ...], Any], gear_rank: np.ndarray, mini_sig: np.ndarray
) -> tuple[set[bytes], set[bytes], dict, dict[tuple[int, ...], int]]:
    """Seed eligible FG incumbents and checked-floor memo from Base's already-scored selection."""
    base_eff: set[bytes] = set()
    elig: dict[bytes, tuple[int, tuple[int, ...], tuple[int, ...], np.ndarray | None, np.ndarray | None]] = {}
    checked_floor: dict[tuple[int, ...], int] = {}
    keys = effective_keys(selection.genomes, gear_rank, mini_sig)
    for ek, g_row, b_sc, key in zip(
        keys, selection.genomes.tolist(), selection.scores.tolist(), unpack_totals(selection.base_stats), strict=True
    ):
        base_eff.add(ek)
        w = all_fg.get(key)
        if w is None:
            checked_floor[key] = min(checked_floor.get(key, 1 << 60), int(b_sc) + 1)
        else:
            fsc = int(w.inner_row[0])
            if fsc > int(b_sc) and (ek not in elig or fsc > elig[ek][0]):
                elig[ek] = (fsc, key, tuple(g_row), None, None)
    return base_eff, base_eff.copy(), elig, checked_floor


def _rank_fg(all_fg: dict, elig: dict, base_eff: set[bytes], limit: int, proof_floor: int) -> ExactFgSolve:
    """A page includes ties. A second page is reusable only if the proof covers its entire cutoff."""
    outside = [v for ek, v in elig.items() if ek not in base_eff]
    ranks = np.fromiter(map(itemgetter(0), outside), dtype=np.int64, count=len(outside))
    if len(ranks) >= limit:
        ranks.partition((-limit, -2 * limit) if len(ranks) >= 2 * limit else -limit)
    cutoff = int(ranks[-limit]) if len(ranks) >= limit else 0
    lower = int(ranks[-2 * limit]) if len(ranks) >= 2 * limit else -1

    def page(score: int, refill: Callable[[], ExactFgSolve] | None = None) -> ExactFgSolve:
        kept = sorted((v for v in outside if v[0] >= score), key=itemgetter(0), reverse=True)

        def column(index: int, width: int) -> np.ndarray:
            return np.asarray([row[index] for row in kept], dtype=np.int32).reshape(-1, width)

        packed = column(2, 9), column(3, 7), column(4, 7)
        bound = max(proof_floor, score if len(kept) < len(outside) else 0)
        return ExactFgSolve(all_fg, packed, bound, refill)

    return page(cutoff, (lambda: page(lower)) if proof_floor <= lower < cutoff else None)


def _prepare_fg_seed_state(
    selection: LoadoutSelection,
    dual: DualState,
    evaluate_fg: FgBatchEvaluator,
    limit: int,
) -> tuple[set[bytes], tuple[dict, dict, set, dict, list[float]]]:
    """Score the selection and Base seeds once. Their floors already cover every retained seed."""
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    stats, scores = selection.base_stats, selection.scores
    pool = dual.seed_pool
    if pool is not None:
        sp_g, sp_r, sp_s = pool
        if len(sp_g) > 1024:
            pick = np.argpartition(-sp_r[:, 0], 1024)[:1024]
            sp_g, sp_r, sp_s = sp_g[pick], sp_r[pick], sp_s[pick]
        stats = np.vstack((stats, sp_s))
        scores = np.concatenate((scores, sp_r[:, 0]))
    all_fg = evaluate_fg(stats, scores.astype(np.int64) + 1)
    base_eff, scored_eff, elig, checked_floor = _seed_elig_from_base(selection, all_fg, gear_rank, mini_sig)
    tk_box = [0.0]
    _refresh_tk(elig, tk_box, limit)
    fg_state = (elig, all_fg, scored_eff, checked_floor, tk_box)
    if pool is not None:
        idx, keys = _fresh_eff_with_keys(sp_g, gear_rank, mini_sig, scored_eff)
        if idx:
            batch = sp_g[idx], sp_r[idx], sp_s[idx]
            stat_keys = list(unpack_totals(batch[2]))
            for score, key in zip(batch[1][:, 0].tolist(), stat_keys, strict=True):
                if key not in all_fg and score + 1 < checked_floor.get(key, 1 << 60):
                    checked_floor[key] = score + 1
            _record_fg_winners(batch, zip(keys, stat_keys, strict=True), fg_state, int(tk_box[0] + 0.5), limit)
    return base_eff, fg_state
