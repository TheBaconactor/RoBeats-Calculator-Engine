from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

_CACHE_ROOT: ContextVar[Path | None] = ContextVar("frontier_cache_root", default=None)
_EPHEMERAL: ContextVar[bool] = ContextVar("frontier_cache_ephemeral", default=False)
_EPHEMERAL_TIMELINE: ContextVar[dict[tuple, Any] | None] = ContextVar("frontier_ephemeral_timeline", default=None)
_EPHEMERAL_FG: ContextVar[dict[tuple, Any] | None] = ContextVar("frontier_ephemeral_fg", default=None)


def scoped_frontier_cache_dir(name: str) -> Path | None:
    root = _CACHE_ROOT.get()
    return root / name if root is not None else None


def frontier_cache_is_ephemeral() -> bool:
    return bool(_EPHEMERAL.get())


def ephemeral_timeline_store() -> dict[tuple, Any] | None:
    return _EPHEMERAL_TIMELINE.get()


def ephemeral_fg_store() -> dict[tuple, Any] | None:
    return _EPHEMERAL_FG.get()


@contextmanager
def temporary_frontier_cache_scope(root: str | Path) -> Iterator[None]:
    """Route one custom solve/replay to a caller-owned temporary cache without global env races.

    Context variables isolate concurrent threads and async tasks. Ephemeral callers also bypass
    process-global memory caches, so an uploaded chart cannot survive after this scope is deleted.
    """
    cache_root = Path(root)
    cache_root.mkdir(parents=True, exist_ok=True)
    root_token = _CACHE_ROOT.set(cache_root)
    ephemeral_token = _EPHEMERAL.set(True)
    try:
        yield
    finally:
        _EPHEMERAL.reset(ephemeral_token)
        _CACHE_ROOT.reset(root_token)


@contextmanager
def ephemeral_memory_frontier_scope() -> Iterator[None]:
    """Hold one uploaded chart's built frontiers strictly in request-scoped memory: zero disk writes,
    zero .npz deflate/inflate, and zero entries retained in shared frontier caches after exit."""
    ephemeral_token = _EPHEMERAL.set(True)
    tl_token = _EPHEMERAL_TIMELINE.set({})
    fg_token = _EPHEMERAL_FG.set({})
    try:
        yield
    finally:
        _EPHEMERAL_FG.reset(fg_token)
        _EPHEMERAL_TIMELINE.reset(tl_token)
        _EPHEMERAL.reset(ephemeral_token)
