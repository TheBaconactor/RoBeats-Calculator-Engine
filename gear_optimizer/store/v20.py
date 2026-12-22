"""Atomic upgrade of inline witnesses. v19 had one file per mode, all released rows were Precise."""

import sqlite3

from ..core.timing_modes import PRECISE
from .records import trace_hash
from .tables import MODELESS_COLUMNS, VERSION, create_tables, truncate_wal, user_version


def migrate(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = user_version(conn)
        if version == VERSION:  # another writer migrated while we waited
            conn.commit()
            return
        if version not in (19, 20):
            raise ValueError(f"unexpected inline schema version {version}")
        for name in ("loadouts_meta_board", "loadouts_fg_board", "loadouts_meta_seq", "loadouts_fg_seq"):
            conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.execute("ALTER TABLE songs RENAME TO old_songs")
        conn.execute("ALTER TABLE loadouts RENAME TO old_loadouts")
        create_tables(conn)
        mode, args = ("?", (PRECISE,)) if version == 19 else ("timing_mode", ())
        conn.execute(f"INSERT INTO songs SELECT {mode}, name, last_updated FROM old_songs", args)
        conn.create_function("digest16", 1, lambda b: None if b is None else trace_hash(b), deterministic=True)
        for col in ("meta_trace", "fg_trace"):
            conn.execute(f"INSERT OR IGNORE INTO traces SELECT digest16({col}), {col} FROM old_loadouts WHERE {col} IS NOT NULL")
        conn.execute(
            f"INSERT INTO loadouts SELECT {mode}, {MODELESS_COLUMNS}, digest16(meta_trace), digest16(fg_trace) "
            "FROM old_loadouts", args,
        )
        conn.execute("DROP TABLE old_loadouts")
        conn.execute("DROP TABLE old_songs")
        conn.execute(f"PRAGMA user_version = {VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.create_function("digest16", 1, None)
    # Reclaim the old overflow pages once. VACUUM requires a committed transaction.
    conn.execute("VACUUM")
    truncate_wal(conn)
