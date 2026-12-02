# Material Category and Subcategory classification (I07 OAR, shared)

**Status: built, deterministic, and OFF in OAR by default.** The classifier, its persistence and the pipeline stage
exist. The OAR gate that uses them is behind `OAR_CATEGORY_GATE_ENABLED` (default `false`). With it off an OAR run is
exactly what it was: no classification is read, no candidate is filtered, the run key is unchanged.

Nothing here has been validated against a human-reviewed sample, so **no accuracy is claimed**. The taxonomy,
the lexicon and every subcategory axis are PROPOSALS awaiting business approval (see *Decisions still open*).

Classifier version: `rules1/v0.3-draft` (taxonomy `v0.3-draft`, data fingerprint `0d364dba5de2bd54`).

## What it does

For every material, from its description and MTART, the classifier decides a **component Category** (`bearing`,
`valve`, `nut`...), a **Subcategory** where the description names one (`Ball Bearing`, `Solenoid Valve`...), and a
**classification confidence** -- HIGH, MEDIUM or LOW -- that says how far to trust that classification.
It is rule-based: no model, no fuzzy matching, no LLM. The same text always gives the same answer, and the answer
carries its evidence.

| Confidence | Means | Category |
| --- | --- | --- |
| HIGH | one component head, category reliable, subcategory resolved where the category has one, nothing unrecognised or competing | set |
| MEDIUM | category clear, subcategory unknown or in conflict, nothing competes with the category | set |
| LOW | ambiguous, several competing components, an unrecognised content word, a set or kit, no component at all, or not a part | **never set** |

A LOW result has no category -- the classifier does not force one. Where it leans is in `tentative_category`,
for a reviewer; no rule reads it. **Classification confidence is not `OarConfidence`**, which grades an OAR estimate
from neighbour count and similarity.

## How a description is classified

`app/shared/material_classification/` -- `normalise.py`, `taxonomy.py`, `lexicon.py`, `item_class.py`, `engine.py`,
`gate.py`, `store.py`, `version.py`.

1. **Item class** from MTART and the wording (`item_class.py`): ERSA spare component, ZREP repairable, HIBE operating
   supply, ROH raw/mining consumable, ZUSE used, UNBW scrap/waste/non-stock, FERT product, KMAT configurable, HALB
   semi-finished, ZMPX unknown custom. MTART is an *attribute*, never the category. ZREP is not assumed to be a whole
   unit; ROH is not excluded. Classes that are not part names (used, scrap, product, semi-finished, configurable,
   placeholder) are not classified (LOW); `ClassifierOptions.skip_item_classes` makes that configurable.
2. **Normalise**: upper-case; garbled characters removed; multi-word synonyms (`O RING`, `FLOOD LIGHT`); synonyms and
   abbreviations (`ADAPTOR`->`ADAPTER`, `ASSY`->`ASSEMBLY`, `HEX`/`HEXAGONAL`->`HEXAGON`, `BUSH`->`BUSHING`); a table of
   misspellings actually seen; plurals. `BRG` is deliberately NOT expanded (unconfirmed). Any token containing a digit
   is a CODE (part number, size, rating, model) and is never read as a word, so `KIT000562` is not KIT.
3. **Regions**: NAME (the part), APPLICATION (after `FOR`/`F/`: where it is fitted), ACCESSORY (after
   `WITH`/`C/W`/`W/`), TAIL (after `PN:`). Only the NAME region names the part.
4. **Components**: taxonomy terms and phrases, longest first. A machine phrase (`FILTER PRESS`, `BATTERY CHARGER`) is
   context when anything else names a component. A word straight after a dimension (`25MM SHAFT`) is a specification
   when another component exists. A weak term (`ROLLER` in `BEARING ROLLER`) is a qualifier when another exists.
5. **Head**: one distinct category is the head. Several categories is AMBIGUOUS (LOW). There is **no general dominance
   rule** -- an ambiguity is never settled by ranking one noun above another. The one explicit exception: an equipment
   noun, then a maker/model word, then exactly one other component (`PUMP KSB LCC-R O-RING` is an O-ring).
