# Architecture

RoBeats Calculator Engine is a GPU-first optimization system with explicit
ownership boundaries for search, exact scoring, Force Great planning, and
persistence. This page follows the current production code. For a file-oriented
index, see [NAVIGATION.md](NAVIGATION.md).

## Runtime surfaces

The repository has two supported runtime surfaces:

- the command-line optimizer, which runs a selected chart queue; and
- the HTTP service, which isolates each optimization request and launches the
  command-line optimizer in a child process.

The production solver separates the two ranking objectives: Base and eligible
Force Greats (FG > Base for the same effective loadout). Both use a complete
branch-and-cut traversal of the admitted item pools, accelerated by GPU
scans and exact gem scoring. The Base solver constructs five-price dual
ceilings and Voronoi regions; FG adds pre-gem prices and gem caps derived
from Step-Up and Step-Down Base dominance. Heuristic seeds raise the
initial score floor but never determine completeness.

The mathematical model, bounds and exactness conditions are described in
[Exact loadout search](math/EXACT_LOADOUT_SEARCH.md). Up to 51 distinct
effective results per board are retained, with FG publication subject to
host replay validation and refill.

## Command-line optimizer

```mermaid
flowchart TD
    A["main.py"] --> B["gear_optimizer.cli.run"]
    B --> C["GearOptimizerApp.run"]
    C --> D["Update and managed-data synchronization"]
    D --> E["Configuration, database, and exported game data"]
    E --> F["Chart queue construction"]
    F --> G["Startup CPU work: timeline and FG frontier caches"]
    G --> I["pipeline.workers.solve_queue: one process per worker"]
    I --> J["Song preparation"]
    J --> K["CPU exact search with GPU Base and FG callbacks"]
    K --> L["Host replay, FG refill if needed, canonical rescore"]
    L --> N["Canonicalization (pipeline.storing)"]
    N --> O["Atomic SQLite persistence"]
```

`GearOptimizerApp._run_single_iteration()` owns startup ordering:

1. synchronize the client and optional managed frontier data;
2. load configuration and resolve paths;
3. initialize SQLite and synchronize exported game data;
4. load stats, gear, minis, and the selected chart queue;
5. build or verify timeline and Force Great response-frontier caches; and
6. solve the queue of `domain.jobs.SongTask`s (one per song run) with `pipeline.workers.solve_queue`.

## Execution and ownership

With 16 workers and 15 GiB of soft memory, automatic sizing starts
13 CPU clients and three GPU servers. On Apple Silicon (`darwin`),
automatic worker sizing targets the physical performance core count (for
example 4 P-cores → 3 CPU clients and one GPU server) so workers saturate
P-cores on a single MoltenVK runtime without E-core straggler stalls, with
macOS QoS classes and single-threaded BLAS/OpenMP pinning applied per worker.
Each server owns a Taichi runtime on its main thread and has three resident
song slots. Automatic sizing allows 2.5 GiB per server including its clients,
capped at three servers. `GpuLeases` in `[IterationEngine]` overrides
automatic sizing. Even a single-worker run keeps a separate GPU server for
isolation.

The CPU client prepares the song, runs the Base and Force Greats searches,
replays the winners and writes the boards to SQLite. It leases a slot for
each search and submits kernels to its owner. The client uploads data
missing from that slot and consumes each reply before reusing the pipe,
including when Force Greats prefetch fails. Both local and remote callers
use `gear_optimizer/gpu/batches.py` for score layouts and eligibility floors.

Replay runs after release. If some plans are unplayable, the CPU client
can use a wider page when the completed search proved its entire cutoff.
Otherwise it acquires a new slot for a wider search. Multiple CPU clients
use one Numba thread each for cuts.

```mermaid
flowchart LR
    A["CPU worker prepares song"] --> B["Lease a GPU slot"]
    B --> C["Base search"]
    C --> D["Force Greats search"]
    D --> E["Release slot and replay winners"]
    E -->|Use certified rows| E
    E -->|Wider search needed| B
    E --> F["Canonicalize and merge into SQLite"]
```

The CPU walk prepares the next DFS chunk while the executor scores the
previous one. Prefetched rows can use an older, lower pruning floor. The
host applies the current cutoff when accepting winners. Bulk scoring keeps
Base stats and strict eligibility floors on the device until FG completes.
A missing timeline after a reset requires another upload before Pincer DP.
CPU prebuild workers recycle individually so a large chart can keep running.

The main execution owners are:

- `gear_optimizer/pipeline/workers.py` for the queue on the run's worker
  processes;
- `gear_optimizer/pipeline/solve.py` for a song's stages;
- `gear_optimizer/pipeline/song.py` for the state of a song being solved and
  `pipeline/prepare.py` for its preparation;
