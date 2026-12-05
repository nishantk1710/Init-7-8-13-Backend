# I07 OAR donor similarity engine (`oar-similarity-2`)

How Phase 6 finds donor materials for a cold-start target, what changed in
`oar-similarity-2`, how to configure it, and how to calibrate it. Code lives in
`app/initiatives/i7/oar/`.

## What it does

A cold-start target is a material-plant that Phase 3 routed to `NO_HISTORY` or
`COLD_START`, so it cannot be forecast from its own history. Phase 6 finds the
materials it most resembles. If enough of them qualify, it borrows a
similarity-weighted Safety Stock, ROP and Max Stock from their current SAP
values.

```
target --> hard eligibility gates --> Stage A shortlist --> Stage B exact score
       --> admission (0.60 floor + evidence rule) --> Top-5 --> confidence
       --> estimate (>= 3 qualifying neighbours; every donor has SAP SS+ROP+Max > 0)
```

## Business rules (unchanged unless stated)

| Rule | Value | Where |
|---|---|---|
| Same, known criticality | hard gate | `eligibility.py` |
| Same material type (MTART) when both are known; blank on either side does not block (`oar-similarity-5`, 2026-10-19) | hard gate | `eligibility.material_types_conflict`, mirrored in `retrieval.py` |
| Known active | hard gate | `eligibility.py` |
| Known history >= 12 months | hard gate | `SimilarityPolicy.minimum_neighbour_history_months` |
| Not the target itself | hard gate | `eligibility.py` |
| Admission floor | combined >= **0.60** | `SimilarityPolicy.minimum_similarity` |
| Minimum evidence | **new**, see below | `SimilarityPolicy.minimum_evidence_features`, `identity_evidence_features` |
| Neighbours kept | top **5** (was 10, changed 2026-10-19) | `SimilarityPolicy.maximum_neighbours` |
| Estimate needs | >= **2** qualifying neighbours (was 3, and 5 before that) | `SimilarityPolicy.minimum_neighbours` |
| Donor gate | current SAP SS, ROP **and** Max all > 0; those SAP values are lent (was: Phase 5 SS, ROP and Max all `SUCCESS`) | `repository.load_candidate_population`, `load_inventory_values` |
| Estimate | `sum(s_i * v_i) / sum(s_i)`, rounded up once | `estimate.py` |
| Max floor | `Max = max(weighted Max, ROP + SS)` when all three are present (`oar-similarity-6`, 2026-10-19; approved deviation) | `estimate.apply_max_floor` |
| Component category / subcategory-axis gate | optional hard gate after the rules above and before scoring; **OFF by default** (`OAR_CATEGORY_GATE_ENABLED`); never blocks on a LOW or missing classification | `oar/category_gate.py`, `oar/retrieval.py`; see `docs/i07_material_classification.md` |

A missing criticality, an unknown active status or unknown history is a
rejection, never a pass. The gates are applied before anything is scored.

## Previous vs new retrieval flow

**Before (`oar-similarity-1`).** For every target the code ran
`eligibility.filter_candidates` over the whole donor population, then the exact
`Decimal` score for every eligible donor. That included a pure-Python 384-value
cosine per pair, and per-pair embedding lookups. Work grew with targets × donors.
Every result row was held in memory until one insert at the end.

**Now (`oar-similarity-2`).** Two stages:

1. **Partition.** Donors are split once per run by criticality, keeping only
   those that pass the candidate-side gates (known active, known history >= 12
   months). Rejection counts per target are worked out from counts per
   criticality (`retrieval.PopulationProfile`). They are identical to
   `filter_candidates`, and a test checks that.
