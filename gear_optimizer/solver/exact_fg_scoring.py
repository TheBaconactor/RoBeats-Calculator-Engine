"""Effective identity, bulk FG scoring and primal seeds."""

from __future__ import annotations

from collections.abc import Callable
from heapq import heappush, heappushpop, nlargest
from operator import itemgetter

import numpy as np

from gear_optimizer.core.jit_setup import jit

from .base_stats import unpack_totals
from .exact_bnb import ExactFgSolve, FgSearchContext
from .exact_dfs import _sorted_minis
from .loadout_selection import LoadoutSelection, claim_fresh, effective_keys
from .search_contracts import SLACK_UNIT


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


class FgBoard:
    """Claim each effective loadout once and rank only scores that beat its own Base."""

    def __init__(self, selection: LoadoutSelection, context: FgSearchContext, limit: int):
        dual = context.dual
        self.tables = dual.gear_rank, dual.mini_sig
        self.limit = limit
        self.evaluate = context.evaluate_bulk
        self.eligible: dict = {}
        self._top: list[int] = []
        self.cutoff = 0
        self.base = set(effective_keys(selection.genomes, *self.tables))
        self.scored = set()
        self.winners = {}
        genomes, results, stats = dual.seed_pool
        n = len(selection.genomes)
        order = np.concatenate((np.arange(n), n + np.argsort(-results[:, 0], kind="stable")))
        genomes = np.vstack((selection.genomes, genomes))
        results = np.vstack((selection.results, results))
        stats = np.vstack((selection.base_stats, stats))
        # Grow the sample until it supplies a score floor. Unvisited seeds
        # remain eligible for the proof, which never prunes by Base rank.
        start, end = 0, n + limit
        while start < len(genomes) and not self.cutoff:
            batch = np.sort(order[start:end])
            keys = effective_keys(genomes[batch], *self.tables)
            fresh = claim_fresh(keys, self.scored)
            take = batch[fresh]
            floors = results[take, 0].astype(np.int64) + 1
            totals = stats[take]
            wins = context.evaluate_fg(totals, floors)
            hits = ((keys[fresh[j]], take[j], k, w) for j, k in enumerate(unpack_totals(totals))
                    if (w := wins.get(k)) is not None and w.inner_row[0] >= floors[j])
            self._record(genomes, results, stats, hits)
            start, end = end, 2 * end

    @property
    def floor(self) -> float:
        return self.cutoff - SLACK_UNIT if self.cutoff else 0.0

    def _record(self, genomes, results, stats, hits):
        # Each key is claimed once. Keep all ties for paging, but only K scores determine the cutoff.
        for key, i, totals, winner in hits:
            self.winners[totals] = winner
            score = int(winner.inner_row[0])
            self.eligible[key] = (score, totals, tuple(genomes[i].tolist()), results[i].copy(), stats[i].copy())
            if len(self._top) < self.limit:
                heappush(self._top, score)
            else:
                heappushpop(self._top, score)
        if len(self._top) == self.limit:
            self.cutoff = self._top[0]

    def score(self, genomes: np.ndarray) -> None:
        keys = effective_keys(genomes, *self.tables)
        indices = claim_fresh(keys, self.scored)
        if indices:
            fresh = genomes[indices]
            results, stats, hits = self.evaluate(fresh, self.cutoff)
            self._record(fresh, results, stats, ((keys[indices[i]], i, k, w) for i, k, w in hits))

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