6. **Unrecognised words**: a content word that is not in the taxonomy, a qualifier of the head's category, or one of the
   lexicon's known non-component lists makes the result LOW (before the head: it may be the real noun; after the head:
   it may change what the part is). A gap in the lexicon therefore costs coverage, never correctness.
7. **Subcategory**: the head category's axis values are read from the name phrase, longest phrase first. A generic
   value never conflicts with one of its own kinds; two different values on one axis is a conflict (MEDIUM), not a choice.

## Taxonomy (106 categories, 27 axes) -- PROPOSED

| Family | Categories |
| --- | --- |
| Bearings and drive | Bearing (8 sub), Bearing Housing, Adapter Sleeve, Bushing (1 sub), Clutch, Hub, Spring, Shaft, Gear, Gearbox, Coupling, Pulley, Belt (3 sub), Chain, Sprocket, Idler, Roller |
| Fasteners | Bolt (5 sub), Screw (4 sub), Nut (4 sub), Washer, Stud, Pin, Circlip, Clamp |
| Sealing | Seal (4 sub), O-Ring, Gasket, Packing, Seal Kit |
| Fluid handling | Valve (12 sub), Pump (6 sub), Impeller, Casing, Pipe, Tube, Hose (4 sub), Fitting (6 sub), Elbow, Flange, Nipple (2 sub), Nozzle, Strainer, Accumulator, Cylinder, Piston, Actuator, Compressor, Engine, Fan, Cooler |
| Filtration | Filter (7 sub), Filter Cloth |
| Wear and structure | Liner, Plate, Wear Plate, Bracket, Cover, Housing, Sleeve, Spacer, Shim, Support, Guard, Frame, Hinge, Handle, Steel Section (5 sub) |
| Electrical | Cable (3 sub), Harness, Connector, Gland, Circuit Breaker (3 sub), Fuse, Relay, Contactor, Electrical Contact, Switch (6 sub), Motor (1 sub), Transformer, Drive / Inverter, Battery, Charger, Starter, Terminal, Light (7 sub), Socket / Plug, Alternator, Stator, Ferrule, Joystick, Wiper |
| Instrumentation | Sensor (5 sub), Gauge (3 sub), Transmitter, Flowmeter, Controller, PLC, Card / Module |
| Tools and consumables | Drill Bit (3 sub), Abrasive Wheel, Tool (4 sub), Reagent / Chemical, Lubricant, Sign / Sticker, Tyre |

Bolt, screw and stud are separate categories; so are seal, O-ring, gasket, packing and seal kit. Whole equipment and
its components are separate (pump / impeller / casing). Open granularity decisions are listed below.

### Subcategory axes

An axis is a mutually exclusive attribute of one category. `enforcement` is what the taxonomy PROPOSES; none is
approved. Light's *form* and *technology* are separate axes on purpose: LED and floodlight are never rivals.