2. **Stage A, shortlist.** Every eligible donor in the target's partition gets a
   vectorised pre-score. It uses the same formula as the exact score, the same
   features and the same missing-feature handling, with the evidence rule
   included. Three channels then pick candidates, and the shortlist is their
   union with duplicates removed:
   * **structured**: best by structured + business pre-score (material group,
     unit of measure, manufacturer, price);
   * **semantic**: best by description cosine. This is an exact inner-product
     search over unit-normalised float32 embeddings, one matrix product per
     batch of targets per partition;
   * **fused**: best by the full combined pre-score, among pairs that pass the
     evidence rule.
3. **Stage B, exact.** Only the shortlist gets the exact `Decimal` score, using
   the same `_score_pair` the exhaustive path uses. Ranking, the 0.60 floor,
   Top-10, confidence, the 5-neighbour gate and the estimate then run through
   the same `finalise_target`.

Partitions at or below `I7_OAR_EXHAUSTIVE_BELOW` donors are scored exhaustively.

**Why the shortlist doesn't lose neighbours.** The fused channel ranks by the
same formula as the exact score, so the true Top-10 falls inside its pool
whenever the pool is at least 10 and floating point agrees with `Decimal` at the
six decimals scores are stored to. Ties are broken the way ranking breaks them:
material, then plant, ascending. This is tested directly. Two-stage and
exhaustive produce identical neighbours, scores, confidence and estimates on
seeded random populations, with and without embeddings, under three policies
(`tests/i7/test_oar_retrieval.py`). The benchmark measures the same thing at
scale.

**Why not FAISS, HNSW or a vector database.** A partition holds one criticality
class, with donors in the thousands. An exact flat index over a float32 matrix
is faster to build and query at that size, loses no recall, and adds no
dependency or service. The matrix sits behind `DonorPartition`, so an
approximate index could replace it if a partition ever outgrows matrix products.

## The score

For each dimension available for a pair:

```
S_struct   = 1 - mean(categorical distances over features known on BOTH sides)
             features: material_group (MATKL), equipment_type, base_unit_of_measure (MEINS)
S_text     = clamp(cosine(embed(target), embed(candidate)), 0, 1), rounded to 6 dp
S_business = 1 - mean(distances over manufacturer (MFRNR), price proximity)
             price distance = min(|p_a - p_b| / population price range, 1)

S = sum(W_d * S_d for available d) / sum(W_d for available d)
    W_struct = 0.40, W_text = 0.40, W_business = 0.20   (SimilarityPolicy; was 0.35 / 0.30 / 0.35)
```

All components are in [0, 1].

* **Missing values never match.** A feature counts only when both sides have
  it. Two missing material groups are "not compared", not "the same".
* **A dimension with nothing to compare is excluded and the weights
  renormalise.** It is not scored 0. `score_completeness` records how much of
  the intended weight was computable.
* **No dimension computable** means the score is `None` and the pair is never
  admitted.

### Minimum evidence (new)

Renormalising lets a single weak feature produce 1.0. Two parts that share only
the unit of measure "EA" score 1.0 on that alone, and would outrank genuine
matches. A pair is therefore admitted only if:

* at least `minimum_evidence_features` (default **2**) features were compared,
  and
* at least one of `identity_evidence_features` (default **material_group,
  description**) was compared. These say what a part *is*; unit of measure and
  price only say how it is counted and what it costs.

A refused pair keeps its score for explanation, isn't admitted, and is counted
in `i7_oar_target.low_evidence_candidates`. Setting
`minimum_evidence_features=0` and `identity_evidence_features=()` restores the
old behaviour.

**This is a deliberate change in what can be a neighbour.** It is based on the
rule above, not on measured accuracy. Review it with the business before relying
on it in production.

### Explanations

Every stored neighbour carries `score_explanation`, for example:

```
used=material_group,base_unit_of_measure,unit_price;missing=equipment_type,description,manufacturer;
weights=structured:0.5000,business:0.5000;text=NOT_AVAILABLE_NO_MODEL;evidence=ok
```

The explanation names the features compared, the features that couldn't be
compared, the renormalised weights actually applied, the text status, and the
evidence verdict. With the stored dimension scores, that is enough to recompute
the combined value.