- `gear_optimizer/solver/exact_bnb.py` and `gear_optimizer/solver/exact_dual.py`
  for the capless Exact Voronoi + Pincer Branch-and-Cut solver (Base and Force
  Greats), `gear_optimizer/gpu/exact_search.py` and `gear_optimizer/gpu/fg_scoring.py` for
  its GPU operations (exact Base and FG batch scoring, fused 3-wave 1-swap
  seeding/polish, Base Voronoi scan, and FG point-wise Pincer scan), and
  `gear_optimizer/solver/loadout_selection.py` for effective-loadout selection;
- `gear_optimizer/pipeline/fg.py` for Force Great preparation, planning and
  results;
- `gear_optimizer/pipeline/storing.py` for storing a solved song;
- `gear_optimizer/gpu/executor.py` for all GPU execution: in each GPU
  process one owner thread initializes Taichi and runs every GPU call.

Force Great payload materialization is CPU-only. The host reconstructs and validates
plans, can try the next surface for a rejected plan, and requests a wider exact
search if the playable board is short or falls below the unsearched cutoff.
This is separate from normal GPU scoring.

## Search, scoring, and Force Great frontiers

### Exact Voronoi & Pincer Branch-and-Cut search

- `gear_optimizer/solver/lagrangian_dual.py` shares five-price bounds with reverse search.
  `gear_optimizer/solver/exact_dual.py` owns surface extraction and gem-capped duals.
  `gear_optimizer/solver/exact_base.py`, `gear_optimizer/solver/exact_fg.py`,
  `gear_optimizer/solver/exact_dfs.py`, and `gear_optimizer/solver/projection.py`
  coordinate the DFS walk (grouping eligible gear per slot by 5-stat `(PP, CM, FM, FT, FF)`
  with resumable exact leaf expansion and dominated sub-box pruning), inverse projection
  (supporting interior cells, clamped `FM == 160` cells, and mini-depth lookahead), region
  bounds, and cuts. The typed requests and replies live in `gear_optimizer/solver/search_contracts.py`.
- `gear_optimizer/gpu/exact_search.py` and `gear_optimizer/gpu/fg_scoring.py` execute
  exact Base and FG batch gem scoring (with on-device within-batch 7-stat deduplication
  on fused bulk FG passes), fused 3-wave 1-swap seeding/polish, Base
  Voronoi + 8x8 sub-box scanning, and FG point-wise Pincer scanning on the GPU;
  `gear_optimizer/gpu/device.py` holds a process's GPU state, song uploads, and
  per-song GPU Base Pincer DP witness tables.
- `gear_optimizer/gpu/fields.py` declares the device fields; `gear_optimizer/gpu/base_eval_kernels.py` and `gear_optimizer/gpu/scoring.py` run on them.

Only `gear_optimizer/gpu/` imports Taichi. Offline cache keys are split by
profile (`solver` vs `reverse`) using AST logic fingerprinting
(`gear_optimizer/core/logic_fingerprint.py`) over only the Taichi kernel,
field, and struct modules for each profile, so host-only edits and
comments do not invalidate compiled kernels. The domain, frontier, solver,
trace and store packages stay usable without loading Taichi. Frontier versions
are computed on demand. FG bundle builds use 256 striped file locks.

On Windows and macOS (`darwin`), Taichi's advanced optimization pass can stall
for minutes compiling the Pincer kernel. Both platforms default to
`TI_ADVANCED_OPTIMIZATION=0` unless the caller already specified a value.
The service waits for Vulkan initialization before SciPy starts loading
on the CPU threads to avoid a Windows loader deadlock.

### Exact score and timing authority

- `gear_optimizer/solver/scoring/` owns integer score evaluation and canonical
  rescore.
- `gear_optimizer/domain/fever_timeline.py` owns Fever timeline semantics.
- `gear_optimizer/frontier/timeline_producer.py` constructs exact,
  non-dominated timing surfaces.
- `gear_optimizer/domain/timing_envelope.py` applies the selected timing model:
  `non-precise` (Perfects at chart time, early Greats only to order tied notes) or `precise`
  (hits anywhere inside their judgment windows, event-time fever). Clean official solves promote into the
  canonical catalog (`evolution.db`), where schema v21 stores both timing modes side by side; uploaded charts stay
  isolated. Hit guidance describes the selected mode's judgment and fever boundaries; neither mode promises the
  retired Frame-Safe guarantee at every frame timing.

CPU exact scoring is a production canonicalization boundary as well as a parity
oracle. It is not a silent recovery path for failed GPU execution.

### Force Great ownership

Force Great behavior is split by responsibility:

- `gear_optimizer/frontier/` owns the exact numba producer (Base and Force Great) and the disk caches of its output,
  including the startup prebuild; nothing there loads Taichi;
