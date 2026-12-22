# Database Schema

RoBeats Calculator Engine stores retained results in SQLite. `gear_optimizer/store` owns the format:
`records` (typed rows), `tables` (the DDL, schema version 21), `schema` (connections, migration), `boards` (board
order and the merge of new results), `db` (reads and writes), `v20` (migration from inline storage).

## Path and lifecycle

- `EVOLUTION_DB_PATH` overrides the database location for the current process; the default is
  `<engine>/evolution.db`.
- `schema.connect(path, write=True)` enables WAL, creates schema version 21 on an empty database and
  upgrades versions 19 and 20 in a transaction. The migration preserves compressed replay bytes, then runs VACUUM to reclaim space. Ensure free disk space for the temporary copy. A v19 file contains Precise rows.
- `schema.connect(path)` opens a read-only connection and requires version 21.

Runtime databases are generated state and must not be committed.

## Tables

### `songs`

One row per song and timing mode the optimizer has processed (a run that stored nothing still marks the song).

```sql
CREATE TABLE songs (
    timing_mode TEXT NOT NULL,
    name TEXT NOT NULL,
    last_updated REAL NOT NULL,
    PRIMARY KEY (timing_mode, name)
) STRICT;
```

### `loadouts`

One row per loadout of a song, timing mode and TeamBuff tier. A loadout keeps its results while it is stored: its meta
result (the best gem allocation without Force Greats, scored `score`) and its Force Greats result (scored
`fg_score`). Two boards list loadouts by those results; a loadout is stored while it is on at least one.

```sql
CREATE TABLE loadouts (
    timing_mode TEXT NOT NULL,
    song_name TEXT NOT NULL,
    team_buff TEXT NOT NULL,
    loadout_hash TEXT NOT NULL,
    gear TEXT NOT NULL,            -- JSON list of gear names, slot order
    minis TEXT NOT NULL,           -- JSON list: per equipped mini, its equivalent names (display order)
    primary_color TEXT NOT NULL,
    secondary_color TEXT NOT NULL,
    mini_ascension TEXT,           -- Mini Ascension version of the row's minis (NULL: an older row)
    score INTEGER NOT NULL,        -- the loadout's base score (single source)
    fg_score INTEGER,              -- its best known Force Greats score (NULL: never evaluated)
    meta_board INTEGER NOT NULL,   -- 1: on the meta board
    fg_board INTEGER NOT NULL,     -- 1: on the Force Greats board
    meta_updated INTEGER,          -- meta result: NULL columns = none
    meta_seq INTEGER,
    meta_result TEXT,              -- JSON {element, gems[6], stats[10]}
    fg_updated INTEGER,            -- Force Greats result: NULL columns = none
    fg_seq INTEGER,
    fg_result TEXT,                -- JSON {element, gems[6], stats[10], surface[11]}
    meta_trace_hash BLOB REFERENCES traces(trace_hash),
    fg_trace_hash BLOB REFERENCES traces(trace_hash),
    PRIMARY KEY (timing_mode, song_name, team_buff, loadout_hash),
    FOREIGN KEY (timing_mode, song_name) REFERENCES songs (timing_mode, name),
    ...
) STRICT;
```

Gems follow `stats.GEM_KINDS` and stats `gamedata.STATS`. `*_updated` is the unix second of the last write
of that result; `*_seq` numbers results in the order they were stored, across the whole database.
### `traces`

Each distinct replay is stored once. The key is a 16-byte BLAKE2b digest of
the zlib-compressed JSON. Board reads omit payloads. `db.load_traces`
loads selected witnesses. Two partial indexes support deletion of displaced
traces once both reference columns are clear.

```sql
CREATE TABLE traces (
    trace_hash BLOB PRIMARY KEY CHECK(length(trace_hash) = 16),
    payload BLOB NOT NULL
) STRICT;
```

SQL consumers needing the previous inline `meta_trace` and `fg_trace` columns
can read the `loadouts_v20` view. Queries against `loadouts` itself must use
the hash columns and join `traces` when payloads are needed.

## Boards

- Meta board (`meta_board = 1`): the loadouts with a meta result, by `score DESC, fg_score DESC (NULL last),
  meta_updated DESC, meta_seq`.
- Force Greats board (`fg_board = 1`): the loadouts whose FG result beats their score, by `fg_score DESC,
  score DESC, fg_updated DESC, fg_seq`.
- Each board lists `LOADOUTS_PER_SONG_LIMIT` (51) loadouts per song and tier: the best scores, the earliest
  stored among equal scores. A loadout off both boards is deleted with its results; one on a board keeps both
  results (an FG result off the FG board stays attached, and returns to the board when a place frees up).

Two partial indexes cover the board orders (`loadouts_meta_board`, `loadouts_fg_board`); two more hold the
entry numbers (`loadouts_meta_seq`, `loadouts_fg_seq`) so a write finds the next ones without a table scan.

## Python API

```python
from gear_optimizer.core.timing_modes import PRECISE
from gear_optimizer.store import db, schema

conn = schema.connect(path)                                   # read-only, version 21
boards = db.load_boards(conn, PRECISE, song, "T5")            # typed Loadout lists in board order
traces = db.load_traces(conn, PRECISE, song, "T5", [x.loadout_hash for x in boards.meta])
for loadout in db.iter_board(conn, "fg", mode=PRECISE, tier="T5"):  # catalog streams, song by song
    ...
```

Writes merge a solve's results (typed rows) into a song's boards in one transaction (`db.store_results`):
a run's worker builds them as it stores a song (`pipeline/canonical.py`, `pipeline/storing.py`). The merger compares hashes and updates only affected rows. Identical results keep their
timestamps and sequence numbers. A processed song still updates its timestamp.
The service promotes clean official solves directly from memory with `db.promote_rows`.
See [the HTTP contract](ARCHITECTURE.md#http-service) for the native JSON shape.

## Raw SQL

Direct SQL is appropriate for scalar inspection. Do not reimplement row decoding in a separate consumer; use
the store so format changes stay in one place.