## Circuit

Circuit (Crushing, Milling and so on) has **no trustworthy source** in the SAP
data delivered so far. Since `oar-similarity-2`:

* it is not part of the business score (no bonus, no penalty);
* it is not a ranking tie-break;
* two missing circuits are never read as "the same circuit";
* `same_circuit` on neighbours is always `NULL`.

The field stays on `CandidateAttributes` and in `i7_oar_neighbour` for
compatibility. Re-enabling it needs a real source first, then adding it back to
`BUSINESS_CATEGORICAL_FEATURES` and `SIMILARITY_FEATURES`.

**Not changed: the confidence rule.** `confidence.grade` still requires at least
one same-circuit neighbour for **HIGH**. With no circuit data, HIGH stays out of
reach, as it already was. Changing that changes what HIGH means to its
consumers, so it is left for a business decision.

## Text similarity and embeddings

* Model: `BAAI/bge-base-en-v1.5` through `sentence-transformers` (`oar-similarity-11`; MiniLM is gone), with
  rapidfuzz's `(token_set_ratio + token_sort_ratio) / 2` as the other half of the text score -- see `docs/i07_oar_similarity.md`.
  **The model packages are optional and not in `requirements.txt`** (`requirements-oar-text.txt`: torch,
  sentence-transformers), because they pull in torch; `rapidfuzz` is in `requirements.txt`. Without the model,
  the text dimension reports `NOT_AVAILABLE_NO_MODEL` and scores renormalise over structured and business.
  The model is about 440 MB, downloaded from Hugging Face on first use: set `HF_HOME` to a folder under `/home`
  on App Service so it survives a restart. Vectors are 768 x float32 = 3 KB each.
* **Installing the model on the App Service, once, without reinstalling on every deploy.** The packages are
  about 1.3 GB and tens of thousands of small files. Installed under `/home` (a network share) `import torch`
  took 1m45s, longer than gunicorn's 120 s timeout, so they are kept as one archive in `/home` and
  `startup.sh` unpacks it to `/tmp/oar-text` at container start (about 8 s to import from there). Build the
  archive once from the App Service SSH console:

  ```bash
  cd /home/site/wwwroot    # or the /tmp/<hash> folder that holds app/main.py
  python -m pip freeze > /tmp/constraints.txt          # keeps every shared package at the app's own version
  python -m pip install --target /tmp/oar-text -c /tmp/constraints.txt -r requirements-oar-text.txt
  export HF_HOME=/home/site/hf
  PYTHONPATH=/tmp/oar-text python -c "from app.initiatives.i7.oar.text_similarity import BgeEmbeddingProvider as B; print(B().is_available)"   # True; also downloads the weights
  tar -C /tmp -cf /home/site/oar-text.tar oar-text
  ```

  `startup.sh` then sets `HF_HUB_OFFLINE=1`, so the app loads the weights from `HF_HOME` without calling
  huggingface.co. Every pipeline run (quarterly or manual) loads the model itself before the OAR stage and
  retries a failed load (`I7_OAR_MODEL_LOAD_ATTEMPTS`, `I7_OAR_MODEL_LOAD_RETRY_SECONDS`); nothing is loaded
  by hand. To check it from the SSH console, run with the same environment as the app:
  `PYTHONPATH=/tmp/oar-text HF_HOME=/home/site/hf HF_HUB_OFFLINE=1 python -c "...is_available"`.

  Redo it only if `requirements.txt` changes a package that `torch` / `sentence-transformers` also use. No
  archive means no model and no error: the app runs as before. Removing a similar material never needs the
  model (it recalculates from the stored neighbours, see "Removing a similar material for one target"); only
  an OAR run does, so it must be made where the model exists.
* **One embedding per unique normalised description per model version.** The
  layers are the per-run memory map, then `i7_oar_embedding` in Azure SQL,
  then the model in bounded batches (`I7_OAR_EMBEDDING_BATCH_SIZE`).
