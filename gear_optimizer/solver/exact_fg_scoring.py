"""Effective identity, bulk FG scoring and primal seeds."""

from __future__ import annotations

from collections.abc import Callable
from heapq import nlargest
from operator import itemgetter

import numpy as np

from gear_optimizer.core.jit_setup import jit

from .base_stats import unpack_totals
from .exact_bnb import ExactFgSolve, FgSearchContext
from .exact_dfs import _sorted_minis
from .loadout_selection import LoadoutSelection, effective_keys
from .search_contracts import SLACK_UNIT


# This candidate set affects observable FG rankings when extraction returns no proof surfaces.
_BASE_SEED_LIMIT = 1024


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


class FgBoard:
    """Claim each effective loadout once and rank only scores that beat its own Base."""

    def __init__(self, selection: LoadoutSelection, context: FgSearchContext, limit: int):
        dual = context.dual
        self.tables = dual.gear_rank, dual.mini_sig
        self.limit = limit
        self.evaluate = context.evaluate_bulk
        self.eligible: dict = {}
        self.cutoff = 0
        keys = effective_keys(selection.genomes, *self.tables)
        self.base = set(keys)
        self.scored = self.base.copy()
        genomes, results, stats = dual.seed_pool
        if len(genomes) > _BASE_SEED_LIMIT:
            top = np.argpartition(-results[:, 0], _BASE_SEED_LIMIT)[:_BASE_SEED_LIMIT]
            genomes, results, stats = genomes[top], results[top], stats[top]
        indices, extras = _fresh_eff_with_keys(genomes, *self.tables, self.scored)
        genomes = np.vstack((selection.genomes, genomes[indices]))
        results = np.vstack((selection.results, results[indices]))
        stats = np.vstack((selection.base_stats, stats[indices]))
        self.winners = context.evaluate_fg(stats, results[:, 0].astype(np.int64) + 1)
        self._record(keys + extras, genomes, results, stats)

    @property
    def floor(self) -> float:
        return self.cutoff - SLACK_UNIT if self.cutoff else 0.0

    def _record(self, keys, genomes, results, stats):
        if not self.winners:
            return
        previous = len(self.eligible)
        scores = results[:, 0].tolist()
        get = self.winners.get
        for i, (key, totals) in enumerate(zip(keys, unpack_totals(stats), strict=True)):
            winner = get(totals)
            if winner is None:
                continue
            score = int(winner.inner_row[0])
            if score > scores[i] and score >= self.cutoff:
                self.eligible[key] = (score, totals, tuple(genomes[i].tolist()), results[i].copy(), stats[i].copy())
        n = len(self.eligible)
        if n > previous and n >= self.limit:
            ranks = np.fromiter(map(itemgetter(0), self.eligible.values()), dtype=np.int64, count=n)
            ranks.partition(-self.limit)
            self.cutoff = int(ranks[-self.limit])

    def score(self, genomes: np.ndarray) -> None:
        indices, keys = _fresh_eff_with_keys(genomes, *self.tables, self.scored)
        if indices:
            fresh = genomes[indices]
            results, stats, winners = self.evaluate(fresh, self.cutoff)
            self.winners.update(winners)
            self._record(keys, fresh, results, stats)

    def expand(self, selection: LoadoutSelection, neighbors: tuple[np.ndarray, np.ndarray]) -> None:
        """Expand the current page until neither its cutoff nor its membership improves."""
        expanded = set()
        while True:
            page = nlargest(self.limit, self.eligible.values(), key=itemgetter(0))
            centers = [v[2] for v in page] if page else list(map(tuple, selection.genomes.tolist()))
            fresh = [row for row in centers if row not in expanded]
            if not fresh:
                return
            expanded.update(fresh)
            before = self.cutoff
            self.score(_one_swap_batch(np.asarray(fresh, dtype=np.int32), *neighbors))
            if before and self.cutoff == before:
                return

    def result(self, proof_floor: int) -> ExactFgSolve:
        return _rank_fg(self.winners, self.eligible, self.base, self.limit, proof_floor)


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
