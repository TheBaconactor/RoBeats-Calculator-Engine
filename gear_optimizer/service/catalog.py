"""Official chart index and lazy compressed chart cache."""

from __future__ import annotations

import logging
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from gear_optimizer.chart import read_header
from gear_optimizer.settings import DIFFICULTIES, paths, service_settings

from .errors import RequestError
from .runtime import runtime

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _OfficialCharts:
    songs: tuple[dict[str, str], ...]
    paths_by_song_id: dict[str, Path]
    # Compressed UTF-8 chart bodies populated lazily on first solve (~<12 MB for the entire catalog) so repeated
    # official solves never seek the chart HDD again; cleared whenever runtime().charts resets.
    compressed_text_by_song_id: dict[str, bytes] = field(default_factory=dict)


def _official_song_directories() -> tuple[tuple[str, Path], ...]:
    """The chart folders behind the official song list: the engine's Data, or a configured library's `<level> Songs`."""
    configured = service_settings().catalog_data_dir
    if not configured:
        return tuple((difficulty, paths().chart_dir(difficulty)) for difficulty in DIFFICULTIES)
    root = Path(configured).expanduser().resolve()
    directories = tuple((difficulty, root / f"{difficulty} Songs") for difficulty in DIFFICULTIES)
    missing = [str(folder) for _difficulty, folder in directories if not folder.is_dir()]
    if missing:
        raise RuntimeError(f"ROBEATSMETA_OPTIMIZER_CATALOG_DATA_DIR lacks {', '.join(missing)}")
    return directories


def _read_official_charts() -> _OfficialCharts:
    songs: list[dict[str, str]] = []
    paths_by_song_id: dict[str, Path] = {}
    for difficulty, folder in _official_song_directories():
        for chart in sorted(folder.glob("*.txt")):
            try:
                header = read_header(chart)
            except (OSError, ValueError):
                logger.warning("unreadable chart header, chart left out of the song list: %s", chart, exc_info=True)
                continue
            song_id = header.get("Song Name", "")
            if not song_id:
                continue
            title = re.sub(r" \((Hard|Normal|Easy)\)$", "", header.get("Title", ""))
            songs.append({
                "songId": song_id,
                "difficulty": difficulty,
                "primaryElement": header.get("Primary Color", ""),
                "secondaryElement": header.get("Secondary Color", ""),
                "title": title,
                "artist": header.get("Artist", ""),
                "audioId": header.get("Audio Asset ID", "").replace("rbxassetid://", ""),
                "coverImageId": header.get("Cover Image ID", ""),
            })
            paths_by_song_id.setdefault(song_id, chart)
    return _OfficialCharts(tuple(songs), paths_by_song_id)


def _official_charts() -> _OfficialCharts:
    """The official charts, read once: requests never stat the chart library (on the HDD that costs ~0.4 s)."""
    state = runtime()
    with state.charts_lock:
        if state.charts is None:
            state.charts = _read_official_charts()
        return state.charts


def clear_official_charts() -> None:
    with runtime().charts_lock:
        runtime().charts = None


def list_official_songs() -> list[dict[str, str]]:
    """The song list for a host picker. Titles lose their difficulty suffix, so a family collapses to one entry."""
    return [dict(song) for song in _official_charts().songs]


def find_official_chart(song_id: str) -> Path:
    """The chart whose Song Name header is exactly `song_id`: hosts echo back a listed songId."""
    chart = _official_charts().paths_by_song_id.get(song_id)
    if chart is None:
        raise RequestError(f"no official chart matches {song_id!r}")
    return chart


def read_official_chart_text(song_id: str) -> str:
    """Read an official chart's text from the in-memory compressed cache (reading disk once per catalog revision)."""
    catalog = _official_charts()
    chart = catalog.paths_by_song_id.get(song_id)
    if chart is None:
        raise RequestError(f"no official chart matches {song_id!r}")
    compressed = catalog.compressed_text_by_song_id.get(song_id)
    if compressed is not None:
        return zlib.decompress(compressed).decode("utf-8")
    text = chart.read_text(encoding="utf-8")
    with runtime().charts_lock:
        catalog.compressed_text_by_song_id[song_id] = zlib.compress(text.encode("utf-8"), 1)
    return text