* **Cache key** = SHA-256 of (normalised description, model name, model
  version, `PREPROCESSING_VERSION`). A changed description, model or
  normalisation rule produces a new key, so a stale vector is never looked up.
  No manual invalidation is needed.
* **The model is loaded once per process** (module-level cache). A failed load is
  remembered within a run, and retried at the start of the next pipeline run.
* **Housekeeping:** `SqlEmbeddingStore.prune_other_versions(model, version)`
  reclaims rows from other versions. `SqlEmbeddingStore.clear()` is a full
  rebuild; the next run regenerates what it needs.
* Vectors are stored as little-endian float32 bytes (`LargeBinary`), not text.

## Configuration

Retrieval settings only change how much work a run does. Business rules stay in
`SimilarityPolicy`.

| Setting | Default | Meaning |
|---|---|---|
| `I7_OAR_RETRIEVAL_MODE` | `two_stage` | `exhaustive` scores every eligible donor exactly |
| `I7_OAR_STRUCTURED_POOL` | 50 | structured channel size |
| `I7_OAR_SEMANTIC_POOL` | 50 | description channel size |
| `I7_OAR_FUSED_POOL` | 100 | combined channel size (must be >= K) |
| `I7_OAR_EXHAUSTIVE_BELOW` | 200 | partitions this small are scored exhaustively |
| `I7_OAR_TARGET_BATCH_SIZE` | 256 | targets per matrix product |
| `I7_OAR_EMBEDDING_BATCH_SIZE` | 64 | descriptions per model call |
| `I7_OAR_WRITE_BATCH_SIZE` | 2000 | target results inserted per batch |
| `I7_OAR_EMBEDDING_CACHE` | `true` | keep embeddings in `i7_oar_embedding` |

Each run records `retrieval_config`, and it is part of the run reuse key.

## Calibration (threshold and weights)

The 0.60 floor and the 0.35/0.30/0.35 weights are the Solution Design's starting
values. They have **not** been calibrated against reviewed material pairs, and
this work doesn't change them. To calibrate:

1. **Sample targets.** Draw about 50 cold-start targets, stratified by
   criticality and material group.
2. **Build the review list.** For each target, take the engine's top 10 plus a
   few random eligible donors, so reviewers don't only see what the engine
   already liked.
3. **Collect expert judgements.** An inventory or maintenance engineer marks
   each pair: could this part's stocking history stand in for the target's?
   Record the answers in the CSV format in `oar/evaluation.py`.
4. **Measure, then propose.** Score the reviewed pairs, then run
   `evaluation.threshold_sweep` and `evaluation.recommend_threshold` (lowest
   floor meeting a required precision on enough pairs), plus `precision_at_k`
   and `recall_at_k` per configuration.
5. **Apply as a reviewed policy change.** Change `SimilarityPolicy`, bump the
   policy version, and record the measurements with the change. Nothing in the
   code moves the floor automatically.

### Running the review (`scripts/oar_identity_review.py`)

The procedure above, built on `oar/evaluation.py`, with the arms `oar-similarity-10` needs. It compares the
old rule (`identity_validation=False`, weighted mean) with the new one on the same targets.

```
# inside the network, real model installed (requirements-oar-text.txt): ~50 stratified targets
python -m scripts.oar_identity_review sample --targets 50 --out review/ --include <MATERIAL>:<PLANT>
# hand review/review_sheet.csv + review/PROTOCOL.md to the reviewer; keep review/key.csv away from them
# afterwards, anywhere:
python -m scripts.oar_identity_review evaluate --review completed.csv --key review/key.csv --report results.md
```

* Targets are spread over criticality x material group x whether the description names a component type
  and carries a part number; `--include` forces the reported cases, `--focus-group` (default 308175)
  over-samples the broad group the defect was found in.
