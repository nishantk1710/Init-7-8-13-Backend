# I07 Recommendations, Approval Workflow & SAP Adoption (Phase 7)

Converts Phase 3–6 outputs into governed, explainable recommendations and
manages their lifecycle through human approval to manual SAP execution.

```
Phase 3 Feature Store
       ↓
Phase 4 Forecasting
       ↓
Phase 5 Inventory Calculations
       ↓
Phase 6 OAR Similarity
       ↓
PHASE 7: Recommendation
       ↓
Explanation + calculation trace
       ↓
OAR conversion eligibility (where applicable)
       ↓
Human approval (4-step chain)
       ↓
Approval ledger
       ↓
MANUAL VZI SAP TRANSACTION  ← outside this system
       ↓
Read-only SAP adoption evidence
       ↓
ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED / UNKNOWN
```

> **AI recommends. Humans approve. SAP is updated manually. I07 does not
> automatically update SAP in Phase 7.** After final human approval, the
> approved change is executed manually in SAP using the standard VZI process.
> I07 only records execution evidence and/or reads SAP state for adoption
> reconciliation.

## Architecture

| Module | Responsibility |
| --- | --- |
| `repository.py` | bulk reads of the latest Phase 3/4/5/6 runs |
| `builder.py` | assembles one recommendation per material-plant — never recalculates a formula |
| `explanation.py` | deterministic reasons, calculation trace, expected impact (no LLM) |
| `conversion.py` | OAR → Min-Max trigger evaluation |
| `workflow.py` | the four-step approval state machine (pure functions) |
| `ledger.py` | applies workflow actions, writes the immutable audit trail |
| `execution.py` | manual SAP execution evidence capture — never a SAP call |
| `adoption.py` | read-only SAP state reconciliation, through an interface |
| `service.py` | batch recommendation generation |

Every module reuses Phase 1's `Recommendation` contract, `PolicyDocument`,
`ConversionTriggerPolicy` and `AdoptionPolicy` rather than duplicating them —
Phase 1 had already anticipated the unresolved criticality-tier and I13-ledger
gaps this phase runs into.

## Recommendation lifecycle

`LifecycleStatus` is the backend's own state machine — deliberately separate
from the existing `RecommendationStatus` enum, which mirrors the frontend's
six-value vocabulary and has no way to say "awaiting manual SAP execution"
without inventing a new UI-facing meaning. `to_recommendation_status()` is the
one place that projects the richer internal state down to that vocabulary.

```
NOT_EVALUABLE          a mandatory upstream input is missing or blocked
READY_FOR_REVIEW       every mandatory input for this path computed
PENDING_APPROVAL       submitted, awaiting one specific role
APPROVED / REJECTED / SENT_BACK / ADJUSTED
SAP_EXECUTION_PENDING  final approval reached — I07 stops here
SAP_EXECUTED           execution evidence recorded (not proof of adoption)
ADOPTED / PARTIALLY_ADOPTED / NOT_ADOPTED
```

A recommendation is **never** promoted to `READY_FOR_REVIEW` unless its own
path's mandatory inputs actually computed. A blocked calculation stays
`NOT_EVALUABLE`; there is no approval of an incomplete recommendation.

## Which path a material takes: MRP type (2026-10-19)

