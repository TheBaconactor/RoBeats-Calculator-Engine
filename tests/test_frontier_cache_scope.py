from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gear_optimizer.frontier.cache_scope import (
    ephemeral_fg_store,
    ephemeral_memory_frontier_scope,
    ephemeral_timeline_store,
    frontier_cache_is_ephemeral,
    scoped_frontier_cache_dir,
    temporary_frontier_cache_scope,
)


def test_temporary_frontier_scope_is_context_local_and_resets(tmp_path: Path) -> None:
    roots = [tmp_path / "one", tmp_path / "two"]

    def inspect(root: Path) -> tuple[Path | None, Path | None, bool]:
        with temporary_frontier_cache_scope(root):
            return (
                scoped_frontier_cache_dir("timeline"),
                scoped_frontier_cache_dir("fg_response"),
                frontier_cache_is_ephemeral(),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(inspect, roots))

    assert results == [
        (roots[0] / "timeline", roots[0] / "fg_response", True),
        (roots[1] / "timeline", roots[1] / "fg_response", True),
    ]
    assert scoped_frontier_cache_dir("timeline") is None
    assert frontier_cache_is_ephemeral() is False


def test_temporary_frontier_scope_owns_both_real_disk_cache_paths(tmp_path: Path) -> None:
    from gear_optimizer.frontier.fg_cache_store import FG_RESPONSE_FRONTIER_CACHE
    from gear_optimizer.frontier.timeline_cache import TIMELINE_FRONTIER_CACHE

    with temporary_frontier_cache_scope(tmp_path / "job"):
        assert TIMELINE_FRONTIER_CACHE.directory() == tmp_path / "job" / "timeline"
        assert FG_RESPONSE_FRONTIER_CACHE.directory() == tmp_path / "job" / "fg_response"


def test_ephemeral_memory_frontier_scope_writes_no_disk_and_leaves_shared_lrus_clean(
    tmp_path: Path, monkeypatch
) -> None:
    import numpy as np
    from gear_optimizer.frontier.fg_cache import (
        _scoring_bundle_memory,
        load_response_frontier_scoring_bundle,
    )
    from gear_optimizer.frontier.timeline_cache import (
        _frontier_payload_memory,
        build_or_load_timeline_frontier_payload,
    )
    from tests.curves_support import synthetic_curves
    from tests.songs_support import make_song

    tl_dir = tmp_path / "timeline"
    fg_dir = tmp_path / "fg"
    monkeypatch.setenv("TIMELINE_FRONTIER_CACHE_DIR", str(tl_dir))
    monkeypatch.setenv("FG_RESPONSE_FRONTIER_CACHE_DIR", str(fg_dir))
    song = make_song((0.0, 0.2, 0.4), mode="precise", name="Ephemeral Scope Unit", difficulty="Easy", last_note_time=0.4)
    curves = synthetic_curves({
        "Fever Time": np.ones((161,), dtype=np.float32) * 0.15,
        "Fever Fill Rate": np.ones((161,), dtype=np.float32) * 0.333,
    })

    with ephemeral_memory_frontier_scope():
        assert frontier_cache_is_ephemeral() is True
        tl_first = build_or_load_timeline_frontier_payload(song, curves)
        tl_second = build_or_load_timeline_frontier_payload(song, curves)
        assert tl_first.cache_source == "built"
        assert tl_second.cache_source == "memory"
        assert tl_first.payload is tl_second.payload
        assert tl_first.cache_key not in _frontier_payload_memory

        fg_first = load_response_frontier_scoring_bundle(song, curves)
        fg_second = load_response_frontier_scoring_bundle(song, curves)
        assert fg_first is fg_second
        assert fg_first.cache_key not in _scoring_bundle_memory
        assert len(ephemeral_timeline_store()) == 1
        assert len(ephemeral_fg_store()) == 1

    assert frontier_cache_is_ephemeral() is False
    assert ephemeral_timeline_store() is None
    assert ephemeral_fg_store() is None
    assert not tl_dir.exists()
    assert not fg_dir.exists()


def test_weighted_lru_accounts_for_replacement_eviction_and_scope():
    from gear_optimizer.frontier.cache import MemoryLru

    cache = MemoryLru(6, len)
    a, b, c = ("cat", 1), ("cat", 2), ("dog", 1)
    cache.put(a, b"123")
    cache.put(b, b"456")
    assert cache.get(a) == b"123"
    cache.put(c, b"12")
    assert b not in cache and a in cache
    cache.put(a, b"x")
    cache.put(b, b"123")
    assert c in cache
    with ephemeral_memory_frontier_scope():
        assert cache.get(a) is None
        cache.put(a, b"123456")
    assert cache.get(a) == b"x"
    cache.put(a, b"1234567")
    assert a not in cache and b in cache and c in cache
    assert cache.pop_prefix(("cat",)) == 1
    cache.put(a, b"1234")
    assert c in cache
    cache.pop(c)
    cache.put(b, b"12")
    assert a in cache
    cache.clear()
    cache.put(a, b"123456")
    assert a in cache and b not in cache
