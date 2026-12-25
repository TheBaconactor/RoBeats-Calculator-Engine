# Maintenance Playbook

This playbook covers the current optimizer runtime, GPU stack, persistence
layer, and documentation checks.

## Configuration and generated state

| Setting | Current contract |
|---|---|
| Config path | `METAFINDER_CONFIG_PATH`, otherwise `<engine>/config.ini` |
| Results database | `EVOLUTION_DB_PATH`, otherwise `<engine>/evolution.db` |
| Graceful stop file | `bin/STOP` |
| Timing frontier cache | `bin/timeline_frontier_cache/` |
| Force Great frontier cache | `bin/fg_response_frontier_cache/` |

`gear_optimizer/settings.py` documents every environment variable the engine reads.
Do not commit generated databases, caches, logs, or credentials.

## Performance investigations

Start with an explicit hypothesis and a correctness-preserving baseline.

Maintained harnesses include:

```bash
python -m tools list
```

Record the chart set, configuration, cache state, hardware, driver, Python
version, and profiler settings with benchmark results. A faster result is not
acceptable if CPU/GPU parity, exact rescore, retained witnesses, or either
leaderboard frontier changes unexpectedly.

## Service deployment

The service follows `origin/main` from its own checkout, so test before pushing and keep tracked edits out of it. New
game data and charts sync by themselves ([`Data/README.md`](../Data/README.md#auto-sync)); new code restarts the service.

| Variable | Purpose |
|---|---|
| `ROBEATSMETA_OPTIMIZER_SERVICE_MODE` | Marks a process as running under the service |
| `ROBEATSMETA_OPTIMIZER_CATALOG_DATA_DIR` | A chart library in place of `Data/` for the official song list |
| `EVOLUTION_DB_PATH` | External results database path |

Never commit API tokens or deployment secrets.

## Database maintenance

The results store is `gear_optimizer/store`; `store/schema.py` owns the schema
and `store/v19.py` the migration from the previous format.

- Current schema version is validated through `PRAGMA user_version`.
- Incompatible or unversioned existing databases fail loudly.
- `EVOLUTION_DB_PATH` selects an external database.
- Use `tools/db/` for inspection or narrowly scoped repair utilities.
- Keep Base and Force Great ranking and replay payloads separate.

Never edit a production database without a backup and a dry run. Database
repair tools should resolve charts through current chart metadata, validate
table names and payloads, and report skipped rows.

## Removing or replacing an implementation

1. Rewire production callers to the new owner.
2. Update maintained tools and tests.
3. Add parity or regression coverage for the replacement.
4. Delete the superseded modules and compatibility shims.
5. Add the retired path or symbol to `tests/test_repo_guardrails.py` when
   accidental reintroduction would be costly.
6. Update the architecture, navigation, and owning technical reference in the
   same pull request.

Git history is the archive for completed plans. Do not keep a finished
implementation plan in the maintained documentation index.

## Validation

For bytecode compilation, lint, type-checking, and repository guardrails:

```bash
python tools/dev/quality_check.py
```

For documentation and repository metadata only:

```bash
python -m pytest tests/test_repo_guardrails.py
python -m ruff check .
```

For runtime changes that do not require Vulkan:

```bash
python -m pytest -m "not gpu" tests/
```

For GPU execution, timing, cache, or reachability changes, also run the
GPU-marked suite on a Vulkan-capable machine:

```bash
python -m pytest -m gpu tests/
```

For any engine change, the proof gate runs a fixed set of official charts through
every surface a player or the website sees and compares each output with a base
tree's, then prices the solve's stages side by side in balanced `ABBA` order
(enforcing both cross-platform CPU execution time and instruction counts):

```bash
python tools/verify/gate.py ab <base tree>
python tools/verify/gate.py bench <base tree>
```

`tools/verify/gate.py` documents its `record` and `compare` steps. Identical outputs
prove a change lossless without a game oracle run. An intended output change fails
the gate and goes through the game oracles instead.

For changes to worker scheduling or GPU state, check that parallel execution
keeps the same loadouts, scores, trace bytes and tie ordering within each song.

```bash
python tools/verify/gate.py record worker-parity --check-workers 16
```

The additional run compares against a single worker on the frozen inputs.
It ranks sequence numbers within each song because songs can finish in a
different order. The regular comparison still checks global sequence numbers.

Report exactly which checks ran and which hardware-dependent checks remain.