The path is decided by **MRP type** (Stage 1's `oar_scope`), not by history:

| MRP type | History | Path |
| --- | --- | --- |
| ND / PD / blank (OAR) | any, SMOOTH included | **OAR**: similar materials' current SAP values; not forecast |
| VB / other | enough | **Normal**: own forecast -> safety stock / ROP / max |
| VB / other | too little | **Normal**, `NOT_EVALUABLE` (`NOT_EVALUABLE_NO_HISTORY`) -- no similar-materials fallback |
| VB / other | SMOOTH | no recommendation (SAP's values stand) |

So `is_oar` on a recommendation means "ordered on demand", and the OAR / Stock
item filters, counts and approval route follow MRP type. Before this, history
decided the path: an ND/PD material with history was forecast, and a VB
cold-start one was sized from similar materials. Measured on the 2026-10-18
extract: 14,263 OAR material-plants (76%), of which 3,925 moved off forecasting;
2,394 VB/other cold-start lost their similar-materials estimate.

## Normal path

Non-OAR (VB / other) material-plants. `READY_FOR_REVIEW` when
Phase 5's `safety_stock_status` and `rop_status` are each either `SUCCESS`
(I07's own SES/Auto-ARIMA-derived calculation) or, since the 2026-09-22 I11
baseline decision below, `SUCCESS_FROM_CURRENT_SAP_VALUE` (I11's current MARC
value, for SMOOTH/ERRATIC materials that have one) — the two are equally
reviewable, and `builder.py` treats them identically for gating purposes
while keeping `safety_stock_method`/`max_stock_strategy` on the persisted row
as the record of which one actually produced the value. Without either, a
normal recommendation is `NOT_EVALUABLE`, which remains the outcome for every
SMOOTH/ERRATIC material-plant with no current MARC value and an unsigned
service-level matrix, and for every LUMPY/INTERMITTENT material-plant (this
override never applies there).

### I11 baseline override (2026-09-22)

For SMOOTH/ERRATIC demand only, per field: I11's current SAP-configured
safety-stock/ROP/max-stock value wins over I07's own calculation whenever one
exists, deliberately extending the 2026-09-21 decision that had confined
"I11 baseline" to the quarterly reporting comparison
(`reporting/baseline_comparison.py`) into the actual recommendation
calculation. Full formula-level detail, including why circuit/current-MARC
was chosen over a literal I11 system read (none is staged anywhere), lives in
`docs/i07_inventory_calculations.md`'s "I11 baseline override" section —
this file only records the consequence for recommendation gating.

## OAR path

**Max floor (2026-10-19).** An OAR recommendation's Max is the similarity-weighted Max, raised to ROP +
safety stock when it is below that (`oar-similarity-6`; see `docs/i07_oar_similarity.md`). The
recommendation's `calculation_trace` lists `max_stock_weighted`, `max_stock_floor`, `max_stock_final`,
`max_stock_floor_applied` and `max_stock_floor_reason`, so the original estimate and the adjusted one can
be told apart. Rows built from an OAR run stored before this carry no such entries.


Every OAR material-plant (MRP type ND / PD / blank), whatever its history. Phase 6's
similarity result is consumed as-is — nothing here recomputes similarity.

**Similarity availability and recommendation reviewability are different
facts, and only the second may produce `READY_FOR_REVIEW`.** An earlier
version of this builder granted `READY_FOR_REVIEW` whenever Phase 6 found
neighbours, reasoning that the neighbour list and scores were real evidence
for a human to review regardless of whether Phase 5 could weight them into a
number. That conflated *"there is something to look at"* with *"there is a
value to approve"* — the workflow's own rule is that a recommendation must
carry all mandatory inputs for **its own path**, and for the OAR path that
mandatory input is the weighted estimate, not merely the neighbours behind it.
The rule is now:

```
OAR similarity:          AVAILABLE / NOT_AVAILABLE
OAR neighbours:          oar_neighbour_count, oar_best_similarity, confidence
OAR inventory estimate:  Phase 6's own EstimateStatus, carried through unchanged
Recommendation status:   READY_FOR_REVIEW  only when the estimate is SUCCESS
                          NOT_EVALUABLE     otherwise, with blocking_reason
                                            = "SERVICE_LEVEL_UNSET" when that
                                              is specifically why
```

The similarity result is **never discarded** when the recommendation itself
is blocked: `oar_similarity_status`, `oar_neighbour_count`, `oar_best_similarity`
and `confidence` are populated on every OAR recommendation that had eligible
candidates, whether or not the estimate could be computed. Only the
recommended SS/ROP/Max fields and the overall `status` are gated on the
estimate actually succeeding.

**Today: 741 of 44,938 have `oar_similarity_status = AVAILABLE`** (real
neighbours, real scores) **and all 741 are `NOT_EVALUABLE`** with
`blocking_reason = SERVICE_LEVEL_UNSET`, because zero neighbours have a
successful Phase 5 calculation to lend from (Phase 5's own blocker, inherited
unchanged). The remaining 44,197 have `oar_similarity_status = NOT_AVAILABLE`
(`NO_ELIGIBLE_NEIGHBORS`). **Zero OAR recommendations are `READY_FOR_REVIEW`**
on the current configuration — this is the correct state, not a regression:
no neighbour anywhere in the catalogue currently has a value to lend.

## OAR → Min-Max conversion

Separate from OAR identification. The rule in force (formula version
`i07-recommendation-5`, rule change of 2026-10-19):

```
ConversionEligible = OarMaterialPlant                 -- Stage 1: MARC.DISMM in {ND, PD} AND MARC.MMSTA blank
                 AND NOT Obsolete                     -- OBSOLETE is never eligible
                 AND ConsumptionCount12M > 4          -- 5 or more net issue transactions
                 AND Criticality in {CRITICAL, IMPACT, INSURANCE}
```

**Both conditions are needed (rule change of 2026-12-22).** It was an OR from 2026-10-19 (usage alone, or a qualifying criticality alone), and
an AND before that (`i07-recommendation-4`, which produced zero eligible OAR materials on the October extract); the usage window is now 12 months.
The OAR scope also needs the plant material status (`MARC.MMSTA`) blank, as well as the MRP type. OAR rows carry an `a` after the base formula version
(`i07-recommendation-8a`) so a row stored under the old rules is never reused; stock-item rows are untouched.

**Every Stage 1 OAR material-plant is evaluated, on both paths.** History
decides the recommendation path (cold-start/OAR estimate vs standard ROP/Max);
MRP type decides OAR. Frequently used ND/PD parts have history, so they are on
the standard path -- and they are the most likely conversion candidates. The
builder (`builder.conversion_for`) reads Stage 1's stored verdict
(`i7_material_feature.oar_scope`) for both paths. `OUT_OF_SCOPE` gets **no**
decision at all (`conversion = None`); `UNKNOWN` or a missing scope is
`UNKNOWN`. The DISMM rule itself is not re-derived here.

**What is counted**: `consumption_count_12m` — MSEG issue transactions
(201/261) minus reversals (202/262), trailing 12 months (6 from 2026-10-22 to 2026-11-09; the column keeps its historical name). Not
`non_zero_periods`.

**Criticality**: `ConversionTriggerPolicy.criticality_trigger_tiers =
("CRITICAL", "IMPACT", "INSURANCE")` and `excluded_criticality_tiers =
("OBSOLETE",)`, set in `current_conversion_trigger_policy()`. An excluded tier
can never also qualify (validator), and an unrecognised tier name is refused
at load.

**Three-valued logic.** A gate (scope, OBSOLETE) that definitely fails makes
the verdict `NOT_ELIGIBLE`, as does either condition definitely failing (usage too low, or a criticality that does not qualify) whatever the
other says. Both must definitely hold for `ELIGIBLE`. Otherwise -- missing count, missing or unrecognised criticality, unresolved tier set, unknown
scope, with neither condition failing -- the verdict is `UNKNOWN`. `conversion_trigger` is `CONSUMPTION_AND_CRITICALITY` when eligible, `NONE` when not
eligible and `UNKNOWN` when undetermined (`CONSUMPTION_FREQUENCY` and `PRODUCTION_IMPACT` stay in the enum for rows stored under the OR rule).

**Approval route is unchanged**: a standard-path recommendation that is also
conversion-eligible still follows the ROP/Max route by criticality
(`routing.route_for` keys on `is_oar`, the path). Whether conversion should
take the SOP 3.1.1 chain on that path is an open business question.

**The I13 HOD trigger is removed**, not merely disabled. The
`i13_hod_approved` column and API field remain for older rows and are `NULL`
on new ones.

## Explanation

No LLM. Every `RecommendationFactor` is built from a value the builder
actually received — there is no path from "nothing computed" to a sentence
claiming savings, reduction or improved service. `expected_impact()` computes
conservative current-vs-recommended deltas and reports
`NOT_EVALUABLE_COST_DATA_UNAVAILABLE` for any monetary figure, since no
holding rate exists in any I07 document or seeded table.

### Example — blocked, normal path

```
material 1000000009, LUMPY, SBA baseline, PLANNED_FALLBACK lead time (1 PO)
blocking_reason: the Criticality x Circuit service-level matrix must be
  supplied and signed by Vedanta (Solution Design, Rule 1); recommendations
  are blocked until then
factors:
  Demand pattern: Demand class is LUMPY.
  Forecasting model: SBA was selected as the baseline model.
  Lead time: PLANNED_FALLBACK, 1 PO(s)
  Blocked: Recommendation is blocked because the service-level policy is not configured.
trace: blocked_status=NOT_EVALUABLE_SERVICE_LEVEL_UNSET; reason=<as above>
```

### Example — OAR, similarity found, estimate blocked

```
material 4000002724, 4 eligible candidates, 4 neighbours, best similarity 0.2184
confidence: LOW, conversion: UNKNOWN
trace: candidates_considered=471; eligible_candidates=4; neighbour_count=4;
  best_similarity=0.218425; estimate_status=NOT_EVALUABLE_SERVICE_LEVEL_UNSET
```

## Approval workflow

The existing four-step chain, exactly:

```
End User → Engineering Manager → Commercial Manager → Warehouse Supervisor
    → SAP_EXECUTION_PENDING
```

Implemented as pure functions over an explicit `WorkflowState`
(`workflow.py`), so every rule is checked without a database: the correct
role can act, the wrong one cannot, stages cannot be skipped. `REJECT`,
`SEND_BACK` and `ADJUST` require a non-empty comment; `APPROVE` alone may
proceed silently. `ADJUST` carries the new reorder point, safety stock and
maximum (`new_rop` / `new_safety_stock` / `new_max_stock`; whole numbers,
safety stock <= ROP <= max, at least one changed). It keeps the replaced values
as a `RecommendationVersion` snapshot, puts the new ones in `recommended_*`
(so SAP adoption is checked against them), puts old -> new in the ledger
comment, increments the adjustment counter and moves the recommendation to the
next role. The last role in a route cannot adjust. `SEND_BACK` returns to the immediately preceding role,
not to the start.

**Final `APPROVE` at Warehouse Supervisor produces `SAP_EXECUTION_PENDING`
and stops.** There is no code path from any workflow action to a SAP call —
verified by an AST-based test that no networking module is imported anywhere
in the package.

## Approval ledger

`ApprovalLedgerEntry` — one immutable row per action: recommendation id and
version, actor, role, action, previous/new status, comment, timestamp.
Written by `ledger.py` in the same call that applies the state transition, so
the two can never disagree about what happened. Rows are never updated or
deleted; a recommendation's own `status` moves on, its ledger history does
not — verified against a real database by approving a recommendation through
all four steps and confirming five ledger rows (one SUBMIT + four APPROVE)
survive intact.

## Manual SAP execution boundary

`execution.py` records what a human reports about a manual SAP transaction —
approved value snapshot, executed-by, timestamp, SAP reference, status
(`PENDING` / `EXECUTED` / `FAILED` / `NOT_CONFIRMED`), free-text evidence.
Only a recommendation at `SAP_EXECUTION_PENDING` may receive evidence.
`EXECUTED` moves the recommendation to `SAP_EXECUTED`; every other status
leaves it at `SAP_EXECUTION_PENDING`. **The module has no HTTP client and
imports no networking library** — actual VZI manual execution occurs
entirely outside this system.

## SAP adoption / reconciliation

Read-only, through a `SapStateProvider` interface. **No implementation
exists today** — Phase 2's staging layer never materialised CDHDR/CDPOS, so
`NoSapStateAvailable` is the only provider, and every reconciliation reports
`UNKNOWN`. This is deliberate: querying `raw_cdhdr`/`raw_cdpos` directly from
this package would silently reintroduce the SAP-table coupling the adapter
architecture exists to prevent.

*Superseded:* adoption is now decided from SAP's current MARC values, not from change documents. The rules are in
`app/initiatives/i7/adoption_tracking/evaluate.py`. In short, for reorder point and max stock (safety stock is not
part of it):

* **Adopted**: SAP holds the approved value.
* **Partially adopted** (directional, with no tolerance band): SAP's value moved from what it held at generation in
  the direction recommended, but is not the approved value. For example:
  * an increase from 5 to 10 that SAP sets to 6;
  * a decrease from 10 to 5 that SAP sets to 8;
  * an increase past the target, such as to 12.
* **Not adopted**: SAP did not move, or moved the other way.

OAR to Stock item also needs a Min-Max MRP type. Stock item to OAR is decided on the MRP type alone.

`ADOPTED` / `PARTIALLY_ADOPTED` / `NOT_ADOPTED` / `UNKNOWN` (no evidence exists at
all). **Unchanged is never conflated with proven unchanged** — with no
baseline, the question cannot be answered either way, so `UNKNOWN` is
returned rather than asserting `NOT_ADOPTED`.

## Versioning and idempotency

A recommendation row is identified by `(material, plant, feature_run_id,
forecast_run_id, inventory_run_id, oar_run_id, policy_id, policy_version,
formula_version)` under a unique constraint. Regenerating with unchanged
upstream inputs reuses the existing row; any upstream run or policy version
changing produces a new one. `recommendation_id` (e.g.
`REC-STD-1000000009-1300`) is a stable, human-readable label for "the
recommendation for this material-plant" — deliberately **not** a
database-unique key, since a legitimate regeneration under new run ids must
be able to coexist with the row it supersedes rather than raise a
uniqueness violation.

`formula_version` is bumped (`i07-recommendation-1` → `-2`) whenever the
assembly logic itself changes — as it did for the READY_FOR_REVIEW
correction above — precisely so a logic fix forces regeneration under a new
identity rather than being silently absorbed by the "unchanged inputs, reuse
the row" idempotency path. Rows written under a superseded formula version
represent recommendations produced under logic later found incorrect and are
not retained.

## Policy gates, preserved from earlier phases

Nothing here resolves an unsigned policy. Every one of these still blocks
exactly as Phases 1–6 left it: the service-level matrix, the Max Stock
strategy, the OAR rule confirmation and roll-up, the conversion
criticality-tier set, the I13 HOD ledger, the obsolescence trigger, the
lead-time ownership question. `Max Stock = 2 × ROP` does not exist anywhere
in this package — checked by a dedicated test.

**One exception, by deliberate 2026-09-22 product decision, not a resolution
of the policy itself:** for SMOOTH/ERRATIC material-plants that have a
current MARC safety-stock/ROP/max-stock value, that value is used as the
recommendation regardless of whether the service-level matrix or Max Stock
strategy is signed — see "I11 baseline override" above. The service-level
matrix and Max Stock strategy remain exactly as unsigned as before; this
does not sign either policy, it routes around the gate for the one case
where I11's own SAP-native value already stands in for it, per the FRS's
description of I11 as the baseline for "regular-pattern materials." A
SMOOTH/ERRATIC material-plant with no current MARC value is still blocked by
these same unsigned policies exactly as it always was.

## Current development-data results

The counts below predate the 2026-09-22 I11 baseline override and describe
the state before it: with no signed service-level matrix and no I11 baseline
override, every normal-path and OAR-path recommendation was `NOT_EVALUABLE`.

| Path | Status | Count | Why |
| --- | --- | --- | --- |
| Normal | NOT_EVALUABLE | 471 | service-level matrix unsigned |
| OAR, similarity AVAILABLE | NOT_EVALUABLE | 741 | estimate blocked (`SERVICE_LEVEL_UNSET`) |
| OAR, similarity NOT_AVAILABLE | NOT_EVALUABLE | 44,197 | `NO_ELIGIBLE_NEIGHBORS` |

**Since the I11 baseline override, this table is no longer exhaustive for the
normal path.** Any SMOOTH/ERRATIC material-plant with a current MARC
safety-stock/ROP value now reaches `READY_FOR_REVIEW` via
`SUCCESS_FROM_CURRENT_SAP_VALUE`, regardless of the service-level matrix's
sign-off state. The exact count depends on how many material-plants in the
currently-live feature/staging generation actually carry a current MARC
value and varies run to run; it is not restated here as a fixed number to
avoid this document going stale the next time staging data changes. Query
`i7_recommendation` for `safety_stock_method = 'current_sap_value'` /
`max_stock_strategy = 'current_sap_value'` against the current run for the
live figure.

Conversion eligibility: **44,938 UNKNOWN** (criticality tiers unresolved, no
I13 ledger). SAP adoption: not yet exercised against real evidence — no
provider exists.

## Testing

Workflow, conversion, adoption and explanation are pure-function unit tests
(no database). The generation service, ledger immutability and execution
evidence are checked against the real extract. Boundary tests assert, by AST
inspection rather than substring search (which trips on legitimate prose in
docstrings): no raw SAP table reference, no `EXTWG`, no hardcoded service
level, no `2 × ROP`, no networking import in `execution.py` or `workflow.py`.
