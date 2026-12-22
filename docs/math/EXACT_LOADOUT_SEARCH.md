# Exact loadout search

The production optimizer solves two discrete ranking problems: Base and eligible
Force Greats (FG). This reference describes the algorithm introduced in
[PR #193](https://github.com/TheBaconactor/RoBeats-Calculator-Engine/pull/193).
For timing reachability and frontier construction, see
[Exact timing-envelope frontier](TIMING_ENVELOPE_EXACT_FRONTIER.md).

## Problem and result contract

A loadout chooses one item in each of six gear slots (or the reserved empty
row where applicable), three distinct eligible Minis, and a legal gem
allocation. Let its raw pre-gem stats be

$$
s=(PP,CM,FM,FT,FF).
$$

The gem allocation $g$ has six nonnegative integer components with
$\sum_i g_i\le90$. The first five stat gains are $(2,2,3,3,3)$; the sixth
gem increases the selected element. Stat gems also increase their
associated element. The scoring curves are indexed by the clamped post-gem
stats in $[0,160]$; raw pre-gem stats are retained where required.

For an effective loadout $x$, define $B(x)$ as its best Base score and $F(x)$
as its best modeled Force Great score, optimizing gems and reachable timing
surfaces independently in each case. The objectives are:

- Base: rank effective loadouts by $B(x)$, retaining up to 51.
- FG: rank by $F(x)$, subject to $F(x)>B(x)$, retaining up to 51 eligible
  results and applying the host replay contract before publication.

Effective identity uses gear names and the multiset of effective Mini
signatures in the song's color context. The eligible gear pool preserves
every gear name; up to three Mini witnesses per effective signature suffice
to represent every three-Mini signature multiset. Equal effective loadouts
are deduplicated before the top-$k$ cutoff. Score ties are retained through
the cutoff as required by the deterministic ranking rules.

## Scoring surfaces

Let $P=2E_p+E_s+p(PP)$, where $E_p,E_s$ are the primary and secondary
elemental contributions and $p$ is the Perfect Points curve. Let $C$ and $M$
be the combo and fever curve values. A reachable timing surface encodes the
head-note mask and body counts. Its unrounded all-Perfect score is

$$
P\Phi(C,M),\qquad \Phi(C,M)=aCM+bC+cM+d.
$$

The coefficients account for the combo ramp and Fever membership. This
continuous expression bounds the integer score from above; final evaluation
floors each note in game operation order. FT/FF choose the reachable surface,
not merely a scalar multiplier.

For a dual-color song the Great base value is

$$
G=\left\lfloor\frac{4E_p}{3}\right\rfloor+
\left\lfloor\frac{2E_s}{3}\right\rfloor+150.
$$

For single-color scoring the implementation uses $G=2E_p+150$.
Great scores are capped by the corresponding Perfect score. With $\Psi(C,M)$
the bilinear contribution of Great-marked notes, the dual-color continuous
relaxation is

$$
P\Phi-(P-G)\Psi
\ \approx\
P(\Phi-\Psi/3)-(2p(PP)/3-150)\Psi.
$$

The approximation illustrates the dual-color algebra, not a replacement
for the integer scorer or a derivation for single-color songs. In the Pincer screening path the effective surface is
$\Phi_e=\Phi-\Psi/3$ and the PP correction uses
$c_{PP}=2p(PP_{\min})/3-150$. A necessary base-point requirement for a positive
effective surface at target score $T$ is expressed as

$$
R=\frac{T+c_{PP}\Psi}{\Phi_e}.
$$

The implementation handles color context, stat boundaries, signed prices,
rounding margins and exact scoring separately. These continuous expressions
alone are not a proof that a finite-precision implementation is sound.

## Base: five-price Lagrangian ceiling

Let $E$ be the weighted elemental contribution of an item or gem,
$\lambda\ge0$ a five-component price vector, and $t$ a required stat target.
Assign each item the linear worth

$$
w_\lambda(i)=E_i+\lambda^\mathsf{T}s_i.
$$

The relaxed maximum $V_\lambda$ is the sum of the fixed contribution, the
largest worth in each gear slot, the three largest distinct Mini worths,
the relaxed gem contribution and the independent PP term
$\max_q[p(q)-\lambda_{PP}q]$ over the admitted PP range.

Maximizing these pieces independently can admit incompatible choices, but
that only makes the relaxation more generous. For feasible post-gem stats
meeting the CM/FM/FT/FF target, weak duality gives the ceiling

$$
P\le V_\lambda-\lambda^\mathsf{T}t.
$$

In this expression the PP coordinate of $t$ is zero: the PP curve has
already been relaxed independently in $V_\lambda$.
For seeding, each price may use its most favorable reachable FT/FF cell
on a surface. The proof keeps one row per Pareto cell so all prices must
hold at the same FT/FF pair. For cells $c$ and dual bounds $B_j(c)$ this
tightens the ceiling from $\min_j \max_c B_j(c)$ to $\max_c \min_j B_j(c)$.
Every feasible choice still has a covering row because prices are nonnegative
and a dominated cell requires at least as much of both timing stats.

For a fixed scoring surface and target score $T$, a necessary condition is
$P\ge T/\Phi$. Therefore, with deficit
$\Delta_\lambda=V_\lambda-W_\lambda$ for a priced candidate or its optimistic
completion (including the relaxed PP contribution and remaining gem worth),
the permitted deficit has the form

$$
\Delta_\lambda^*=V_\lambda-\lambda^\mathsf{T}t-T/\Phi.
$$

A deficit strictly exceeding the permitted deficit excludes that candidate
from the region, subject to the implementation's conservative margins.
For a partially selected loadout, remaining slot maxima and the best
available distinct Minis supply the optimistic completion. This allows
whole subtrees to be excluded before chart scoring.

### Small example

Suppose a toy two-slot pool has a maximum relaxed worth of 220, price
$\lambda_{CM}=2$, and requires $CM=30$. At a surface factor of 2,000 and
cutoff 300,000, the minimum base points are 150 and the required worth is
210. The allowable deficit is 10. Any partial gear choice whose best
completion has worth 205 is impossible in this region, since its deficit
is 15. Surviving combinations still need feasibility checks and exact scores.

## Multiple dual vertices and branch-and-cut

One price vector may give a loose bound in parts of the stat space. The
solver minimizes the dual at selected targets using subgradient steps,
then retains useful vertices. The minimum of valid ceilings is a valid
ceiling:

$$
U(t)=\min_j U_j(t).
$$

A GPU scan partitions the surviving stat grid by the active (tightest) dual
vertex, a generalized Voronoi construction. Additional cuts tighten weak
regions. The solver uses up to 32 vertices and 8-by-8 CM/FM sub-boxes.
Base finishes its cuts before starting a single depth-first traversal.
When the output buffer fills, the GPU scores that batch and the CPU resumes
at the first unwritten leaf. A higher score floor tightens every remaining
piece. FG can also split a region along the stat axes before streaming.

Heuristic seeds and one-swap polishing establish good initial lower bounds.
They affect work performed, not the completeness of the final traversal.

## FG: ten-price Pincer

FG must satisfy two separate conditions: it must reach the current FG
ranking threshold and strictly beat the best Base score of the same
effective loadout. Pincer derives additional necessary constraints from
feasible Base reallocation witnesses:

- Step-Up: reallocating element or PP/element gems to other stats can
  construct a Base score that defeats FG. Such witnesses imply caps
  $g_{\mathrm{element}}\le k_e$ and
  $g_{PP}+g_{\mathrm{element}}\le k_f$.
- Step-Down: reducing gem-funded FT or FF and reallocating the freed gems
  can also produce a dominating Base score. This yields pre-gem lower
  bounds, including the capped-stat residue cases.

The priced space uses post-gem prices $\lambda$ and pre-gem prices $\mu$.
Pre-gem prices apply only to fixed and item contributions, not gems.
The two separately relaxed maxima $V_e(\lambda,\mu,k_e)$ and
$V_f(\lambda,\mu,k_f)$ enforce the respective gem caps. Taking the tighter
bound gives

$$
U=\min(V_e,V_f)-\lambda^\mathsf{T}t-\mu^\mathsf{T}r,
$$

where $t$ is the post-gem target and $r$ the necessary pre-gem lower bound.
The GPU skips signed-price cuts when their assumptions do not hold at
clamped endpoints. If the applicable ceiling is below the FG requirement
$R$, the point cannot attain the current threshold. If Base dominance
excludes it, it cannot qualify regardless of rank.

The Step-Up/Step-Down witness scans need not discover every possible
dominance relation: a missed cut leaves extra work for the complete search.
The Pincer proof obligation is that a cut which *is* applied must be valid.

## Completion and replay

For a region $A$ with a sound score upper bound $U(A)$ and current
$k$-th distinct score $T_k$, exclusion is justified only when

$$
U(A)<T_k.
$$

Every unexcluded region must be exhausted or further partitioned. The
16,384-entry Voronoi surface workspace is a streaming capacity, not a
candidate limit; the 32-vertex and region-split limits likewise affect
strategy, not completeness. The CPU traversal resumes and streams
remaining candidates when further cuts are not useful.

GPU evaluation optimizes gems over retained surfaces. Per-note integer
floors use the GPU fast path only where safe; ambiguous floating-point
cases use software float64 products and floors matching the reference
operation order. Floor-limited results must not poison score memoization.

The host reconstructs and checks FG plans; an unplayable plan can be retried
with the next surface under the configured retry policy. If rejected plans
leave the board short or the last accepted score falls below the
unsearched-score cutoff, the pipeline expands the exact search. The stored
solve contains only the final Base and FG winners, with canonical rescoring
and replay validation.

The mathematical exactness claim is conditional on the admitted item pools,
game rules, supported timing model, valid finite-precision bounds and
completion of the search. It is not a claim about arbitrary player
strategies, omitted Perfect Time window extensions, alternative Team Buff
pools, or unbounded physical replay retries. Worst-case combinatorial work
remains possible.

## Implementation and verification

| Responsibility | Owner |
|---|---|
| Priced space, surface extraction and dual construction | [exact_dual.py](../../gear_optimizer/solver/exact_dual.py) |
| Regional cuts, traversal and top-k search | [exact_bnb.py](../../gear_optimizer/solver/exact_bnb.py) |
| Effective identity and selection | [loadout_selection.py](../../gear_optimizer/solver/loadout_selection.py) |
| GPU Base scans and streaming | [exact_search.py](../../gear_optimizer/gpu/exact_search.py) |
| GPU Pincer witnesses and screening | [kernels.py](../../gear_optimizer/gpu/base_eval_kernels.py) |
| Exact Base and FG gem scoring | [scoring.py](../../gear_optimizer/gpu/scoring.py), [fg_scoring.py](../../gear_optimizer/gpu/fg_scoring.py) |
| Search orchestration, replay and refill | [solve.py](../../gear_optimizer/pipeline/solve.py), [fg.py](../../gear_optimizer/pipeline/fg.py) |

Relevant checks include [CPU exact search](../../tests/test_exact_bnb.py),
[GPU exact search](../../tests/test_gpu_exact_search.py),
[GPU exact scoring](../../tests/test_gpu_exact_score.py),
[loadout selection](../../tests/test_loadout_selection.py) and
[FG pipeline replay](../../tests/test_pipeline_fg.py). Small exhaustive
reference comparisons, GPU/CPU parity and replay verification test different
parts of the exactness contract; benchmark speed alone does not establish it.