| Axis | Label | Proposed enforcement | Values |
| --- | --- | --- | --- |
| `bearing.element` | Bearing element | **hard** | ball, roller, cylindrical_roller (a kind of roller), tapered_roller (a kind of roller), spherical_roller (a kind of roller), needle, thrust, plain |
| `valve.type` | Valve type | **hard** | ball, butterfly, check, gate, knife_gate, globe, pinch, relief, directional, float, dart |
| `valve.actuation` | Valve actuation | **soft** | solenoid, pneumatic, manual |
| `nut.shape` | Nut shape | **hard** | hexagon, square, wing |
| `nut.locking` | Nut locking | **soft** | lock |
| `screw.head` | Screw head type | **hard** | hexagon, socket, countersunk, headless |
| `bolt.type` | Bolt type | **soft** | hexagon, anchor, eye, tee, countersunk |
| `filter.medium` | Filter medium | **hard** | air, oil, fuel, hydraulic, water |
| `filter.form` | Filter form | **soft** | element, cartridge, spin_on, breather |
| `seal.type` | Seal type | **soft** | oil, mechanical, lip, dust |
| `pump.type` | Pump type | **hard** | slurry, hydraulic, dosing, gear, submersible, vacuum |
| `hose.application` | Hose application | **soft** | hydraulic, air, suction, water |
| `nipple.type` | Nipple type | **hard** | grease, pipe |
| `fitting.type` | Fitting type | **soft** | adapter, reducer, tee, union, lateral, stub_end |
| `breaker.type` | Circuit breaker type | **hard** | miniature, moulded_case, earth_leakage |
| `switch.function` | Switch function | **hard** | pressure, limit, level, float, isolator, pushbutton |
| `sensor.measurand` | Sensor measurand | **hard** | proximity, pressure, temperature, level, speed |
| `belt.profile` | Belt profile | **hard** | v_belt, timing, conveyor |
| `light.form` | Lamp form | **hard** | flood, panel, strip, bulkhead, highbay |
| `light.technology` | Lamp technology | **soft** | led, fluorescent, incandescent |
| `drill_bit.type` | Drill bit type | **hard** | twist, masonry, rock |
| `gauge.type` | Gauge type | **soft** | pressure, temperature, level |
| `tool.type` | Tool type | **soft** | wrench, hammer, plier, chisel, punch |
| `steel_section.shape` | Section shape | **hard** | angle, flat, round, channel, beam |
| `motor.type` | Motor type | **soft** | geared |
| `bushing.type` | Bushing type | **soft** | taper_lock |
| `cable.use` | Cable use | **soft** | welding, control, power |

## Persistence and the pipeline

* Table `material_classification` (one row per SAP material number; model `app/models/material_classification.py`,
  migration `e1b7a3c94d20`) and `material_classification_run`. Each row stores category, subcategory, axes,
  confidence, reason, evidence, normalised description, `classifier_version`, a `description_hash`, `classified_at`
  and `review_status` (reserved; nothing writes anything but `UNREVIEWED` yet).
* **Migration status.** Migrations are not run by CI or deploy; they run from `startup.sh` when
  `RUN_MIGRATIONS_ON_STARTUP=true`, or by hand from the App Service SSH console.
  * **Non-production (`sql-vzi-aicom-nonprod-san`): applied on 2026-11-30** by hand (`alembic upgrade head`,
    `d2a6f1c85e37 -> e1b7a3c94d20`); `alembic current` then reported `e1b7a3c94d20 (head)` and both tables were created
    empty. The `classification` stage then ran there as part of a full pipeline run (67,724 materials classified,
    classifier version `rules1/v0.3-draft`).
  * **Production: NOT applied.** Nothing in this document has been run in production.
* Pipeline stage **`classification`**, second, right after `staging` (`app/initiatives/i7/material_classification_stage.py`).
  `store.sync` writes only new materials, materials whose description or MTART hash changed, and rows from an older
  classifier version, and removes rows for materials that no longer exist. A second run changes nothing.
* The stage **never fails the pipeline** (the reverse-conversion convention): a problem is written to its run row and
  logged. A classifier that raises on one material stores that material as LOW / `CLASSIFIER_ERROR`, never a guess.
* A consumer ignores a row whose version is not the current one or whose hash no longer matches the material's
  current description, so a stale classification can never gate anything.
* Reusable outside OAR: `classify_material(...)`, `store.sync`, `store.load_refs`; I08/I13 can read the same table.

## OAR integration

Unchanged and still first: self, criticality, MTART, active status, consumption history. Only then, if
`OAR_CATEGORY_GATE_ENABLED` is on, and before any scoring, a pair is checked as far as the classification confidence
of **both** materials allows. Classification confidence is not `OarConfidence`.

### Confidence-based matching

* **LOW = the existing matching, with no category restriction.** If either material is LOW (or unclassified) the
  pair is not checked at all: no category rejection, no axis rejection. LOW materials are never forced into a
  category, and the existing eligibility, identity, scoring and ranking logic decides as it always did.
