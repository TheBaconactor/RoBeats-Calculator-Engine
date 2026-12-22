"""Inline-to-reference migration, transaction boundaries and shared witnesses."""

import sqlite3
import zlib
from contextlib import closing
from dataclasses import replace

import msgspec
import pytest

from gear_optimizer.core.timing_modes import PRECISE, NON_PRECISE
from gear_optimizer.store import db, schema, tables
from gear_optimizer.store.records import Row, encode_trace, leaderboard_payload, trace_hash
from tests.store_support import fg_row, result


def test_trace_encoding_preserves_compact_utf8_and_hash():
    trace = {"chart": "音楽", "notes": [(1, 0.125), (2, None)]}
    original = zlib.compress('{"chart":"音楽","notes":[[1,0.125],[2,null]]}'.encode(), 6)
    assert encode_trace(trace) == original


def _v20(path, *, broken=False):
    rows = []
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(tables.SONGS_DDL)
        conn.execute("""CREATE TABLE loadouts (
            timing_mode TEXT, song_name TEXT, team_buff TEXT, loadout_hash TEXT,
            gear TEXT, minis TEXT, primary_color TEXT, secondary_color TEXT, mini_ascension TEXT,
            score INTEGER, fg_score INTEGER, meta_board INTEGER, fg_board INTEGER, meta_updated INTEGER,
            meta_seq INTEGER, meta_result TEXT, fg_updated INTEGER, fg_seq INTEGER, fg_result TEXT,
            meta_trace BLOB, fg_trace BLOB, PRIMARY KEY(timing_mode, song_name, team_buff, loadout_hash)
        ) STRICT""")
        for mode in (PRECISE, NON_PRECISE):
            conn.execute("INSERT INTO songs VALUES (?, 'Song A', 10)", (mode,))
            row = fg_row("same", 1, 2)
            data = tables._values(replace(row, loadout=replace(row.loadout, mode=mode),
                                          fg_trace=None if broken else row.meta_trace))
            rows.append(data)
            conn.execute("INSERT INTO loadouts VALUES (" + ",".join("?" * len(data)) + ")", data)
        conn.execute("PRAGMA user_version=20")
        conn.commit()
    return rows


def test_v20_shares_witnesses_across_modes_and_boards_without_changing_bytes(tmp_path):
    path = tmp_path / "inline.db"
    original = _v20(path)
    schema.ensure(path)
    with closing(schema.connect(path)) as conn:
        assert tables.user_version(conn) == 21
        assert conn.execute("SELECT COUNT(*) FROM traces").fetchone()[0] == 1
        assert set(map(tuple, conn.execute("SELECT * FROM loadouts_v20"))) == set(original)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_migration_constraint_failure_leaves_the_original_v20_database(tmp_path):
    path = tmp_path / "bad.db"
    original = _v20(path, broken=True)
    with pytest.raises(sqlite3.IntegrityError):
        schema.ensure(path)
    with closing(sqlite3.connect(path)) as conn:
        assert tables.user_version(conn) == 20
        assert set(conn.execute("SELECT * FROM loadouts")) == set(original)
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'traces'").fetchone()


def test_identical_merge_skips_writes_and_updates_collect_only_unreferenced_traces(tmp_path):
    shared = encode_trace({"sections": [1, 2]})
    with closing(schema.connect(tmp_path / "results.db", write=True)) as conn:
        def store(rows):
            db.store_results(conn, PRECISE, "Song A", "T5", rows, checkpoint=False)

        inputs = [replace(result(name, 10), meta_trace=shared) for name in ("a", "b")]
        store(inputs)
        changes = []
        conn.set_trace_callback(changes.append)
        store(inputs)
        assert not any(q.startswith(("INSERT INTO loadouts", "DELETE FROM loadouts", "INSERT OR IGNORE INTO traces"))
                       for q in changes)
        assert not any("payload" in q for q in changes)
        store([result("a", 11)])
        assert conn.execute("SELECT COUNT(*) FROM traces WHERE payload=?", (shared,)).fetchone()[0] == 1
        store([result("b", 12)])
        assert conn.execute("SELECT COUNT(*) FROM traces WHERE payload=?", (shared,)).fetchone()[0] == 0
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_native_http_payload_shares_one_witness_across_all_references():
    trace = {"frontier_trace": [{"section": 1}]}
    blob = encode_trace(trace)
    rows = [Row(fg_row(name, 10, 11).loadout, blob, blob) for name in ("a", "b")]
    payload = leaderboard_payload(rows, {blob: trace})
    assert payload == leaderboard_payload(rows)
    body = msgspec.json.decode(msgspec.json.encode(payload))
    key = trace_hash(encode_trace(trace)).hex()
    assert body["traces"] == {key: trace}
    assert len(body["loadouts"]) == 2
    for value in body["loadouts"]:
        assert value["meta_trace_hash"] == value["fg_trace_hash"] == key
        assert value["on_meta"] and value["on_fg"]
        assert "force" not in value and "details" not in value