* Each target's pairs are the old top 5, the new top 5, the best candidates the new identity stage
  **refused** (so a lost genuine match is seen) and a few random eligible donors, in shuffled order, blind.
* `sample` stops without the real model: a review on a stand-in would measure the stand-in.
* `evaluate` reports precision@k and recall@k old against new, the identity stage's false-rejection rate
  (with every genuine match it lost), genuine matches lost to a component-type conflict (a vocabulary
  fault), per-route text-floor sweeps with `recommend_threshold`, and the PROPOSED gates. The gates' defaults
  are for the business to confirm. Nothing is applied automatically.
* A blank or "unsure" answer is left out and counted; it is never read as "no".

## Benchmark

`python -m scripts.benchmark_oar_similarity [--legacy-root <checkout of main>]`
runs a deterministic synthetic catalogue (100,000 materials by default). It
reports:

* embedding generation and the repeat-run hit rate;
* index build time;
* Stage A latency over every target;
* end-to-end latency for structured-only and hybrid retrieval;
* exhaustive timing for both the new and the current production code;
* how often two-stage reproduces the exhaustive Top-10;
* synthetic precision@5 and @10;
* peak memory.

Synthetic precision only shows that the engine uses its signals correctly. It is
**not** a measure of real matching accuracy.

### Results, 2026-10-12

The run used 100,000 synthetic materials: 25,000 donors and 75,000 targets, with
18,964 unique descriptions and 384-dimension stand-in vectors. Hardware was a
Windows 11 laptop with 8 logical CPUs, numpy 2.5.3 and Python 3.14. No real
embedding model was used.

| Measure | Result |
|---|---|
| Eligible-donor partitions | NORMAL 13,382 · IMPACT 3,382 · CRITICAL 2,264 · INSURANCE 1,100 |
| Index build | 0.31 s |
| Embeddings, first run | 18,964 generated (one per unique description) |
| Embeddings, repeat run | **0 generated**, hit rate 1.0 |
| Stage A, all 75,000 targets | 64.7 s (0.86 ms per target), shortlist mean 175, max 200 |
| Two-stage hybrid, end to end | **7.35 ms per target** (2,000-target sample) |
| Two-stage structured-only | 3.71 ms per target |
| Exact scores computed | 1.7% of eligible pairs (hybrid), 1.35% (structured-only) |
| New exhaustive mode | 396 ms per target (40-target sample) |
| **Current production code**, exhaustive | **658 ms per target** (20-target sample) |
| Two-stage Top-10 identical to exhaustive | **40 of 40** targets; recall of exhaustive neighbours 1.0 |
| Peak resident memory | 332 MB (whole 100k catalogue in process) vs 322 MB legacy |

Extrapolated to all 75,000 targets: about 9 minutes for two-stage, against about
14 hours for the current code. The extrapolation is linear from the samples.

Synthetic precision@5 on the same 20 targets was 0.16 for the current code and
0.31 for the new engine. **The gain comes from the evidence rule, not from
retrieval.** The current code's top neighbours included donors with no material
group and no description. Their 0.98 rested on unit of measure "EA" plus a
nearby price, which the new rule refuses.

## Removing a similar material for one target

A reviewer can remove one similar material from one target's list, and restore it. **Nothing takes its
place**: a target that had five and lost one has four, and its reorder point, safety stock and max stock
are recalculated from those four by the unchanged estimator. Scoring, weights, thresholds, hard filters,
ranking, `estimate.py` and the Min-Max conversion are not touched.

| Piece | Where |
| --- | --- |
| Decision, persisted per target and donor, restore keeps the row | `i7_oar_donor_exclusion` (`app/models/i7_oar.py`), migration `e7b3d9a25c61` |
| Split a ranked list into counted and removed (pure), loaders | `app/initiatives/i7/oar/exclusions.py` |
| Applied by every build path | `service.finalise_target(excluded=...)`; `engine.evaluate_targets(exclusions=...)`; `run_oar_similarity` loads them once |
| Recalculate one target from its stored neighbours | `app/initiatives/i7/oar/recalculate.py` |
| Remove / restore, approval guard, recommendation refresh | `app/initiatives/i7/recommendations/oar_exclusions.py` |
| Endpoints | `POST /api/v1/i7/recommendations/{id}/similar-materials/exclusions` and `.../exclusions/restore` |

