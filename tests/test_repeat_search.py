"""Exact reuse is scoped to one input and stops at the first changed request."""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from gear_optimizer.pipeline.repeat_search import RepeatSearch
from gear_optimizer.solver.search_contracts import PincerDual, PincerScanRequest


def _song():
    inputs = SimpleNamespace(timed_song=SimpleNamespace(chart=object()), curves={}, shortlist_token=("pool",))
    return SimpleNamespace(gpu_inputs=inputs, runtime=SimpleNamespace(fg=SimpleNamespace(fg_bundle_key="precise")))


class _Pool:
    def __init__(self):
        self.leases = self.calls = 0

    @contextmanager
    def lease_slot(self):
        self.leases += 1
        yield self

    def make_search_backend(self, song, payload):
        def seed(centers, submitted):
            self.calls += 1
            submitted()
            return centers.copy()

        def scan(request):
            self.calls += 1
            return request.surfaces[0].copy()

        return (seed, None, None, scan)


def test_only_identical_prefix_reuses_gpu_results():
    song, pool, stop = _song(), _Pool(), Event()
    memo = RepeatSearch(song)
    submitted = []

    def run(*values):
        with ExitStack() as stack:
            seed = memo.backend(pool, stack, stop).make_search_backend(song, None)[0]
            for value in values:
                result = seed(np.array([value]), lambda: submitted.append(value))
                assert result[0] == value
                result[0] = -1

    run(1, 2, 3)
    run(1, 2, 3)
    assert (pool.leases, pool.calls) == (1, 3)
    run(1, 4, 3)
    assert (pool.leases, pool.calls) == (2, 5)
    assert submitted == [1, 2, 3] * 2 + [1, 4, 3]
    stop.set()
    with pytest.raises(RuntimeError, match="stop requested"):
        run(1)


def test_repeat_identity_and_budget():
    song, pool = _song(), _Pool()
    memo = RepeatSearch(song)
    assert memo.matches(song)
    song.runtime.fg.fg_bundle_key = "other"
    assert not memo.matches(song)
    song.runtime.fg.fg_bundle_key = "precise"
    song.gpu_inputs.shortlist_token = ("different",)
    assert not memo.matches(song)
    song.gpu_inputs.shortlist_token = ("pool",)
    memo.remaining = 1
    with ExitStack() as stack:
        seed = memo.backend(pool, stack, Event()).make_search_backend(song, None)[0]
        seed(np.array([1]), lambda: None)
    assert not memo.calls and memo.remaining == 0
    song.gpu_inputs.timed_song.chart = object()
    assert not memo.matches(song)


def test_pincer_reuse_checks_surface_contents_and_excludes_mutable_spans():
    song, pool = _song(), _Pool()
    memo = RepeatSearch(song)
    data = np.array([1], dtype=np.int32)
    request = PincerScanRequest(
        key=(), payload=None, surfaces=(data, data, data), dual=PincerDual(*(data.copy() for _ in range(6))),
        box=(0, 1, 0, 1), threshold=1, c_pp=1, margin=0, min_ft=0, min_ff=0, w_ov_m_ff=1,
        w_ov_m_ft=1, do_sub=False, want_alive=True, stride=1, do_timing=False, surface_id=1,
    )

    def run(req):
        with ExitStack() as stack:
            scan = memo.backend(pool, stack, Event()).make_search_backend(song, None)[3]
            return scan(req)[0]

    assert run(request) == run(replace(request, surface_id=2)) == 1
    assert pool.calls == 1
    data[0] = 2
    assert run(request) == 2
    assert pool.calls == 2
    memo = RepeatSearch(song)
    assert run(replace(request, row_spans=data)) == 2
    assert not memo.calls
