# GPU scheduling and storage verification

Measured on 2026-12-21 against revision `4f5e4f25` on Windows with Python 3.11.9, Taichi 1.7.4 and a Radeon RX 7900 XTX.

## Correctness

A search could previously issue consecutive GPU calls to different processes. Device fields from another song could then supply a bound. Each new search owns one process for the whole Base and Force Greats proof. A missing timeline is an error. A reset restores the active song's data before retrying.

On the 16-chart gate in both timing modes, two runs of the old 16-worker configuration disagreed with the original single-worker reference by 732 and 577 loadout keys respectively. Those numbers count the symmetric difference of key sets. The refactored 16-worker run matched all 2,625 reference loadouts including scores, compressed witnesses and within-song sequence order.

Repeat the parallel check with a fresh run label. It also compares the CLI and in-process solver and checks that the frozen frontier cache stays unchanged.

```powershell
python tools/verify/gate.py record parallel-proof --check-workers 16
```

Two new-format records matched across all 10,562 gate outputs. The comparison to the old format had 414 expected representation differences. They comprised 32 native entry sets, 378 tier batches and four service responses. All other outputs matched. All shared fields across 29,834 tier rows agreed. Reformatting the four native responses with the original formatter reproduced the original responses. No legacy formatter ships with the new engine.

The independent game scorer matched every saved first-place Force Greats score, 31 of the 32 chart and mode pairs. The precise debug chart had no qualifying Force Greats row. For Calamity Fortune, the scheduled activation moved inside its allowed interval. Both the game-simulation replay and the scorer returned 51,082,339.

## Timings and response sizes

Both trees used one OpenBLAS thread and `TI_ADVANCED_OPTIMIZATION=0`. The latter is now the Windows default. The batch run includes process startup and uses prebuilt frontier caches. Warm service numbers are medians of nine requests per path, four for uploads. They cover the in-process service call through JSON serialization, excluding network transfer.

| Workload | Original | Refactored | Original bytes | Refactored bytes |
|---|---:|---:|---:|---:|
| 16-worker CLI | 23.87 s | 23.27 s | | |
| Official chart | 82.58 ms | 71.79 ms | 390,550 | 159,017 |
| Strong official chart | 71.49 ms | 65.79 ms | 246,536 | 97,558 |
| Custom equipment | 70.42 ms | 56.31 ms | 383,171 | 111,911 |
| Uploaded chart | 340.09 ms | 331.87 ms | 246,274 | 101,584 |

In one simultaneous upload and two-official-request trial the official responses completed at 244 and 310 ms, previously 414 and 490 ms. The last response arrived at 492 ms, previously 490 ms. The advantage in this sample was earlier official responses. Batch timing varied with machine load and the old parallel run produced different winners.

## Storage

