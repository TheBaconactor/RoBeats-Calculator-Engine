"""Effective identity, bulk FG scoring and primal seeds."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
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
    n = starts[6]
    out = np.empty((len(centers) * (n + 3 * (starts[7] - n)), 9), np.int32)
    w = 0
    for center in centers:
        a, b, c = _sorted_minis(center[6], center[7], center[8])
        for slot in range(6):
            for item in item_ids[starts[slot] : starts[slot + 1]]:
                if item != center[slot]:
                    out[w, :6] = center[:6]
                    out[w, slot] = item
                    out[w, 6], out[w, 7], out[w, 8] = a, b, c
                    w += 1
        for item in item_ids[n:starts[7]]:
            if item != a and item != b and item != c:
                for x, y, z in ((item, b, c), (a, item, c), (a, b, item)):
                    out[w, :6] = center[:6]
                    out[w, 6], out[w, 7], out[w, 8] = _sorted_minis(x, y, z)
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


_MAX_INELIGIBLE_EFF = 500_000


@dataclass(slots=True)
class FgSearchState:
    """Mutable incumbent state tracked across Force Greats seeding and exact search."""

    elig: dict[bytes, tuple[int, tuple[int, ...], tuple[int, ...], np.ndarray, np.ndarray]] = field(default_factory=dict)
    all_fg: dict[tuple[int, ...], Any] = field(default_factory=dict)
    scored_eff: set[bytes] = field(default_factory=set)
    ineligible_eff: set[bytes] = field(default_factory=set)
    ineligible_chunks: list[tuple[list[bytes], np.ndarray | None, np.ndarray | None]] = field(default_factory=list)
    ineligible_count: int = 0
    checked_floor: dict[tuple[int, ...], int] = field(default_factory=dict)
    tk: float = 0.0

    def materialize_ineligible(self) -> set[bytes]:
        """Materialize deferred `FG <= Base` chunks only when a refill pass actually runs."""
        if self.ineligible_chunks:
            inelig = self.ineligible_eff
            all_fg = self.all_fg
            for eks, perm, chunk_stats in self.ineligible_chunks:
                if len(inelig) >= _MAX_INELIGIBLE_EFF:
                    break
                if chunk_stats is None:
                    if perm is None:
                        inelig.update(eks)
                    else:
                        inelig.update(eks[i] for i in perm.tolist())
                elif perm is None:
                    inelig.update(
                        ek for ek, key in zip(eks, unpack_totals(chunk_stats), strict=True) if key not in all_fg
                    )
                else:
                    inelig.update(
                        eks[i]
                        for i, key in zip(perm.tolist(), unpack_totals(chunk_stats[perm]), strict=True)
                        if key not in all_fg
                    )
            self.ineligible_chunks.clear()
        return self.ineligible_eff


def _refresh_tk(state: FgSearchState, limit: int) -> None:
    if len(state.elig) >= limit:
        scores = np.fromiter(map(itemgetter(0), state.elig.values()), dtype=np.int64, count=len(state.elig))
        scores.partition(-limit)
        state.tk = float(scores[-limit]) - 1.0e-3


def _record_fg_winners(
    batch: tuple[np.ndarray, np.ndarray, np.ndarray],
    keys: Iterable[tuple[bytes, tuple[int, ...]]],
    state: FgSearchState,
    cutoff: int,
    limit: int,
) -> None:
    genomes, base_res, base_stats = batch
    if not state.all_fg:
        return
    base_scores = base_res[:, 0].tolist()
    get_fg = state.all_fg.get
    elig = state.elig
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
        _refresh_tk(state, limit)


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
    state: FgSearchState,
    min_fg_floor: int,
    limit: int,
    inputs: SearchInputs,
    pre_eks: list[bytes] | None = None,
) -> None:
    """Evaluate Base and FG in one fused pass so FG always uses the tight `max(min_fg_floor, Base + 1)` floor."""
    if genomes.shape[0] == 0:
        return
    all_fg, scored_eff, checked_floor = state.all_fg, state.scored_eff, state.checked_floor
    eks = pre_eks
    if eks is None:
        eks = effective_keys(genomes, *eff_tables)
        scored_eff.update(eks)

    small = len(genomes) < _FG_SEED_CHUNK
    if small and min_fg_floor > 0 and (checked_floor or all_fg):
        # Skip small-batch rows already proved below `min_fg_floor` (either in `checked_floor` or cached `all_fg`).
        base_stats_pre = _genomes_base_stats7(genomes, inputs)
        pre_keys = list(unpack_totals(base_stats_pre))
        cf_get = checked_floor.get
        fg_get = all_fg.get
        keep = [
            i for i, key in enumerate(pre_keys)
            if ((w := fg_get(key)) is not None and int(w.inner_row[0]) >= min_fg_floor)
            or (w is None and cf_get(key, 1 << 60) > min_fg_floor)
        ]
        if not keep:
            return
        if len(keep) < len(genomes):
            genomes = genomes[keep]
            eks = [eks[i] for i in keep]

    base_res, base_stats, winners = evaluators.evaluate_bulk(genomes, min_fg_floor)
    all_fg.update(winners)
    # Defer `FG <= Base` set hashing unless a refill pass actually runs (zero cost on single-pass songs).
    # Even chunks with a few FG winners prove `FG <= Base` for every non-winner with `Base + 1 >= min_fg_floor`.
    if min_fg_floor > 0 and state.ineligible_count < _MAX_INELIGIBLE_EFF:
        bscores = base_res[:, 0]
        chunk_stats = base_stats if winners else None
        if int(bscores.min()) >= min_fg_floor - 1:
            state.ineligible_chunks.append((eks, None, chunk_stats))
            state.ineligible_count += len(eks)
        else:
            perm = np.flatnonzero(bscores >= min_fg_floor - 1)
            if perm.size:
                state.ineligible_chunks.append((eks, perm, chunk_stats))
                state.ineligible_count += int(perm.size)
    # Only small batches consult the miss cache. Retaining every streamed
    # miss would make memory grow with the exhaustive search.
    stat_keys = unpack_totals(base_stats)
    if small:
        stat_keys = list(stat_keys)
        req_scores = np.maximum(min_fg_floor, base_res[:, 0].astype(np.int64) + 1).tolist()
        for key, req in zip(stat_keys, req_scores, strict=True):
            if key not in all_fg and req < checked_floor.get(key, 1 << 60):
                checked_floor[key] = req
    cutoff = max(min_fg_floor, int(state.tk + 0.5))
    _record_fg_winners((genomes, base_res, base_stats), zip(eks, stat_keys, strict=True), state, cutoff, limit)


def _seed_fg_eligible(
    inputs: SearchInputs,
    selection: LoadoutSelection,
    evaluators: FgSearchContext,
    eff_tables: tuple[np.ndarray, np.ndarray],
    state: FgSearchState,
    limit: int,
    *,
    neighbors: tuple[np.ndarray, np.ndarray],
) -> None:
    """Fast 1-swap FG-guided seeding to establish initial `FG > Base` incumbents."""
    elig, scored_eff = state.elig, state.scored_eff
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
        old_tk = state.tk
        floor_i = int(old_tk + 0.5) if len(elig) >= limit else 0
        _score_and_record_fg(nb[keep_idx], evaluators, eff_tables, state, floor_i, limit, inputs, keep_ek)
        if len(elig) >= limit and state.tk <= old_tk + 0.5:
            break
        centers = [v[2] for v in nlargest(n_centers, elig.values(), key=itemgetter(0))]
        if not centers:
            break


def _rank_fg(
    all_fg: dict,
    elig: dict,
    base_eff: set[bytes],
    limit: int,
    proof_floor: int,
    search_state: FgSearchState | None = None,
) -> ExactFgSolve:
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
        return ExactFgSolve(all_fg, packed, bound, refill, search_state)

    return page(cutoff, (lambda: page(lower)) if proof_floor <= lower < cutoff else None)


def _prepare_fg_seed_state(
    selection: LoadoutSelection,
    dual: DualState,
    evaluate_fg: FgBatchEvaluator,
    limit: int,
) -> tuple[set[bytes], FgSearchState]:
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
    base_keys = effective_keys(selection.genomes, gear_rank, mini_sig)
    base_eff = set(base_keys)
    fg_state = FgSearchState(all_fg=all_fg, scored_eff=base_eff.copy())

    def record(batch, keys):
        stat_keys = list(unpack_totals(batch[2]))
        for score, key in zip(batch[1][:, 0].tolist(), stat_keys, strict=True):
            if key not in all_fg and score + 1 < fg_state.checked_floor.get(key, 1 << 60):
                fg_state.checked_floor[key] = score + 1
        _record_fg_winners(batch, zip(keys, stat_keys, strict=True), fg_state, int(fg_state.tk + 0.5), limit)

    record((selection.genomes, selection.results, selection.base_stats), base_keys)
    if pool is not None:
        idx, keys = _fresh_eff_with_keys(sp_g, gear_rank, mini_sig, fg_state.scored_eff)
        if idx:
            record((sp_g[idx], sp_r[idx], sp_s[idx]), keys)
    return base_eff, fg_state