* **MEDIUM = category-level matching only.** If both materials have a reliable category and at least one is MEDIUM,
  only the main category is compared: different -> `CATEGORY_MISMATCH`; the same -> the pair continues to scoring.
  Hard axes are never compared when either side is MEDIUM. MEDIUM is never promoted to HIGH.
* **HIGH = category matching plus the approved hard-axis checks.** If both are HIGH: different categories ->
  `CATEGORY_MISMATCH`; the same category -> each **approved** exclusive hard axis on which BOTH materials state a
  value is compared, and a genuine conflict -> `SUBCATEGORY_AXIS_MISMATCH`. A value missing on either side never
  rejects.

| Target | Candidate | Category check | Hard-axis check |
| --- | --- | --- | --- |
| LOW | LOW | No | No |
| LOW | MEDIUM | No | No |
| LOW | HIGH | No | No |
| MEDIUM | LOW | No | No |
| MEDIUM | MEDIUM | Yes | No |
| MEDIUM | HIGH | Yes | No |
| HIGH | LOW | No | No |
| HIGH | MEDIUM | Yes | No |
| HIGH | HIGH | Yes | Yes, approved axes only |

Examples (a hard axis is shown as approved only where stated):

| Target | Candidate | Decision |
| --- | --- | --- |
| Bearing (MEDIUM) | Filter (HIGH) | Rejected: `CATEGORY_MISMATCH` |
| Bearing (MEDIUM) | Bearing (HIGH, tapered roller) | Kept; no axis is compared |
| Ball Bearing (HIGH) | Tapered Roller Bearing (HIGH) | Rejected only if `bearing.element` is approved; otherwise kept |
| Bearing, element not stated (HIGH) | Tapered Roller Bearing (HIGH) | Kept: a missing value never rejects |
| any (LOW) | any | Kept for the existing identity matching and scoring |

### Hard-axis approval

**The taxonomy is the source of truth.** An axis may reject a candidate only if `Axis.status == "approved"` and its
`enforcement == "hard"` in `taxonomy.py`. Approval is therefore versioned with the taxonomy: it is a reviewed edit of
`taxonomy.py`, it changes `fingerprint()` (the pinned-fingerprint test then forces a `TAXONOMY_VERSION` bump), and it
changes every gated run key. **No axis is approved today** (all 27 are `proposed`; a test pins this).

**Configuration only selects.** `OAR_CATEGORY_GATE_HARD_AXES` is a comma list that switches ON some of the approved axes.
It cannot approve one:

| Value | Result |
| --- | --- |
| blank (default) | No hard-axis check. With the gate on, the gate is category-only. |
| an approved hard axis | Enabled. |
| a `proposed` axis | `ValueError` ("not approved ... Axis.status"). |
| a soft axis (even if marked approved) | `ValueError` ("not exclusive hard axes"). |
| an unknown id | `ValueError` ("unknown subcategory axis id(s)"). |

Every problem in the list is reported in one error. With `OAR_CATEGORY_GATE_ENABLED=false` the list is not read at all,
so a stale value cannot break a run with the gate off.

**Where it is checked.** `GateConfig` validates when it is **built** (`__post_init__`), so `GateConfig(...)` constructed
directly cannot skip the check, and `dataclasses.replace` re-validates. `run_oar_similarity` builds the gate from
settings and then calls `ensure_approved()` **before any run row is created or any work is done**, so a config that was
valid when built but whose axes are no longer approved, or whose fields were forced, is still refused. (The list is read
when an OAR run starts, not when the app starts.)

**Previewing a proposal is separate.** `GateConfig.preview()` is the only way to apply unapproved axes, and only to show
their effect in the shadow report (`--hard-axes proposed`). A preview is flagged (`is_preview`), the report is headed
*PREVIEW OF UNAPPROVED AXES*, and `ensure_approved()` refuses it, so it can never take part in generating a
recommendation. Configuration can never produce one. Naming a proposed axis in `--hard-axes` is an error that points at
`proposed`.