A separate copy of the original v20 database shrank from 926,089,216 to 428,257,280 bytes after migration and compaction. All 4,574 song rows and 255,261 loadout rows matched the source byte for byte through `loadouts_v20`. The normalized store contained 114,336 distinct witnesses and passed SQLite integrity and foreign-key checks. See [database lifecycle](../DATABASE_SCHEMA.md#path-and-lifecycle) before upgrading an external reader.

## Scope and checks

The largest runtime Python module went from 3,109 to 928 lines. Counting every Python file under `gear_optimizer`, including new modules, the total went from 32,060 to 32,570. The new migration, worker protocol, typed contracts and recovery paths outweighed the removed compatibility code.

The full suite ran in four disjoint groups with 1,217 passes and two skips. The local database lacked the historical Decoy World VIP loadout and the macOS VM-counter check requires macOS. Ruff and the configured Pyright checks passed. A loopback HTTP run validated the four request paths concurrently, including response lengths and references to the deduplicated traces.

## Solver follow-up

This comparison starts with the refactored workspace measured above. The solver and reverse lookup now share the item pricing and mini tie rules. Base and Force Greats use one definition of an equivalent loadout. The CPU and GPU emit the same eight winner fields for one decoder. Reverse lookup constructs a found set only after a surface reproduces the requested score.

The gem swap calculation now computes the maximum loss once per total gem count. For a cap of K, enumerating splits takes O(K²) work after the points scan, down from O(K³). Ranking still sorts scores. It builds identity keys only through the relevant score range, extending that range for duplicates and including every tie at the boundary. If all scores tie, every row still gets a key.

| Isolated operation | Before | After |
|---|---:|---:|
| Rank 8,192 candidates for 51 places | 2.69 ms | 0.46 ms |
| Rank 8,192 candidates with every score tied | 20.26 ms | 6.72 ms |
| Five-price search, 64 item rows, 50 steps | 36.59 µs | 28.54 µs |
| Ten-price search, 64 item rows, 90 steps | 59.56 µs | 41.03 µs |
| Five-price search, 384 item rows, 50 steps | 77.40 µs | 67.85 µs |
| Ten-price search, 384 item rows, 90 steps | 140.97 µs | 113.63 µs |

These are local medians on seeded synthetic inputs with one OpenBLAS thread. Ranking used five repeats of seven calls at this size. Pricing used eleven repeats of 400 calls after compilation. These figures address individual operations. The initial end-to-end run built the frontier caches and later runs reused them, so their elapsed times cannot establish a whole-run speedup.

The final 16-chart run in both timing modes matched all 10,562 outputs from the starting workspace. The 16-worker run agreed with the single-worker run, including the order of tied loadouts. The shared decoder also preserved the results and ordering of 52,040 synthetic rows using the GPU output layout.

All 144 ranking cases matched the starting implementation. The pricing comparison matched 1,104 outputs byte for byte, including winners, signed prices and gem caps. All 300 color and stat configurations and 38,100 pre-gem stat rows also matched. On Aether (Easy), reverse lookup retained all 38 price vectors, their values and the same score ceiling.

The runtime package fell from 32,570 to 32,388 Python lines, a net reduction of 182. Tests grew by 61 lines. These counts include comments and blank lines. The largest runtime file has 926 lines. The configured Pyright check now covers 99 files, up from 90.

The follow-up suite passed 1,221 tests across disjoint groups. The two skips were the missing Decoy World VIP replay and the macOS-only VM counter check. Ruff, Pyright and the Git whitespace check passed. Cross-song lookups now raise a clear ValueError before searching if a play lacks Gear Power.

## GPU lease sweep

The new automatic setting chose **six GPU leases and ten CPU clients** on this i9-13900K with 64 GiB of RAM and an RX 7900 XTX (Windows driver 32.0.31041.1004). The comparison starts from the workspace after the solver follow-up above.

| 512 solves with 16 workers | Original three leases | Automatic, first run | Automatic, repeat |
|---|---:|---:|---:|
| Sustained solves/s | 40.43 | 74.03 | 71.88 |
| Solve queue including startup and teardown | 33.59 s | 26.82 s | 26.99 s |
| Compute engine active | 42.1% | 71.4% | 69.6% |
| CPU cores used inside the GPU processes during searches | 9.4 | 5.2 | 5.1 |
| Peak sampled private commit, all child processes | 8.49 GiB | 13.20 GiB | 13.23 GiB |

The two automatic runs averaged 80% more sustained solves per second and 20% less elapsed time for the full queue. The initial benchmark ran with worker memory recycling disabled. Both automatic runs used the normal 35% memory guard. The increase in private commit was about 4.7 GiB. It includes host allocations and cannot be interpreted as dedicated GPU memory.

### Lease count and throughput

The sweep used the same 16 gate charts in both timing modes. Each process pool solved the 32-task list 24 times, keeping the same order and writing to its own initially empty database. Timings used the 640 completions between numbers 64 and 704. Tests used the CLI's performance-core placement, one OpenBLAS thread, prebuilt frontier files and warm kernel caches. Memory recycling was disabled during the sweep.

| Leases | CPU clients | Solves/s | Compute engine active | No GPU call in progress | Private commit |
|---:|---:|---:|---:|---:|---:|
| 3 | 13 | 49.31 | 49.8% | 2.86% | 8.77 GiB |
| 4 | 12 | 61.78 | 59.8% | 1.02% | 10.33 GiB |
| 5 | 11 | 71.86 | 68.7% | 0.31% | 13.31 GiB |
| 6 | 10 | 75.21 | 72.4% | 0.55% | 13.43 GiB |
| 7 | 9 | 73.30 | 72.4% | 1.24% | 14.91 GiB |
| 8 | 8 | 69.65 | 68.3% | 2.51% | 16.44 GiB |

Windows GPU Engine Running Time counters were sampled about every 250 ms and summed for the solver processes on the same compute engine. This measures engine activity. It cannot tell how many shader lanes were occupied. A separate timer measured the union of host-side executor calls, which include driver work, transfers and synchronization. Five leases initially delivered 71.42 solves/s, but one process disappeared from the Windows counter sample. The table uses the repeated five-lease measurement with all five counters present.

### What limited the GPU

- Parallel CPU cut searches competed with GPU submission. Holding the original code at five leases and limiting cut work to one thread per search process increased throughput from 56.81 to 66.74 solves/s. CPU use inside those processes dropped from 11.8 to 4.9 cores. Single-lease searches still use parallel cuts.
- The old warmup compiled two point-scan variants. Each process could spend around seven seconds compiling its first coarse Pincer scan during a real song. Timing collection now uses a runtime flag and warmup covers both stride paths.
- Force Greats collection, scoring and deterministic winner selection now share one kernel invocation. A 32-solve profile went from 1,685 to 1,458 Taichi launches and removed 76 intermediate work-count reads. A trailing count lets the host retry an overflowing batch in halves, including when Base rows remain on the device.
- At six leases, five searches were typically active. Seed and polish occupied about 20% of summed lease time and Pincer scans about 17%. In a separate client profile, replay averaged 15.7 ms per solve, canonicalization 8.1 ms and SQLite writer waits 2.6 ms. Overlapping replay preparation and moving trace hashing ahead of the lock improved the five-through-seven-lease trials by at most about 1%. The extra scheduling code was discarded.

The six-lease result was fastest in this test. Seven was close. Bigger pools left fewer CPU clients for preparation, replay and storage. These timings describe a repeated local chart set, so they cannot predict a cold full-catalog run. To tune another device, set `Workers = 16` and `GpuLeases` under `[IterationEngine]`. Zero selects automatic sizing. The GPU process count always leaves at least one client per lease.

### Verification

All six pool sizes and both automatic runs matched the 2,657 stored rows of the single-worker reference after excluding write timestamps and normalizing cross-song insertion order. This retained scores, loadouts, trace hashes, board membership and within-song tie order. The independent gate matched all 10,562 outputs, including service responses. The frozen cache versions also matched. The single-worker, parallel and service databases passed SQLite integrity and foreign-key checks.

The runtime package dropped from 32,388 to 32,311 Python lines, including comments and blanks. Tests gained 44 lines. The suite passed 1,225 tests across eight disjoint groups. The historical Decoy World loadout was unavailable and the macOS VM check was skipped on Windows. The 73 focused configuration, worker, executor and pipeline tests passed again after adding the negative lease-count guard. Ruff, Pyright and the Git whitespace check passed.

## Memory and throughput

### Distinct-song simplification audit

Run `python -m tools.verify.distinct --workers 16` on the same catalog to check the sample and output digests.
The local comparison used the same 256 titles, one chart and timing mode each, prebuilt frontiers and a fresh
database per run. The benchmark measures 207 intervals between completions 33 and 240. All 22,440 row digests
matched after excluding write timestamps and normalizing cross-song completion order.

The table gives medians of three instrumented direct queue runs per version on Windows with 13 CPU workers
and three GPU servers. CPU and memory measurements came from a separate process sampler.

| Measurement | `91c0bd20` | Simplified |
|---|---:|---:|
| Sustained solves/s | 54.44 | 62.38 |
| Full queue | 28.60 s | 20.82 s |
| CPU per solve including startup | 581.54 ms | 488.65 ms |
| CPU per solve during sustained window | 127.42 ms | 133.23 ms |
| Peak summed working sets | 4,221.8 MiB | 4,090.6 MiB |
| Peak private commit | 7.98 GiB | 7.96 GiB |
| Peak dedicated VRAM | 971.2 MiB | 971.2 MiB |

CPU placement matters. GPU servers now request the CLI's performance-core policy directly on Windows hybrid CPUs,
including above-normal process priority. In a separate control with this policy applied to both versions before
server startup, the baseline reached 71.21 solves/s and the simplified code reached 67.35. System load varied.
The direct queue gain does not establish a speedup for an already pinned CLI.

The queue now takes constant auxiliary space for pending task indices. The previous scheduler indexed repeats
in linear space. Array transport still scales linearly with payload bytes. Protocol 5 carries array metadata
and uses a 3 MiB shared arena per worker for bulk transfers. Larger buffers travel inline. Single and multi-chunk
scans share preparation and result handling. The uncommon multi-chunk kernels compile on first use.
Profiles recorded 3,023 search requests in each version. Request counts do not measure GPU cycles or energy.

### Historical repeated-chart measurements

At the time of the following measurements, automatic sizing selected six GPU leases and ten CPU clients with 16 workers and this machine's memory budget. The starting version already included the lease sweep above. Both versions used the normal 35% memory guard, one OpenBLAS thread per process, prebuilt frontiers, warm compiled kernels and a fresh database for each run.

### Six leases before and after

Each of three runs per version processed 768 solves, repeating the same 16 charts in both timing modes. The table gives medians. Sustained throughput and CPU time cover the middle 640 completions. Queue time covers the full call to `solve_queue`, including process startup and shutdown. Throughput ranged from 62.21 to 72.26 solves/s before and 71.19 to 79.87 after. Startup varied considerably. These results describe a local, repeated workload. Cold full-catalog performance was not measured.

| Measurement | Before | After | Change |
|---|---:|---:|---:|
| Sustained solves/s | 65.92 | 75.79 | +15.0% |
| Full queue | 37.06 s | 36.34 s | −1.9% |
| Worker CPU time per solve | 131.93 ms | 110.52 ms | −16.2% |
| Peak summed working sets | 5.35 GiB | 4.76 GiB | −11.1% |
| Peak private commit | 13.44 GiB | 12.13 GiB | −9.7% |
| Peak dedicated VRAM | 2,676 MiB | 1,948 MiB | −27.2% |
| Compute engine active | 62.7% | 71.4% | +8.7 points |

CPU includes user and kernel time across child processes. Memory figures are sampled peaks summed across those processes, measured about four times a second. Working sets can count shared pages more than once. Private commit includes allocations outside resident RAM. Dedicated VRAM uses the Windows GPU Process Memory counters. Compute engine activity uses the GPU Engine counters and does not measure shader occupancy.

A final pair of runs used the automatic setting after the batch shape checks and cancellation checkpoint were in place. Both selected six leases. The refactor ran first. Throughput was 80.35 solves/s versus 72.50 for the original, and queue time was 29.84 s versus 33.58 s. Worker CPU time was 109.01 versus 121.82 ms per solve. Peak working sets were 4,870 versus 5,507 MiB and VRAM was 1,948 versus 2,676 MiB. This separate check is excluded from the three-run medians.

### Choosing a smaller pool

Two additional runs used the same worker budget. Four leases reached 56.63 solves/s with 1,299 MiB of VRAM and 9.18 GiB of private commit. Five reached 74.34 solves/s with 1,624 MiB of VRAM and 10.66 GiB of private commit. Those are single observations. Set `GpuLeases = 5` under `[IterationEngine]` to trade some throughput for a smaller footprint, or leave the default at zero for automatic sizing.

### What changed

- Base and Pincer scans now read their input arrays directly. Vertex initialization shares the reset pass. The 32-solve profile fell from 1,458 to 1,257 Taichi launches. Base evaluation dispatches only the compacted representatives and search entries.
- All 4,186 possible FT/FF combo IDs fit in signed 16 bits. Keeping indices at that width through upload reduced the average serialized search input from 4.28 MB to 2.33 MB. Offsets and counts remain 32-bit.
- Clients replay the returned Force Greats surface using three timing arrays. Only a replay rejection that needs a new surface causes a client to decode the full scoring bundle.
- The Force Greats scorer previously reserved two 16 MiB work arrays in every process. Each lane now retains one winner, with 3 MiB of lane storage and 96 KiB for seeds. The batch has a fixed memory bound and needs no queue-overflow retries. The host writes each batch into its final output slice. The measured VRAM savings include the driver's allocation behavior and exceed the sum of the removed field sizes.

Across the three optimized runs, at least one executor call was in progress for about 99.5% or more of the steady interval. Calls include transfers, driver work and waits. The largest measured shares of total search time were seed and polish (about 19%), Pincer scans (16%) and standalone Force Greats scoring (12%). The measurements leave room to improve dispatch and synchronization within a search. They provide little evidence of a long wait for CPU clients to supply the next song.

### Correctness and code size

Each measured queue matched all 2,657 reference rows after removing timestamps and normalizing the order in which songs finished. The comparison preserves tied rankings within songs. The independent check matched all 10,562 outputs and the frozen cache versions. SQLite integrity and foreign-key checks passed for the single-worker, parallel, profile and service databases.

Runtime Python fell from 32,311 to 32,202 lines, including comments and blanks. Tests grew by 51 lines. The suite passed 1,227 tests across eight groups, including a rerun of the group that caught the missing documentation heading. The two skipped tests need a historical Decoy loadout and macOS VM counters. Ruff, Pyright and the Git whitespace check passed.
