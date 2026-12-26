# RoBeats Calculator Engine

## Scoring evidence

Going forward, scoring correctness should follow this hierarchy.

1. Verified in-game observations.
2. Decompiled game source and validated reference implementations.
3. Independent mathematical oracles.
4. Production implementation and regression tests.

Match chart revision, game build, mode, notes, gear, gems, buffs and input timing before comparing scores. If evidence conflicts, reproduce the discrepancy and identify the first differing event. Record the source function or observation beside the corrected test. Ask the owner about unresolved choices. A passing suite or byte match alone establishes consistency.

- Use the local ReplicatedStorage dump. Start with GearStats for curves and colors, SPUtil for judgments, GameLocal and TrackSystem for inputs, and PlayerScore and ServerPlayerNoteSequenceInfo for event order. Keep proprietary dumps and credentials local. Identify missing or ambiguous decompilation explicitly.
- Distinguish an ideal schedule from client input sampled each frame. Use the direct score oracle for points and frame replay for timing and note membership. For Force Greats or timing-model changes, get owner authorization and check relevant frame phases, including boundaries. Never append a frame to Fever duration.
- Keep the verified Fever Fill formula unchanged unless the owner explicitly requests a change.

## Changes and tests

Reproduce the bug first, then fix its producer. Exercise public behavior with a small counterexample and a neighboring control. Derive expected results independently of the production path under test. Keep raw game observations separate from synthetic fixtures. Test ranking, coverage, legality and scores. Pin internal calls or batch counts only if the count itself is a required contract.

Keep one production implementation and delete superseded paths. Limit functions to 150 lines, kernels to 300 lines and interfaces to eight parameters. Split by responsibility. Avoid chart-specific switches, hidden fallback values and arbitrary search cutoffs.

Run focused pytest cases before broader checks. Use isolated database, data and frontier-cache locations. Run heavy suites sequentially. Compare with a pinned build using `tools/verify/gate.py`. Explain each intentional output difference. Before changing a cache fingerprint, prove predecessor compatibility byte for byte and isolate incompatible keys. Never reuse incompatible entries or trigger an accidental catalog-wide purge.

## Performance and release

- For optimization, derive time and space costs in actual input sizes. Measure interleaved single-thread CPU on identical cases, report regressions and update `COMPLEXITY.md` in the workspace rewrite notes. Aim for a net reduction and report production lines added and removed.
- For search-quality claims use the seeded anti-cheat benchmark, tune on development cases only and confirm on untouched held-out cases. Include negative results.
- The live service deploys from `origin/main`. Work in a separate checkout and test before pushing. Report local, remote and deployed state separately.