**Approving an axis (when the business decides).** Set `status=APPROVED` for that axis in `taxonomy.py`, bump
`TAXONOMY_VERSION`, update `EXPECTED_FINGERPRINT` and `test_no_axis_is_approved_by_this_change`, re-run the shadow
validation, then list the axis in `OAR_CATEGORY_GATE_HARD_AXES`. (Before this policy a blank list meant every proposed
axis, and naming an axis in the list was enough to switch it on.)

### The OAR run key

With the gate off the key is exactly what it was (`oar-similarity-12`, plus `+no-ss` when OAR safety stock is
deactivated). With the gate on it adds `+cat-gate:<12 hex>`, where the hash covers the **classifier/taxonomy version**
(`CLASSIFIER_VERSION`), the **data fingerprint** (`version.fingerprint()`: taxonomy, lexicon and rules) and the
**sorted list of enabled axes**. So a run made with different axes, a different classifier or taxonomy version, or
edited taxonomy data is never reused as another run (the reuse lookup matches `OarRun.algorithm_version` exactly). The
longest key is 17 + 6 + 9 + 1 + 12 = 45 characters, inside the 64 of the column. Before this, the key was only
`+cat-gate`, so changing the axis list and re-running with unchanged inputs would have silently reused the old run.

**One definition.** The table is code in `gate.py`: `CATEGORY_CHECK_CONFIDENCES`, `AXIS_CHECK_CONFIDENCES` and
`checks_for`. The exact path (`decide`) and the vectorised path (`encode`) both read those two constants, so which
confidence takes part in which check cannot differ between them; `tests/i7/test_oar_confidence_matching.py` checks
every cell of the table against both paths from an independent oracle. A rejection is counted as
`CATEGORY_MISMATCH` or `SUBCATEGORY_AXIS_MISMATCH`; a pair that passes gets no reason in the rejection summary
(`gate.explain` names why it passed, for the shadow report only).

One pure rule (`gate.decide`) serves both retrieval paths. The exact path applies it in `oar/category_gate.py` after
`filter_candidates`; the vectorised path integer-codes the same facts onto each donor partition (`retrieval.py`) and
removes gated donors BEFORE the shortlist channels run, so a rejected donor cannot consume a slot. The two report the
same rejection counts and select the same neighbours (`tests/i7/test_oar_category_gate.py`, with mutation checks).
Similarity scoring, ranking and the ROP / Max estimate are unchanged. With the gate on the run key gets the suffix
`+cat-gate`, so a gated run is never reused as an ungated one.

The older `oar/identity.py` vocabulary (22 types) is **left as it is**, as a pair-level backstop. Both only ever reject,
so the stricter wins; `tests/i7/test_oar_identity_taxonomy_consistency.py` pins that they never contradict (if identity
says two types conflict, the taxonomy never puts them in one category) and lists where the taxonomy is stricter
(bolt/screw/stud, seal/gasket/O-ring). Whether to retire or derive the identity vocabulary from the taxonomy is a
decision for after approval.

## Shadow mode -- see the effect before turning anything on

`python -m scripts.oar_category_shadow [--csv blocked.csv]` (needs the database; read-only). It runs the same targets
through the engine twice in memory -- gate off, gate on -- and reports classification coverage, pairs retained and
rejected (by category and by axis), targets that would lose every eligible candidate or the neighbours an estimate
needs, recommendations that would differ, and a sample of the rejected pairs with both descriptions. It writes nothing.
The stored recommendations are unaffected whether or not it is run. **It reports effects, not correctness**: a
reviewer must read the rejected pairs for the *correct* matches the gate removed as well as the wrong ones.

It separates, for the eligible pairs of the sampled targets (`--sample-targets`, default 300; pass the number of
targets for all of them), **why each pair was rejected or passed**:

* rejected: different category (both HIGH or MEDIUM);
* rejected: an approved hard-axis conflict (both HIGH);
* passed: at least one side is LOW or unclassified (nothing was checked);
* passed: same category with a MEDIUM side (no axis compared);
* passed: same category, both HIGH, no approved axis conflicts.

