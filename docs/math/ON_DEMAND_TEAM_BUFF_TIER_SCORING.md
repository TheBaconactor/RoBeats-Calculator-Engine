# On-Demand Team Buff Tier Scoring

The default results database retains the optimizer's baseline Team Buff rows,
normally `T5`. Derived views such as `NONE`, `T1`, `T10`, `T20`, `T50`, and
`T51` are recomputed from those retained loadouts rather than materialized by
the normal optimizer run.

`NONE` is the zero-effect view. `T51` represents the `51st+` non-zero cutoff.

## Scoring contract

`gear_optimizer.pipeline.team_buff_tiers` owns the recomputation:

- the loadout set comes from persisted baseline candidates;
- gem allocation is solved again for each tier and selected Team Color;
- Base and Force Great surfaces are ranked separately;
- retained scores receive exact CPU reference rescore; and
- malformed or missing Force Great response surfaces fail loudly.

The result is exact for each supplied retained loadout within the selected
scoring model. The production baseline uses exact loadout search, but the
baseline winners need not contain the globally optimal loadouts for a
different Team Buff tier. A derived tier view therefore does not establish
an exhaustive ranking over the full catalog.

## Python API

```python
from pathlib import Path

from gear_optimizer.chart import load_chart
from gear_optimizer.store import schema, db
from contextlib import closing
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.pipeline.team_buff_tiers import (
    build_team_buff_tier_db_batches,
)
from gear_optimizer.settings import paths
from gear_optimizer.domain.timing_envelope import time_song

song_key = "Rainshower (Easy) by Silentroom"
song = time_song(load_chart(Path("Data/Easy/Rainshower.txt")), "precise")

with closing(schema.connect(paths().database)) as conn:
    boards = db.load_boards(conn, song.mode, song_key, "T5")
    entries = boards.meta + [x for x in boards.fg if not x.on_meta]
    traces = db.load_traces(conn, song.mode, song_key, "T5", [x.loadout_hash for x in entries])

result = build_team_buff_tier_db_batches(
    entries=entries,
    traces=traces,
    song=song,
    curves=stat_curves(),
    tiers=("NONE", "T1", "T5", "T10", "T20", "T50", "T51"),
    limit=51,
)
```

Each requested tier maps to the ranked union of its Base and FG results.
For a custom pool, pass the job's catalog to resolve its gear and mini names.

`stat_curves` gives the game's stat curves (computed once from GearStats' formulas);
`load_chart` parses the chart (cached the same way) and `time_song` prepares it
for one timing mode.

## Timing modes

The song's timing mode selects the model: `time_song(chart, "precise")`
uses the exact timing-envelope model and is the default; `time_song(chart,
"non-precise")` evaluates chart-time hits and recomputes both surfaces for that
timing model. The optimizer prebuilds both timing frontiers at
startup; tier views remain derived rankings and must not replace the canonical
persisted leaderboard.

## Persistence

`build_team_buff_tier_db_batches` can construct DB-ready derived batches for
specialized workflows. Normal optimizer persistence intentionally writes only
the baseline tier to control database size and preserve a single canonical
runtime result.