* **After the cut, not before.** The run picks its top-K as it always did; `finalise_target` then sets any
  removed donor aside (`OarResult.excluded_neighbours`) and builds the confidence, the estimate and the
  best similarity (`service.summarise_neighbours`) from the rest. Leaving the donor out of the candidates
  first would let the sixth-best fill the slot, a material the reviewer never looked at.
* **Every top-K donor is stored, the removed one included.** `i7_oar_neighbour` holds what the run
  selected and is never changed by a removal; the target's counted set is the stored rows minus the active
  exclusions. That is what lets a restore bring a donor back at its old rank and score without scoring
  anything. `i7_oar_target.neighbour_count` and the figures describe the counted set. The list shown to a
  reviewer numbers the counted ones 1..n and shows the removed ones apart.
* **Instant, and no model.** Remove and restore read the stored rows and call the estimator: no candidate
  is scored, no donor pool is loaded, no embedding model or vector is touched, and it works on a run of
  any algorithm version. The only check against the run is that its policy is the current one, because the
  estimate depends on the policy (minimum neighbours, estimator, service level).
* **At most one active exclusion per target and donor.** `active_slot` is 0 while active and the
  row's own id once restored, so the unique constraint allows any number of restored rows beside
  one active row.
* **Refused, saving nothing (409)** when the recalculated estimate is not `SUCCESS` (fewer than
  `SimilarityPolicy.minimum_neighbours` counted, or none that can lend values), when the recommendation is
  not `READY_FOR_REVIEW` / `SENT_BACK`, or when the run was made under a different policy.
* **A reused run does not ignore it.** The run key does not include removals, so `run_oar_similarity`
  (reuse branch) and the pipeline step `oar_exclusions.apply_to_latest_oar_run` (run by
  `scripts/run_full_pipeline.py` just before Phase 7; anything else that generates recommendations should
  call it too) recalculate every target that has a removal from its stored rows, then rebuild its
  unsubmitted recommendation. A new or forced run applies them in `finalise_target`. A later build with
  too few left reports the existing `NOT_EVALUABLE_INSUFFICIENT_NEIGHBOURS`.
* **Scores are recalculated from the stored six decimals.** `i7_oar_neighbour.combined_similarity` is
  NUMERIC(9, 6), a run weights with the full-precision value, so a recalculation can differ from a run's
  own audit trace (`estimate_trace`) in the far digits. The figures themselves are the same (a test holds
  recalculation and a full run to the same answer).
* **Identity is not authenticated.** `created_by` / `restored_by` come from the `X-Actor-Id` header
  (`app/api/i7/actor.py`), which a caller can set to anything, and no role is checked
  (`oar_exclusions.authorize_exclusion` is the empty hook for Entra ID). These rows are not a verified
  audit trail until that lands.
## Known limitations

* **Real accuracy is unvalidated.** There are no expert-labelled pairs yet.
* **No real text similarity anywhere yet.** `sentence-transformers` is not
  installed, so the semantic channel and the text dimension have only been
  exercised with deterministic stand-in vectors.
* **Manufacturer is not delivered** in the CSV extract (MARA has no MFRNR),
  equipment type has no source, and circuit has no source. In practice, the
  structured evidence is material group, unit of measure and price.
* **Duplicate index name on `i7_oar_target`.** `status` has `index=True`
  (auto-named `ix_i7_oar_target_status`), and `__table_args__` declares an
  explicit two-column index with the same name. `metadata.create_all` cannot
  build the table. Migrations build it, so production is unaffected. This is
  pre-existing and not changed here.
