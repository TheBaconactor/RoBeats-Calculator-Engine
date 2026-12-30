"""Validation of chart, custom catalog and score lookup requests."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import msgspec
from gear_optimizer.gamedata import GEAR_SLOTS

from gear_optimizer.core.timing_modes import DEFAULT_PRECISE, TIMING_MODES
from gear_optimizer.data.game_export import CUSTOM_GEAR_STATS, CUSTOM_MINI_STATS, load_catalog
from gear_optimizer.settings import paths

from .catalog import find_official_chart, read_official_chart_text
from .errors import RequestError

_MAX_CUSTOM_CHART_EVENTS = 4_000
_MAX_CUSTOM_POOL_ITEMS = 15
_MAX_CUSTOM_STAT = 999
_MAX_EXCLUDED = {"excludeGear": 400, "excludeMinis": 200}
_CUSTOM_ITEM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '\-_.!?()&+:]{0,31}$")
# Catalog names are only compared with these, so the rule is just printable: real names hold '*', ',' and unicode.
_EXCLUDED_NAME_RE = re.compile(r'^[^\x00-\x1f\x7f"\r\n]{1,64}$')

_CUSTOM_MINI_TYPES = ("Chill", "Flow", "Rush", "Beat", "Vibe")


@dataclass(frozen=True, slots=True)
class SolveRequest:
    job: str
    song_name: str  # the song key of the result rows
    chart_text: str  # with the Song Name and Timing Mode of this solve
    timing_mode: str
    uploaded: bool
    custom_pool: dict[str, list[Any]]
    promotes: bool  # into the catalog database
    job_id: Any = None
    wait_for_promotion: bool = False  # catalog builds count a song only after its catalog write commits

    def key(self) -> str:
        """Two requests join only with the same job and the same inputs: job ids can slug alike."""
        inputs = msgspec.json.encode([self.job_id, self.timing_mode, self.custom_pool, self.chart_text, self.uploaded,
                               self.promotes, self.wait_for_promotion], order="sorted")
        return f"{self.job}:{hashlib.sha256(inputs).hexdigest()[:16]}"

    def worker_payload(self) -> dict[str, Any]:
        return {
            "jobId": self.job_id,
            "chartText": self.chart_text,
            "songName": self.song_name,
            "customPool": self.custom_pool,
            "promoteTo": str(paths().database) if self.promotes else None,
            "uploaded": self.uploaded,
        }


def _job_slug(value: Any) -> str:
    """A job id as a directory name: bounded and unable to climb out of the run root."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip()).strip("_")[:80]
    return slug if slug.strip(".") else "job"


def _with_solve_headers(chart_text: str, song_name: str, timing_mode: str) -> str:
    """The chart with this solve's Song Name (the rows' key; Mini Ascension reads it) and Timing Mode. Every other header
    stays: the timeline cache key reads them, so an official chart finds its catalog frontier."""
    lines = chart_text.splitlines()
    for header, value in (("Timing Mode", timing_mode), ("Song Name", song_name)):
        position = next((i for i, line in enumerate(lines) if line.startswith(f"{header}\t")), None)
        if position is None:
            lines.insert(0, f"{header}\t{value}")
        else:
            lines[position] = f"{header}\t{value}"
    return "\n".join(lines) + "\n"


def _check_uploaded_chart(chart_text: str) -> None:
    lines = [line.strip() for line in chart_text.splitlines()]
    if "Song Data" not in lines:
        raise RequestError("custom chart has no Song Data section")
    if sum(map(bool, lines[lines.index("Song Data") + 1 :])) > _MAX_CUSTOM_CHART_EVENTS:
        raise RequestError(f"custom chart exceeds {_MAX_CUSTOM_CHART_EVENTS} replay events")


