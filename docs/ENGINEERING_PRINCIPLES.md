# Engineering Principles

This document defines the repository's durable engineering doctrine.
Use it when changing behavior, refactoring APIs, or updating contributor guidance.

## Engineering workflow

- `tools/dev` and CI are enforcement harnesses.
- Verification tools (`tools/verify`) and test suites (`tests`) are evaluation harnesses.

## Repository knowledge

- Keep repository knowledge as the system of record. If a decision matters
  after this session, put it in maintained documentation, an issue, a test, or
  a maintained tool.
- Prefer concise, scoped references over large monolithic instruction files.
- Make high-risk contracts mechanically checkable when the invariant is stable enough to encode.
- Capture repeated review feedback as durable guidance or executable checks so the correction compounds.

## Repository automation

- Repeated engineering workflows should live in maintained docs or ordinary repo tools under `tools/dev`, `tools/db`,
  or `tools/verify`.
- Keep repository automation easy to run from a shell, CI, or pull-request review.

## Root-cause-first fixes

- Do not stop at symptom masking.
- Before editing code, identify:
  - the failing scenario
  - the root cause
  - the invariant or contract that was violated
- A fix is not complete until it:
  - changes the owning layer instead of papering over the symptom downstream
  - adds the narrowest regression test, verifier, or replay that would have caught the defect
  - updates maintained documentation when behavior or policy changed
- Temporary mitigations are allowed only when they are narrow, explicitly
  labeled, and tracked in a public issue with an owner and removal condition.

## Ownership and API boundaries

- Prefer one authoritative owner per concern.
- Keep config and env parsing centralized in `gear_optimizer/settings.py` and `gear_optimizer/core/`.
- Keep persistence, schema, and SQL ownership in `gear_optimizer/store/`.
- Keep orchestration in app and pipeline layers rather than scattering control flow across helpers.
- Keep scoring math in `gear_optimizer/solver/` and Taichi/Vulkan execution in `gear_optimizer/gpu/`.
- Keep docs and decision history in `docs/`.
- Do not duplicate env parsing, scoring constants, persistence rules, or reporting semantics across layers just to make a local patch easier.
- If multiple callers need the same behavior, extract or route to the owner instead of cloning logic.

## Refactoring standards

- Refactor toward clearer ownership, smaller modules, and one-way dependencies.
- Preserve public behavior unless the change is intentionally behavior-affecting and documented.
- Remove stale names, duplicate wrappers, and obsolete compatibility layers when the real owner is known.
- Centralize contracts, not just helper functions. Shared logic should live with the layer that owns the contract.
- Treat optimization by deletion/trimming as high risk when a payload crosses stage boundaries. Before shrinking Base/FG/persistence candidate state, name every downstream consumer and prove both the execution funnel and the retained DB frontier still satisfy their separate contracts.
- When selecting bounded Base/FG/persistence frontiers, dedupe by the relevant canonical identity before applying top-K cutoffs. A wider host download cannot recover unique candidates discarded by an earlier raw-row cutoff.
- Do not trade search completeness for a candidate cap, heuristic pool restriction or unsafe score bound. A bounded workspace must stream all unresolved work.
- Treat dual cuts, timing dominance, memo floors and FG replay refill as correctness boundaries. Compare small cases against exhaustive enumeration and GPU scores against the reference.
- Keep docs and tests aligned with meaningful behavior or policy changes.

## Definition of done for behavior work

- Reproduce or explain the failing behavior.
- Name the violated invariant or contract.
- Apply the smallest root-cause change in the owning layer.
- Add the narrowest meaningful regression proof.
- Run the narrowest verification that proves the fix.
- Update the relevant maintained reference in `docs/` when a change affects behavior, policy, or engineering guidance.

## Quick review checklist

- Is this change at the owning layer?
- Did it remove duplication instead of spreading it?
- Does it preserve the GPU-only policy and the exact Base and eligible FG product contract?
- Is there a targeted regression test, verifier, or replay?
- If a mitigation remains temporary, is that called out explicitly and tracked?
