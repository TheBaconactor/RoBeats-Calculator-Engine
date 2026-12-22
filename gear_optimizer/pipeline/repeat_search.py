"""Worker-local reuse of exact numerical requests across consecutive repeats of a chart."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import pickle

from gear_optimizer.solver.search_contracts import FgExtractRequest, PincerScanRequest
from gear_optimizer.trace.materialize import FgTraceMaterializationCache


class RepeatSearch:
    """Retain one bounded prefix of GPU calls. The CPU still runs both searches and ranks every board.

    Pincer spans are stateful. Reuse only an identical prefix, never a later matching call after
    a divergence. On a miss a fresh slot receives full host surfaces and rebuilds its spans.
    """

    def __init__(self, song):
        self.chart = song.gpu_inputs.timed_song.chart
        self.curves = song.gpu_inputs.curves
        self.shortlist = song.gpu_inputs.shortlist_token
        self.bundle = song.runtime.fg.fg_bundle_key
        self.traces = FgTraceMaterializationCache()
        self.calls: list[tuple[bytes, bytes]] = []
        self.remaining = 4 << 20

    def matches(self, song):
        return (
            self.chart is song.gpu_inputs.timed_song.chart
            and self.curves is song.gpu_inputs.curves
            and self.shortlist is not None and self.bundle is not None
            and self.shortlist == song.gpu_inputs.shortlist_token
            and self.bundle == song.runtime.fg.fg_bundle_key
        )

    def backend(self, pool, stack: ExitStack, stop):
        return _RepeatBackend(self, pool, stack, stop)


class _RepeatBackend:
    def __init__(self, memo, pool, stack, stop):
        self.memo = memo
        self.pool = pool
        self.stack = stack
        self.stop = stop

    def make_search_backend(self, song, payload):
        backend = None
        cursor = 0
        memo = self.memo

        def invoke(operation, *args, submitted=None):
            nonlocal backend, cursor
            if self.stop.is_set():
                raise RuntimeError("GpuExecutor aborted: stop requested")
            key = None
            if cursor < len(memo.calls) or memo.remaining:
                request = args[0]
                # Static tables are covered by the chart, shortlist and bundle keys.
                # Surface handles are local to a search; compare the actual surface arrays.
                if isinstance(request, FgExtractRequest):
                    inputs = replace(request, payload=None, bundle=None, shortlist=None, surface_id=0)
                elif isinstance(request, PincerScanRequest):
                    if request.surfaces is None or request.row_spans is not None:
                        inputs = None
                    else:
                        inputs = replace(request, payload=None, surface_id=0, next_surface_id=0)
                else:
                    inputs = args
                if inputs is not None:
                    key = pickle.dumps((operation, inputs), protocol=5)
                if cursor < len(memo.calls):
                    old_key, result = memo.calls[cursor]
                    if key == old_key:
                        cursor += 1
                        if submitted is not None:
                            submitted()
                        # The solver remaps witness indices in place. Always give it a private copy.
                        return pickle.loads(result)
                    del memo.calls[cursor:]
                    memo.remaining = 0
            if backend is None:
                proxy = self.stack.enter_context(self.pool.lease_slot())
                backend = proxy.make_search_backend(song, payload)
            fn = backend[operation]
            result = fn(*args, submitted) if operation in (0, 1) else fn(*args)
            if key is not None and len(key) < memo.remaining:
                snapshot = pickle.dumps(result, protocol=5)
                size = len(key) + len(snapshot)
                if size <= memo.remaining:
                    memo.calls.append((key, snapshot))
                    memo.remaining -= size
                    cursor += 1
                    return result
            memo.remaining = 0
            return result

        return (
            lambda centers, cb: invoke(0, centers, submitted=cb),
            lambda genomes, floor, cb: invoke(1, genomes, floor, submitted=cb),
            lambda surfaces, relief, vertices, box, params: invoke(2, surfaces, relief, vertices, box, params),
            lambda request: invoke(3, request),
            lambda request: invoke(4, request),
            lambda stats, floors: invoke(5, stats, floors),
            lambda genomes, floor: invoke(6, genomes, floor),
        )