- `gear_optimizer/gpu/fg_scoring.py` owns production FG surface screening and exact batch gem scoring;
- `gear_optimizer/solver/fg_scoring.py` supplies host reference scoring, result decoding and next-surface rescoring for replay retries;
- `gear_optimizer/trace/` owns a surface's play: trace reconstruction, activation witnesses, the note graph and its hit
  schedule, physical replay and the persisted FG payload; and
- `gear_optimizer/solver/scoring/` owns canonical exact rescore of retained
  Force Great results.

Response-frontier identity includes the chart and score semantics that can
change a result. A missing or incompatible exact surface is an error.

## Canonicalization and persistence

`gear_optimizer/pipeline/storing.py` stores a solved song in the worker that
solved it. The song arrives as a `SongSolve` (`pipeline/results.py`: the Base search
surface and the Force Great results the FG stage published);
`pipeline/canonical.py` turns it into store rows (exact replays, which must
give the Base search's scores, identity and stats, each computed once) and
`store_solve` merges them with `store.db.store_results()` and prints what the
database holds. The solve publishes the final Base winners and the playable eligible FG
winners; candidates considered only for bounds or rejected by replay are
not included in the stored solve. The database can retain previously stored
results on a surviving row according to its board merge rules.

The database boundary is `gear_optimizer/store` (see DATABASE_SCHEMA.md):
`schema` for connections, the DDL and migrations; `boards` for board order and
the merge of new results; `db` for reads and writes; `records` for the typed
rows. One row per loadout holds its meta and Force Great results; each board
has its own ranking. `store.db.store_results()` merges a processed song's
results into its boards in one transaction.

## HTTP service

`gear_optimizer/robeatsmeta_service.py` exposes the supported service boundary:

- `GET /songs` returns the available chart catalog;
- `POST /optimize` runs an official or supplied chart;
- `POST /reverse` answers a score lookup, on a worker of its own with its own GPU context, so a lookup never waits for a solve
  slot;
- `POST /reverse/prepare` readies a song, and the timelines a lookup at a typed accuracy walks first, on the same worker while
  the row is typed, so the lookup itself only searches; and
- `POST /frontiers/refresh` re-reads the chart list and looks for a new revision.

The HTTP entry point delegates to `gear_optimizer/service/http.py`. A
`ServiceRuntime` owns admission, in-flight jobs, catalog state and the
worker processes. A single warm solver runs two official preparation
threads and one upload thread. Uploaded frontiers stay in request-local
memory. Only the exact search and refill need exclusive GPU access.
The independent reverse worker owns its lookup GPU context.

`POST /optimize` replies with `jobId`, `loadouts` and `traces`. Each loadout
has the fields of `store.records.Loadout` plus nullable `meta_trace_hash`
and `fg_trace_hash`. A non-null hash is the hexadecimal key of a witness
in `traces`. Use `on_meta` and `on_fg` for membership. The response lists
the meta board first and appends FG-only records. Uncommitted result
timestamps are zero. Consumers of the previous nested details and force
objects must update their decoders.

The solver replies with a small JSON routing header, a tab and the
encoded body. The service forwards those bytes to the HTTP client.
Clean official results enter a bounded background promotion queue.
Catalog builds wait for a separate commit acknowledgment after releasing
the solve slot. The updater drains work before a restart. A non-loopback
listener requires `ROBEATSMETA_OPTIMIZER_API_TOKEN`.

## Core invariants

1. **One GPU owner:** orchestration submits requests; worker threads and child
   processes do not mutate Taichi/Vulkan state.
2. **Exact visible scores:** retained results pass canonical integer and timing
   rescore before persistence.
3. **Separate objectives:** Base ranking uses `score`; Force Great ranking uses
   `fg_score`.
4. **Semantic cache identity:** any chart or solver semantic that changes a
   frontier changes its cache identity.
5. **Atomic persistence:** a processed song's retained results and attempt
   counters commit together.
6. **Isolated service jobs:** request-specific files and databases never reuse
   another request's mutable workspace.
7. **Fail loudly:** malformed score payloads, missing exact surfaces,
   incompatible schemas, and GPU failures do not produce plausible fallback
   results.

## Search invariants

- A score floor may prune only a region with a sound upper bound below it.
- Floor-limited Base evaluations must not be cached as unrestricted exact scores.
- The GPU surface workspace and traversal batch sizes are not search cutoffs.
- Effective identity is resolved before the top-k cutoff; gear names and three-Mini signature multisets must remain representable.
- FG replay rejection triggers refill when required, not a heuristic replacement board.

## Verification layers

- CPU tests cover scoring, timeline, configuration, and data contracts.
- GPU-marked tests cover Taichi/Vulkan parity, ownership, and execution.
- `tests/test_repo_guardrails.py` checks removed surfaces, sensitive exports,
  documentation links and code paths, config examples, and GitHub math syntax.
- Maintained benchmarks (`tests/benchmark_*.py`) measure performance; they do not
  redefine correctness.