def _custom_items(raw: Any, field_name: str, stats: dict[str, str], types: tuple[str, ...]) -> list[dict[str, Any]]:
    """A request's custom items (an external boundary: every field is checked)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RequestError(f"{field_name} must be a list")
    if len(raw) > _MAX_CUSTOM_POOL_ITEMS:
        raise RequestError(f"{field_name} exceeds {_MAX_CUSTOM_POOL_ITEMS} items")
    items = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise RequestError("each custom pool item must be a JSON object")
        name = str(entry.get("name") or "").strip()
        if not _CUSTOM_ITEM_NAME_RE.match(name):
            raise RequestError(f"invalid custom item name {name!r}")
        if name.casefold() in seen:
            raise RequestError(f"duplicate custom item name {name!r}")
        seen.add(name.casefold())
        item_type = str(entry.get("type") or "").strip()
        if item_type not in types:
            raise RequestError(f"invalid custom item type {item_type!r} for {name!r}")
        item: dict[str, Any] = {"name": name, "type": item_type}
        for key in stats:
            value = entry.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_CUSTOM_STAT:
                raise RequestError(f"custom item {name!r} stat {key!r} must be an integer in 0..{_MAX_CUSTOM_STAT}")
            item[key] = value
        items.append(item)
    return items


def _excluded_names(request: dict[str, Any], field_name: str) -> list[str]:
    raw = request.get(field_name)
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > _MAX_EXCLUDED[field_name]:
        raise RequestError(f"{field_name} must be a list of at most {_MAX_EXCLUDED[field_name]} names")
    if not all(isinstance(entry, str) for entry in raw):
        raise RequestError(f"{field_name} entries must be strings")
    names = [name for name in map(str.strip, raw) if name]
    for name in names:
        if not _EXCLUDED_NAME_RE.match(name):
            raise RequestError(f"invalid excluded item name {name!r}")
    return names


def _refuse_taken_names(custom: list[dict[str, Any]], catalog: Iterable[str], excluded: list[str]) -> None:
    taken = {name.casefold() for name in catalog} - {name.casefold() for name in excluded}
    for item in custom:
        if item["name"].casefold() in taken:
            raise RequestError(f"custom item name {item['name']!r} is taken by a catalog item")


def _custom_pool(request: dict[str, Any]) -> dict[str, list[Any]]:
    """The request's custom items and exclusions. A custom item cannot take the name of a catalog item that stays."""
    gear = _custom_items(request.get("customGear"), "customGear", CUSTOM_GEAR_STATS, GEAR_SLOTS)
    minis = _custom_items(request.get("customMinis"), "customMinis", CUSTOM_MINI_STATS, _CUSTOM_MINI_TYPES)
    excluded_gear, excluded_minis = _excluded_names(request, "excludeGear"), _excluded_names(request, "excludeMinis")
    if gear or minis:
        catalog = load_catalog(paths().game_export)
        _refuse_taken_names(gear, catalog.gears, excluded_gear)
        _refuse_taken_names(minis, catalog.minis, excluded_minis)
    return {"customGear": gear, "customMinis": minis, "excludeGear": excluded_gear, "excludeMinis": excluded_minis}


def parse_request(request: dict[str, Any]) -> SolveRequest:
    job = _job_slug(request.get("jobId"))
    uploaded_text = str(request.get("chartText") or "").strip()
    song_id = str(request.get("targetSongId") or "").strip()
    if uploaded_text:
        chart_text, song_name = uploaded_text + "\n", job
        _check_uploaded_chart(chart_text)
    elif song_id:
        chart_text, song_name = read_official_chart_text(song_id), song_id
    else:
        raise RequestError("request must include targetSongId or chartText")
    timing_mode = str(request.get("timingMode") or DEFAULT_PRECISE).strip().lower()
    if timing_mode not in TIMING_MODES:
        raise RequestError(f"unknown timingMode {request.get('timingMode')!r}")
    pool = _custom_pool(request)
    promotes = not uploaded_text and not any(pool.values())
    return SolveRequest(job, song_name, _with_solve_headers(chart_text, song_name, timing_mode), timing_mode,
                        uploaded=bool(uploaded_text), custom_pool=pool, promotes=promotes, job_id=request.get("jobId"))


_SHOWN_NUMBERS = {"accuracy": (int, float), "gearMultiplier": (int, float), "casualScore": (int,), "gearPower": (int,)}


def _shown_numbers(raw: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    shown = {}
    for name in names:
        value = raw.get(name)
        if value is not None:
            if (
                not isinstance(value, _SHOWN_NUMBERS[name])
                or isinstance(value, bool)
                or not math.isfinite(value)
                or value < 0
            ):
                raise RequestError(f"{name} must be a non-negative number")
            if name == "accuracy" and value > 100:
                raise RequestError("accuracy must be at most 100")
            if name == "gearMultiplier" and value == 0:
                raise RequestError("gearMultiplier must be positive")
            shown[name] = value
    return shown


def _song_chart(raw: dict[str, Any]) -> str:
    song_id = raw.get("targetSongId")
    if not isinstance(song_id, str) or not song_id:
        raise RequestError("targetSongId is required")
    return str(find_official_chart(song_id))


def parse_lookup(raw: dict[str, Any]) -> dict[str, Any]:
    """What a Top Scores row shows, as the lookup worker takes it."""
    chart, score = _song_chart(raw), raw.get("score")
    if not isinstance(score, int) or isinstance(score, bool) or score <= 0:
        raise RequestError("score must be a positive integer")
    shown = {"chartPath": chart, "score": score, "matchMode": raw.get("matchMode", "Compete")}
    if shown["matchMode"] not in ("Compete", "Casual"):
        raise RequestError("matchMode must be Compete or Casual")
    return {**shown, **_shown_numbers(raw, tuple(_SHOWN_NUMBERS))}


def parse_prepare(raw: dict[str, Any]) -> dict[str, Any]:
    """A song a player is typing a row of, and its accuracy once typed: the lookup worker readies what that lookup walks."""
    return {"chartPath": _song_chart(raw), "prepare": True, **_shown_numbers(raw, ("accuracy",))}
