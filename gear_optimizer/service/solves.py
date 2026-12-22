"""Join identical in-flight requests and wait for catalog commits outside admission."""

from __future__ import annotations

import logging
from concurrent.futures import Future
from dataclasses import replace
from typing import Any

import msgspec

from .catalog import _official_charts
from .runtime import runtime
from .validation import SolveRequest, parse_prepare, parse_request
from .workers import _SOLVE_TIMEOUT_S

logger = logging.getLogger(__name__)


def _run_solve(request: SolveRequest) -> bytes:
    """Run any solve (official, custom pool, or uploaded with ephemeral in-memory frontiers) on the warm worker."""
    payload = request.worker_payload()
    with runtime().solve_slot(request.uploaded):
        if not request.wait_for_promotion:
            return runtime().worker.request(payload)
        promotion: Future = Future()
        result = runtime().worker.request(payload, promotion=promotion)
    promotion.result(timeout=_SOLVE_TIMEOUT_S)
    return result


def solve_bytes(raw_request: dict[str, Any], *, wait_for_promotion: bool = False) -> bytes:
    """Identical retries share one immutable reply, including the original job ID."""
    request = parse_request(raw_request)
    if wait_for_promotion and request.promotes:
        request = replace(request, wait_for_promotion=True)
    key = request.key()
    state = runtime()
    with state.in_flight_lock:
        future = state.in_flight.get(key)
        if future is None:
            future = state.in_flight[key] = Future()
            owner = True
        else:
            owner = False
    if not owner:
        return future.result()
    try:
        data = _run_solve(request)
        future.set_result(data)
        return data
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with state.in_flight_lock:
            del state.in_flight[key]


def solve(raw_request: dict[str, Any], *, wait_for_promotion: bool = False) -> dict[str, Any]:
    """Decoded result for Python callers. HTTP and catalog builds consume the bytes directly."""
    return msgspec.json.decode(solve_bytes(raw_request, wait_for_promotion=wait_for_promotion))


def warm_lookups() -> None:
    """Start the lookup worker, on one official chart, so no player's lookup waits for its start: a second or two, and after
    a deploy the half minute its changed kernels take to compile. A worker that does not start costs the first lookup that."""
    try:
        song = min(_official_charts().paths_by_song_id)
        runtime().lookups.lookup(parse_prepare({"targetSongId": song}))
    except Exception:  # noqa: BLE001 - the service runs without it
        logger.exception("the lookup worker did not warm up; the first score lookup starts it")
        return
    print(f"[robeatsmeta-service] lookup worker warm ({song})", flush=True)