The totals of rejected pairs, targets and estimates still come from the engine over all targets. By default no axis is
applied, because none is approved. `--hard-axes bearing.element,valve.type` applies those axes **once they are approved
in the taxonomy** (naming a proposed one is an error), and `--hard-axes proposed` previews every PROPOSED axis to size
its effect; that report is headed *PREVIEW OF UNAPPROVED AXES* and is not what the real gate does (see *Hard-axis
approval*).

## Enabling and rolling back

1. Run the migration (`alembic upgrade head`, normally via `RUN_MIGRATIONS_ON_STARTUP=true`).
2. Run the pipeline (or `python -m scripts.run_full_pipeline`) so the `classification` stage fills the table.
3. Run `scripts/oar_category_shadow.py`; have the sampled pairs reviewed.
4. Get the decisions below approved. Approve each axis in the taxonomy (see *Hard-axis approval*), then list the ones to
   switch on in `OAR_CATEGORY_GATE_HARD_AXES`. Leave it blank to start with the category check alone, which is all that is
   possible while no axis is approved.
5. Set `OAR_CATEGORY_GATE_ENABLED=true`. **Roll back by setting it to `false`** -- nothing else changes.

## Maintaining the taxonomy

Edit `taxonomy.py` / `lexicon.py` (data), bump `TAXONOMY_VERSION`, update `EXPECTED_FINGERPRINT` in
`tests/test_material_classification.py` (a test fails if you forget). The next pipeline run reclassifies every row from the old
version. Words the classifier could not place are the review queue:

```sql
SELECT unresolved_words, COUNT(*) AS materials FROM material_classification
 WHERE confidence = 'LOW' AND unresolved_words IS NOT NULL GROUP BY unresolved_words ORDER BY materials DESC;
```

Add a word only after the taxonomy owner has said what it is (component, modifier, maker, specification); never on
frequency alone.

## Fastener identity (taxonomy v0.4-draft, rules 2)

Taken 2026-12-02 from the 5,046 fastener-like production descriptions (of 67,970), after the false match
`SCREW HEX HEAD FULL THREAD` -> donor `SCREW FULL THR ROD M20X1000MM`. The fix is in how descriptions are READ, not a
looser or tighter score. Regression set: `tests/test_material_identity_fasteners.py` (real descriptions).

| Decision | Rule | Status |
| --- | --- | --- |
| `F/`, `P/` before a thread word | FULL / PART thread (`SCREW,HEX HEAD(F/THREAD)`). Elsewhere `F/` still means FOR (`STUD F/PLATE PUMP WARMAN`) | applied |
| Threaded rod | `SCREW ... THREADED/THR [HT, E.GALV...] ROD` and `THREADED ROD` are category `threaded_rod`. `ROD` alone decides nothing (grinding, welding, tie, piston rods; rod mills). `FULL THREAD` on a screw is not a rod | applied |
| SET SCREW | an unqualified set screw is hex-head and fully threaded (209 of 267 say HEX; 5 say socket/grub/Allen). Socket, grub or Allen override it. Recorded as *implied* in the evidence | applied |
| Head shape vs drive | `screw.head` (hexagon, countersunk, cheese, pan, button, headless) and `screw.drive` (socket) are separate axes. `CAP` sets neither. A HEX next to a socket drive is the socket (all 24 such production screws are socket screws) | applied; both axes PROPOSED |
| STUD BOLT | a stud | applied |
| Bolt subtypes | U-bolt, Huck, eye, carriage, anchor (`RAWL`) on `bolt.type` | applied; axis SOFT, PROPOSED |
| Technical attributes | diameter, length, grade, material, coating, standard, thread coverage; each KNOWN / MISSING / AMBIGUOUS with evidence; a value cut by the 40-character limit is AMBIGUOUS. Recomputed from the description, not stored | applied; **no rule reads them** |
| Screw vs bolt as a hard category split (decision 3) | unchanged from v0.3: different categories | **pending engineering review** -- no further restriction added |
| Bolt / stud supplied with nuts or washers (decision 7) | identity kept as the *tentative* category, reason `SUPPLIED_WITH_MATING_PARTS`, confidence LOW -- so no rule can act on it | **pending approval** |

