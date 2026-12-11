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

The parent process runs no GPU work and the workers load no Taichi: the run's
few GPU processes each own a Taichi/Vulkan runtime (a GPU executor thread,
initialized on the process's main thread on macOS) and execute the workers' GPU scans, seed/polish and exact scoring requests.

## Execution and ownership

`gear_optimizer/pipeline/workers.py` solves the queue on `Workers` processes
(config.ini). Each worker takes the next task from a shared queue, solves it
(`pipeline/solve.py`: preparation, host-side Base and FG traversal using a GPU process for bounds and exact
scoring, then host replay and refill) and stores it
(`pipeline/storing.py`), the path the service's persistent worker takes for one
request with its own GPU executor. A Taichi runtime commits ~1.3 GiB up front on
Windows, so the run holds a fixed few (`_GPU_PROCESSES`), not one per worker;
the workers also run with one OpenBLAS thread, whose per-core buffers otherwise
commit ~0.7 GiB per process. Workers report on a pipe of
their own; the parent counts progress, replaces a worker that left for memory
or died in a song (that song fails), and stops them all on a stop request or a
lost GPU.

```mermaid
flowchart LR
    A["Worker: song preparation"] --> B["Worker: Base branch-and-cut"]
    B <-->|Scan and score| G["GPU executor process"]
    B --> C["Worker: FG Pincer search"]
    C <-->|Scan and score| G
    C --> F["Worker: replay and FG refill"]
    F -->|Expand search when needed| C
    F --> D["Worker: canonicalize and store"]
    D --> E[("SQLite")]
```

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

- `gear_optimizer/solver/exact_dual.py` extracts Base Pareto surfaces and computes five-price Base and ten-price
  gem-capped FG dual bounds; FG surface extraction is on the GPU; `gear_optimizer/solver/exact_bnb.py` runs capless
  hierarchical Branch-and-Cut + resumable chunked DFS;
  `gear_optimizer/solver/search_inputs.py` holds `SearchInputs`.
- `gear_optimizer/gpu/exact_search.py` and `gear_optimizer/gpu/fg_scoring.py` execute
  exact Base and FG batch gem scoring, fused 3-wave 1-swap seeding/polish, Base
  Voronoi + 8x8 sub-box scanning, and FG point-wise Pincer scanning on the GPU;
  `gear_optimizer/gpu/device.py` holds a process's GPU state, song uploads, and
  per-song GPU Base Pincer DP witness tables.
- `gear_optimizer/gpu/fields.py` declares the device fields; `gear_optimizer/gpu/kernels.py` and `gear_optimizer/gpu/scoring.py` run on them.

Only `gear_optimizer/gpu/` and `gear_optimizer/reverse/gpu_lines.py` import Taichi; the solver, frontier, trace, and
store layers run without loading it.

### Exact score and timing authority

- `gear_optimizer/solver/scoring/` owns integer score evaluation and canonical
  rescore.
- `gear_optimizer/solver/fever_timeline.py` owns Fever timeline semantics.
- `gear_optimizer/frontier/timeline_producer.py` constructs exact,
  non-dominated timing surfaces.
- `gear_optimizer/solver/timing_envelope.py` applies the selected timing model:
  `non-precise` (Perfects at chart time, early Greats only to order tied notes) or `precise`
  (hits anywhere inside their judgment windows, event-time fever). Clean official solves promote into the
  canonical catalog (`evolution.db`), where schema v20 stores both timing modes side by side; uploaded charts stay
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

Official charts solve on one warm process (`service_worker.py`), a custom item pool included; an uploaded chart gets a
process of its own with throwaway frontier caches. `service_update.py` follows `origin/main`: a new commit lands between
solves, new code restarts the service, and new `Data/` builds what it lacks.

```mermaid
sequenceDiagram
    participant Client
    participant Service
    participant Workspace
    participant Optimizer
    participant Database

    Client->>Service: POST /optimize
    Service->>Workspace: Select warm solver (official) or isolated worker (upload)
    Service->>Optimizer: Send JSON request over stdin to service_worker.py
    Optimizer->>Database: Persist canonical results (and promote clean official solves)
    Optimizer-->>Service: Return retained T5 loadouts over stdout
    Service-->>Client: Return optimization response
```

Non-loopback binding requires `ROBEATSMETA_OPTIMIZER_API_TOKEN`. Each solve gets
isolated data, configuration, binary-state, and database paths so concurrent
requests cannot share mutable optimizer state.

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
