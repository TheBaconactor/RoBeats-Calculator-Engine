<div align="center">

![RoBeats Calculator Engine animated hero](docs/assets/brand/robeats-calculator-hero.gif)

# RoBeats Calculator Engine

**Exact, GPU-accelerated gear, Mini, gem and timing optimization for RoBeats.**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Numba](https://img.shields.io/badge/Numba-JIT-00A3E0)](https://numba.pydata.org/)
[![Taichi](https://img.shields.io/badge/Taichi-Vulkan-000000)](https://www.taichi-lang.org/)
[![Live on RoBeatsMeta](https://img.shields.io/badge/production-RoBeatsMeta-d97757)](https://robeatsmeta.net)

[RoBeatsMeta](https://robeatsmeta.net) · [Quick start](#quick-start) · [How it works](#how-it-works) · [Repository layout](#repository-layout) · [Documentation](docs/README.md)

</div>

> [!NOTE]
> An independent community project, not affiliated with or endorsed by RoBeats, Roblox, or any game publisher.

## What it does

RoBeats Calculator Engine is the optimization backend for
[RoBeatsMeta](https://robeatsmeta.net). Given a chart, a color context and an
eligible item catalog, it searches six gear slots, three distinct Minis,
90 gems and reachable timing surfaces to produce two separate rankings:

- **Base:** up to 51 distinct effective loadouts ranked by their best
  all-Perfect score.
- **Force Greats (FG):** up to 51 distinct effective loadouts ranked by
  their best eligible Force Great score, which must strictly exceed Base
  for the same loadout. Retained FG plans must pass replay validation.

Unlike a heuristic optimizer, the production solver does not stop after a
fixed number of generations or candidates. It uses mathematical upper
bounds to exclude noncompetitive regions, then exhausts the remaining
search space with exact GPU scoring. Heuristic seeding only improves
the initial score floor.

| Component | Algorithm |
|---|---|
| Base loadout search | Five-price Lagrangian dual, GPU Voronoi branch-and-cut |
| FG loadout search | Ten-price Pincer dual, Step-Up and Step-Down Base dominance |
| Gear traversal | CPU branch-and-cut, resumable depth-first enumeration |
| Timing | Symbolic non-dominated reachable surfaces |
| Gem allocation | Exact GPU search over reachable surfaces |
| Final scoring | Per-note integer floors with reference operation order |
| Publication | Canonical rescore, FG replay and exact-search refill |

**Exactness boundary.** The guarantee concerns the eligible catalog,
supported timing model and scoring rules, with sound bounds and completed
search. It is not a claim about arbitrary play: deliberate Okay, Miss and
combo-break strategies are out of scope. Frontiers use base hit windows;
Perfect Time can widen them, so modeled scores may under-report what wider
windows permit. Physical FG plans are subject to replay validation and the
retry policy.

## Quick start

You need Python 3.11 or newer, a Vulkan-capable GPU with current drivers, and disk space for frontier caches. The GPU
is required for the search; CPU implementations exist for reference and verification.

```bash
git clone https://github.com/TheBaconactor/RoBeats-Calculator-Engine.git
cd RoBeats-Calculator-Engine
python3 -m venv .venv
source .venv/bin/activate    # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Choose charts in `config.ini` (the repository ships the catalog under [`Data/`](Data/README.md)):

```ini
[CalculateSong]
Song_Name = Surf
Difficulty = Hard
```

Then run the optimizer:

```bash
python main.py
```

The first run compiles the Numba and Taichi kernels and builds any missing frontiers; later runs reuse them from
`bin/`. Results go to `evolution.db`, or to the path in `EVOLUTION_DB_PATH`. Press `Ctrl+C` once to stop gracefully and
twice to force an exit, or create `bin/STOP`.

<details>
<summary><strong>Every <code>config.ini</code> key</strong></summary>

`config.ini` accepts exactly these keys; an unknown or removed key stops the run with an error that names it.

| Section | Key | Default | Meaning |
|---|---|---|---|
| `[CalculateSong]` | `Song_Name` | empty (every chart) | Solve charts whose name contains this text |
| | `PreciseMode` | `precise-60` | Frame-safe Precise at 60, 144, 240 or 360 FPS, or `precise` for theoretical scoring |
| | `Difficulty` | `All` | `Easy`, `Normal`, `Hard` or `All` |
| | `TargetPrimary`, `TargetSecondary` | `All` | Colors to include, e.g. `Rush` or `Flow,Beat` |
| | `LoopForever` | `false` | Rescan and solve the queue again when it finishes |
| `[IterationEngine]` | `SongRepeats` | `1` | Independent searches per chart and timing mode. Each run recomputes scores and validates its own traces. |
| | `SongQueueLimit` | `0` (no limit) | Solve runs per pass: the queue takes the solves the database lacks first, then the least recently solved |
| | `Workers` | `0` (by machine) | Total solve process budget. Automatic sizing uses the logical performance core count on Windows hybrid CPUs and a quarter of logical cores elsewhere. |
| | `GpuLeases` | `0` (automatic) | GPU processes within that budget. Automatic sizing uses up to three based on workers and memory. A positive value requests a specific count, capped at one GPU per CPU client. [Measurements](docs/research/OPTIMIZER_REFACTOR.md#memory-and-throughput) |
| | `MemorySoftLimitGB` | `0` (off) | Soft memory budget used for automatic lease sizing. A CPU client exceeding its share of the budget is replaced after its song. |
| | `MemorySoftLimitPercent` | platform default | The same limit as a share of physical memory (`0` disables) |

</details>

### Timing modes

The queue runs the selected Precise mode alongside `non-precise`. A chart's `Timing Mode` header overrides the queue.
The service defaults to `precise-60`. Set `timingMode` to `precise-60`, `precise-144`, `precise-240`,
`precise-360`, `precise` (the original theoretical model), or `non-precise` (chart-time Perfects).
Each mode has separate results and caches. Existing scores keep their original mode.

Choose the lowest FPS you can sustain. Frame-safe scheduling reserves one update plus 1 ms for timestamp rounding.
It assumes the planned inputs arrive on time, the game clock advances normally and no update exceeds the chosen
frame interval. Human timing error, audio resync and frame drops can still change a score. The search may skip
a result when it cannot schedule the required inputs. It does not prove a global optimum over all playable schedules.

### Commands

```bash
python main.py                                 # Run the optimizer over the config.ini queue
python -m gear_optimizer.robeatsmeta_service --host 127.0.0.1 --port 8765   # HTTP service
python -m gear_optimizer.reverse --song "Surf (Hard) by Hyper Potions" --score 30590191 --accuracy 100 --casual 1234567 --gear-power 4321   # The set behind a Top Scores row
python -m tools list                           # List the developer tools
```

| Endpoint | Purpose |
|---|---|
| `GET /songs` | Official chart metadata |
| `POST /optimize` | Optimize an official chart or supplied chart text |
| `POST /reverse` | The sets behind a Top Scores row of an official chart, on a queue of its own |
| `POST /reverse/prepare` | Readies a song, and the walk a lookup at a typed accuracy starts with, while the row is typed |
| `POST /frontiers/refresh` | Re-read the chart list and look for a new revision |

Bind the service to loopback unless it sits behind a trusted boundary, and set `ROBEATSMETA_OPTIMIZER_API_TOKEN` before
exposing it to a network. Every environment variable the engine reads is documented in
[`gear_optimizer/settings.py`](gear_optimizer/settings.py).

## How it works

```mermaid
flowchart TD
    A["Chart, catalog and stat curves"] --> B["Song preparation"]
    B --> C["Reachable timing and FG frontiers"]
    C --> D["Base: 5-price dual + Voronoi"]
    D --> E["CPU traversal + exact GPU Base scoring"]
    E --> F["FG: 10-price dual + Pincer"]
    C --> F
    F --> G["CPU traversal + exact GPU FG scoring"]
    G --> H["Host replay and refill"]
    H -->|More contenders needed| F
    E --> I["Canonical Base winners"]
    H --> J["Canonical FG winners"]
    I --> K[("evolution.db")]
    J --> K
```

1. **Prepare:** resolve the eligible item pools, stat curves, chart and
   song-specific effects such as Mini Ascension.
2. **Build frontiers:** cache reachable, non-dominated Base and FG timing
   surfaces rather than sample hit timelines.
3. **Solve Base:** use five-price Lagrangian ceilings and GPU Voronoi
   scanning to partition stat space; traverse and exactly score the
   surviving gear and Mini combinations.
4. **Solve FG:** reuse the priced item space, adding pre-gem constraints
   and gem caps derived from feasible Base reallocation witnesses.
   GPU Pincer scanning eliminates regions that cannot reach the cutoff
   or beat Base.
5. **Publish:** reconstruct FG plans, retry or expand the search as
   required by the replay contract, canonically rescore retained results,
   and persist the final Base and FG winners.

### Why the search is exact

For a region of possible loadouts, a valid score ceiling $U$ bounds every
candidate's score. If the current 51st-best distinct score is $T_{51}$, then
$U<T_{51}$ proves the entire region cannot enter the board. Taking the
minimum of several valid dual ceilings tightens the bound. Unexcluded
regions are partitioned or exhaustively traversed; GPU workspace sizes
limit batch size, not the total number of candidates.

For the equations, worked example and proof obligations, read
[Exact loadout search](docs/math/EXACT_LOADOUT_SEARCH.md).
For the full execution flow, see [Architecture](docs/ARCHITECTURE.md).

## Repository layout

```text
RoBeats-Calculator-Engine/
├── main.py                   # Optimizer entry point
├── config.ini                # Chart and queue selection
├── gear_optimizer/
│   ├── pipeline/             # A solve end to end: queue, preparation, search, Force Greats, storing
│   ├── solver/               # Search and exact scoring: branch-and-cut, gem search, timing envelope, score tables
│   ├── frontier/             # Exact timing and Force Great frontiers and their caches (CPU, Numba)
│   ├── gpu/                  # Everything Taichi: fields, kernels, batch scoring, scans and the GPU's owner thread
│   ├── reverse/              # Score reverse-lookup: from a shown score to the set behind it, or why there is none
│   ├── trace/                # Stored builds to playable note plans, and their physical replay checks
│   ├── store/                # The results database: schema, boards, reads and writes
│   ├── core/, data/, domain/, ui/   # Shared utilities, the game export, job and board rules, progress output
│   ├── app.py, cli.py        # Run lifecycle and command line
│   ├── robeatsmeta_service.py, service/worker.py, service/updater.py   # HTTP service, its solve process and self-update
├── general_meta/             # Cross-song General Meta analysis
├── tools/                    # Verification gates, game oracles and maintenance utilities
├── tests/                    # CPU, GPU, parity and regression coverage
├── docs/                     # Architecture, mathematics and research
├── Data/                     # Charts and the game export
└── .github/                  # Contributing, governance, security, support and templates
```

Runtime databases, caches, logs and credentials stay out of version control.
[`docs/NAVIGATION.md`](docs/NAVIGATION.md) maps each behavior to the file that owns it.

## Development

```bash
python -m pip install -r requirements-dev.txt
python -m ruff check .
python -m pytest -m "not gpu" tests/
python -m pytest -m gpu tests/    # GPU, timing, cache or reachability changes
```

Tests cover regression, exhaustive small-pool comparisons, GPU/CPU parity and replay. They are not independent ground truth. Changes to scoring or timing also need independent reference verification:

| Tool | What it proves |
|---|---|
| [`python -m tools.verify.distinct`](tools/verify/distinct.py) | Times 256 distinct song titles, one chart and timing mode per title, in a fresh database. Reports queue time, sustained throughput excluding startup and drain, and input and result digests. |
| [`tools/verify/gate.py`](tools/verify/gate.py) | A fixed chart set through every output: a lossless change must match a base tree byte for byte, with each solve stage priced side by side |
| [`tools/verify/game_sim.py`](tools/verify/game_sim.py) | A frame-by-frame simulation of input matching, fever and score |
| [`tools/verify/frame_play.py`](tools/verify/frame_play.py) | A simulated player through a port of the game's frame loop and server replay |
| [`tools/verify/score_reverse_benchmark.py`](tools/verify/score_reverse_benchmark.py) | Seeded dev/held-out benchmark of the score reverse-lookup on fake players, whose Play Info is its input |
| [`tools/verify/fake_players.py`](tools/verify/fake_players.py) | Fake players: a real set, realistic hands, and the Top Scores row of their best play |
| [`tools/verify/verify_fg_game_oracle.py`](tools/verify/verify_fg_game_oracle.py) | Stored Force Great winners rescored by a port of the game's score path |
| [`tools/verify/reference_oracle/`](tools/verify/reference_oracle/README.md) | Note traces replayed through the reference score engine |

The [PR #193 verification summary](https://github.com/TheBaconactor/RoBeats-Calculator-Engine/pull/193) records the exact-search transition, including output improvements and CPU cost trade-offs. It is historical benchmark evidence, not a universal speed claim.

See the [contribution guide](.github/CONTRIBUTING.md) before opening a pull request.

## Documentation

| Topic | Where |
|---|---|
| All documentation | [`docs/README.md`](docs/README.md) |
| System design and file map | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`docs/NAVIGATION.md`](docs/NAVIGATION.md) |
| Exact loadout optimization | [Dual ceilings, Voronoi and Pincer](docs/math/EXACT_LOADOUT_SEARCH.md) |
| Scoring formulas and timing | [Formula reference](docs/math/FORMULA_REFERENCE.md), [Timing frontier](docs/math/TIMING_ENVELOPE_EXACT_FRONTIER.md) |
| Results database | [`docs/DATABASE_SCHEMA.md`](docs/DATABASE_SCHEMA.md) |
| Data layout and deployment | [`Data/README.md`](Data/README.md), [`docs/MAINTENANCE_PLAYBOOK.md`](docs/MAINTENANCE_PLAYBOOK.md) |
| Help and troubleshooting | [`.github/SUPPORT.md`](.github/SUPPORT.md) |
| Governance and maintainers | [`.github/GOVERNANCE.md`](.github/GOVERNANCE.md) |
| Security reports | [`.github/SECURITY.md`](.github/SECURITY.md) |

## License

Licensed under the [Apache License 2.0](LICENSE).