On the 5,046 production fastener descriptions: HIGH 1,225 -> 1,568, MEDIUM 909 -> 692, LOW 2,912 -> 2,786; 500 changed;
33 threaded rods identified (31 were LOW, 6 were mis-read as screws).

## Compatibility policy (`compatibility.py`, `compat-1`)

The single definition of whether two materials may be OAR neighbours *as far as what they are goes*. `gate.decide`
(exact path) and `gate.encode` (vectorised path, applied in numpy before the shortlist) both come from it;
`tests/i7/test_oar_compatibility.py` holds the two paths to the same verdict pair by pair.

| Outcome | When | Effect |
| --- | --- | --- |
| `COMPATIBLE` | both identities known, no active rule says they differ | kept |
| `INCOMPATIBLE` | category mismatch (HIGH/MEDIUM), an approved hard axis, or an approved cross-axis rule | removed before scoring |
| `INSUFFICIENT_EVIDENCE` | a side is LOW or unclassified | **kept** -- unknown is never a conflict |

It reads only the classifications: never a description, a shared word, a dimension, a score or an attribute.

| Rule | Kind | Status |
| --- | --- | --- |
| category identity | different reliable categories | active whenever the gate is on (unchanged since v0.3) |
| every taxonomy hard axis | same axis, conflicting values | PROPOSED (taxonomy `Axis.status`) |
| `screw.hex_head_vs_socket_drive` | `screw.head=hexagon` on one side, `screw.drive=socket` on the other | **PROPOSED** -- awaiting engineering review |

A rule is approved by setting its `status` in `compatibility.RULES` (changes the policy fingerprint and therefore the
run key). `GateConfig` refuses an unapproved rule; only `GateConfig.preview()` (shadow report) can apply one. The
shadow script: `--rules proposed` previews them, `--classify-in-memory` classifies with the current classifier
(stored rows from an older version are ignored), `--compare-run N` compares against a stored run read-only.

## Decisions still open (business approval required)

1. **HIBE, UNBW, ZUSE, FERT, HALB, ROH in OAR.** The evidence says UNBW/ZUSE/FERT/HALB/ROH produce no estimate and have no
   donor today, and HIBE produces almost none. The classifier skips the non-part classes by default; whether to
   *exclude* any of them from OAR scope is a scope change that belongs in `app/initiatives/i7/policy/oar.py`, not here.
   ZREP overlap with I08.
2. **Category granularity**: bolt+screw as one headed-fastener category; the fittings split; gauge/thermometer/flowmeter;
   the tool split; the cable family; bearing housing / adapter sleeve.
3. **Low-confidence handling**: the gate lets LOW through (Option 3). Alternatives: no estimate for LOW targets, or flag
   them as lower confidence.
4. **Every subcategory axis**: which are hard, soft or ignored. All are `proposed`; none can reject until the business
   approves it and `Axis.status` is set to `approved` in the taxonomy. Who records the approval, and whether to add
   `approved_by` / `approved_on` fields next to `status`, are open.
5. **Owner and reviewers** of the taxonomy, how disagreements are settled, and the process for new descriptions.
6. Whether to retire or derive the `identity.py` vocabulary from the taxonomy.

## Limitations

* **Coverage is deliberately limited.** On a replay of 53 real production pairs, 57 of 106 descriptions were LOW
  (an unrecognised word, a set, an ambiguity). A LOW material is not gated, so the wrong matches among them remain until
  the lexicon grows through review.
* Truncated descriptions (exactly 40 characters) can lose the noun. A word that was cut makes the result LOW.
* No SAP long text or manufacturer part number exists in production to complete a description.
* The rules were tuned against descriptions from plants 1300 and 1500 but never measured against verified answers.
* Persistence logic is unit-tested on SQLite and the engine in memory. On MSSQL the migration and the `classification`
  stage have run in **non-production only** (see *Persistence and the pipeline*); they have not run in production, and
  the shadow report has not been reviewed by a person yet.
