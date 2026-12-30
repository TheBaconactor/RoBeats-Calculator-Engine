"""Automatic and administrative catalog builds."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import multiprocessing
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from typing import Any

from gear_optimizer.core.macos_background import make_process_background_only
from gear_optimizer.core.timing_modes import DEFAULT_PRECISE, CATALOG_MODES
from gear_optimizer.data.game_export import game_song_names
from gear_optimizer.settings import paths
from gear_optimizer.store import schema
from gear_optimizer.store.db import present_songs

from .catalog import _official_charts, _official_song_directories, clear_official_charts
from .errors import ServiceNotReady
from .runtime import runtime
from .solves import _run_solve, solve_bytes
from .validation import parse_request

logger = logging.getLogger(__name__)


# --- catalog builds ----------------------------------------------------------
#
# evolution.db is the website's song catalog, a chart only enters it through a promoted official solve, and the website
# refuses to publish while a published chart is unbuilt. So each Data revision solves every official chart the game data
# describes and the database lacks, one at a time. Waiting for the game data is deliberate: its Mini Ascension targets
# change a new song's scores.

def _described_charts() -> set[str]:
    """Each official chart the game export describes."""
    return game_song_names(paths().game_export).intersection(_official_charts().paths_by_song_id)


def unbuilt_catalog_songs() -> list[tuple[str, str]]:
    """(song, timing mode) of each official chart the game export describes that evolution.db has no build for."""
    candidates = _described_charts()
    if not paths().database.exists():
        return sorted((song, mode) for song in candidates for mode in CATALOG_MODES)
    conn = schema.connect(paths().database)
    try:
        return sorted((song, mode) for mode in CATALOG_MODES for song in candidates - present_songs(conn, mode, candidates))
    finally:
        conn.close()


def _build_catalog_entry(song_id: str, mode: str) -> bool:
    """Solve one chart as a clean official request, so it promotes into evolution.db. False when it failed; a drain
    raises ServiceNotReady. Every pass names a chart's job alike, so two passes over one chart join one solve."""
    digest = hashlib.sha256(f"{song_id}|{mode}".encode()).hexdigest()[:16]
    try:
        solve_bytes({"jobId": f"catalog-{digest}", "targetSongId": song_id, "timingMode": mode}, wait_for_promotion=True)
    except ServiceNotReady:
        raise
    except Exception:  # noqa: BLE001 - one bad chart must not stop the rest of the catalog
        logger.exception("catalog build failed for %s (%s); the next Data revision retries it", song_id, mode)
        return False
    print(f"[robeatsmeta-service] built catalog entry for {song_id} ({mode})", flush=True)
    return True


def build_missing_catalog_songs() -> None:
    missing = unbuilt_catalog_songs()
    if missing:
        print(f"[robeatsmeta-service] building {len(missing)} official chart(s) missing from the catalog", flush=True)
    for song_id, mode in missing:
        try:
            _build_catalog_entry(song_id, mode)
        except ServiceNotReady:
            return
    if not missing:
        # One official chart solved for nothing: no job waits for a cold worker (12 s, a minute under load).
        song = min(_official_charts().paths_by_song_id)
        warmup = parse_request({"jobId": "warmup", "targetSongId": song, "timingMode": DEFAULT_PRECISE})
        with contextlib.suppress(ServiceNotReady):
            _run_solve(replace(warmup, promotes=False))
            print(f"[robeatsmeta-service] solver warm ({song})", flush=True)


# An admin rebuild re-solves every described chart in both modes, built or not, so evolution.db takes what the current
# engine finds. One runs at a time, in its own thread; a code update's drain ends it (the new image starts none).


def catalog_rebuild_status() -> dict[str, Any]:
    with runtime().rebuild_lock:
        return dict(runtime().rebuild)


def _rebuild_catalog(entries: list[tuple[str, str]]) -> None:
    stopped = False
    for song_id, mode in entries:
        try:
            built = _build_catalog_entry(song_id, mode)
        except ServiceNotReady:
            stopped = True
            break
        with runtime().rebuild_lock:
            runtime().rebuild["built" if built else "failed"] += 1
    with runtime().rebuild_lock:
        runtime().rebuild.update(running=False, finishedAt=time.time(), stopped=stopped)


def start_catalog_rebuild() -> dict[str, Any]:
    """Start a rebuild unless one runs; either way, the rebuild's status."""
    with runtime().rebuild_lock:
        if not runtime().rebuild["running"]:
            entries = sorted((song, mode) for song in _described_charts() for mode in CATALOG_MODES)
            runtime().rebuild.update(running=True, total=len(entries), built=0, failed=0, startedAt=time.time(),
                            finishedAt=None, stopped=False)
            threading.Thread(target=_rebuild_catalog, args=(entries,), name="catalog-rebuild", daemon=True).start()
        return dict(runtime().rebuild)


def _build_frontier_caches() -> None:
    """Verify every chart's frontier caches, building what a revision lacks."""
    from gear_optimizer.frontier.startup_prebuild import run_startup_cpu_work
    from gear_optimizer.gamedata import stat_curves

    charts = tuple(
        str(chart) for _difficulty, folder in _official_song_directories() for chart in sorted(folder.glob("*.txt"))
    )
    run_startup_cpu_work(charts_by_mode={mode: charts for mode in CATALOG_MODES}, curves=stat_curves(),
                         authorize_destructive_rotation=True)


def refresh_data() -> None:
    """Make the service current with the checkout's Data. The cache build runs in a short-lived process: its memory
    high-water would otherwise stay in this long-lived one."""
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                             initializer=make_process_background_only) as executor:
        executor.submit(_build_frontier_caches).result()
    clear_official_charts()
    build_missing_catalog_songs()
