# False-positive instances and confidence mode

Reference for the **false-positive (FP) surface**: the optional part of a
detection integration that turns the model's own predictions into rows, and,
with **confidence mode**, hands Tensorleap the model's low-confidence boxes so
Label Next and aggressor fixing (the "which unlabeled images to label" action
on a failure mode) can pick from objects the model nearly found.

Add it **after instance mode works** (`element-instances.md`): FP rows join the
instance rows, use the same masks geometry, and share instance metrics and
instance metadata. Use it when the task is object detection (or any task whose
prediction is a scored list of objects) and the user cares about false
positives, missed objects, or what to label next.

Local env: `code-loader` **≥ 1.0.214** for the FP encoder, the empty GT and the
FP latent-space hook; **≥ 1.0.220** for `operating_threshold` /
`candidate_floor` / `score` / `matched_gt`. Preflight does not check either —
pin it in the project env.

## The decorators

### 1. `@tensorleap_false_positive_instances_encoder(name, ...)`

One per project. Called once per sample with that sample's predictions and
returns a `List[ElementInstance]`:

```python
OPERATING_THRESHOLD, CANDIDATE_FLOOR = 0.25, 0.01

@tensorleap_false_positive_instances_encoder(
    "fp", operating_threshold=OPERATING_THRESHOLD, candidate_floor=CANDIDATE_FLOOR,
    instance_metadata_types={"area": DatasetMetadataType.float})
def fp_instances(sample_id: str, preprocess: PreprocessResponse,
                 predictions: Dict[str, np.ndarray]) -> List[ElementInstance]:
    raw = decode(predictions["detections"])                      # one sample, no batch axis
    # Plain greedy per-class NMS with no top-k cap: only then does running it at the
    # floor keep the boxes >= operating_threshold exactly as a run at the threshold
    # would (rule 2 below). With a capped or non-greedy NMS, run it as the model is
    # used and add the lower boxes without letting them compete.
    boxes, scores, classes = greedy_nms(*raw, conf=CANDIDATE_FLOOR)
    labeled = preprocess.state in (DataStateType.training, DataStateType.validation,
                                   DataStateType.test)
    gt = gt_boxes(sample_id, preprocess) if labeled else None
    out = []
    for box, score, cls in zip(boxes, scores, classes):
        matched = bool(matches_any(box, cls, gt)) if labeled else None   # your IoU/class rule
        out.append(ElementInstance(
            name=class_names[cls],
            mask=box_mask(box),            # input-shaped float32; a filled rectangle for boxes
            instance_metadata={"area": float(box_area(box))},
            score=float(score),            # .item() on a tensor
            matched_gt=matched))
    return out
```

- `predictions` is keyed by **prediction-type name** (the `PredictionTypeHandler`
  names in `load_model`), one sample's row each — no batch axis.
- `instance_metadata_types` declares the extra metadata keys FP rows may carry.
  A key declared neither here nor on the element-instance preprocess is
  **dropped** from FP rows without an error.
- `ElementInstance.instance_metrics={"<instance metric name>": float}` gives an
  FP row its instance-metric values (an FP row has no GT row for the metric to
  run on). Keys must be registered `@tensorleap_custom_instances_metric` names.

### 2. `@tensorleap_false_positive_empty_gt(gt_name)` — required

An FP row has no ground truth, so the platform needs an "empty" GT for it.
Register **one per GT encoder** (`check_dataset` fails naming the missing
ones), returning exactly the GT encoder's shape and a float32-castable dtype (for an
integer GT, code-loader ≥ 1.0.226: whole numbers in the GT's dtype range, e.g.
`np.zeros(...)`; the platform casts it to the GT's dtype) —
typically the padded "no objects" array:

```python
@tensorleap_false_positive_empty_gt("bboxes")
def empty_bboxes(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    return np.zeros((MAX_BOXES, 5), dtype=np.float32)
```

### 3. `@tensorleap_false_positive_custom_latent_space(name)` — optional

Only with an instance custom latent space (`element-instances.md` §5):
`name` must be a registered `@tensorleap_instance_custom_latent_space`, and the
hook returns the same `(d,)` vector for an FP instance
(`fn(sample_id, preprocess, fp_instance) -> np.ndarray`, 1-D). Without it, FP
rows have no position in that space.

## Two modes

- **Without `operating_threshold`:** return one `ElementInstance` per false
  positive (a prediction that matches no GT) at the score the model is used
  at. `score` / `matched_gt` are ignored.
- **Confidence mode (`operating_threshold=` + `candidate_floor=`):** return
  **every candidate** down to the floor, and Tensorleap finds the likely missed
  objects below the threshold for you. Use it whenever the model outputs
  scores; it is what feeds low-confidence boxes to Label Next and aggressor
  fixing.

## The confidence-mode contract

`operating_threshold` (**tau0**) is the score the model is used at;
`candidate_floor` is the lowest score worth considering, required with the
threshold and **strictly below it**. Then:

1. **Every candidate with score ≥ `candidate_floor`, on every state** —
   training, validation and test included, matched ones included. Not only the
   false positives, and not only those above the threshold. The labeled states'
   candidates below tau0 are what calibrates how far below tau0 to look; filter
   at tau0 and the calibration has nothing to work with, so no low-confidence
   box ever reaches fixing or Label Next.
2. **Floor after the model's own post-processing** (NMS, `max_det` / top-k).
   The candidates at or above tau0 must be exactly what the model produces at
   tau0, with the lower ones added. Lowering the confidence filter **in front
   of** NMS changes the candidates above tau0 too (more boxes compete in NMS
   and in the `max_det` cut), unless the post-processing is plain greedy NMS
   with no cap. For YOLO-style decoders: run the usual NMS at a low `conf`, then
   check that the set at ≥ tau0 equals the set a tau0 run returns.
3. **`score`**: a finite float on every candidate (`.item()` a tensor).
   Below `candidate_floor` raises.
4. **`matched_gt`**: a `bool` on training, validation and test, by the
   integration's own rule (IoU threshold, same class) — use the rule the
   detection metric uses. Ignored on unlabeled and additional. It decides the
   calibration, so a loose or wrong rule skews which boxes fixing picks.
5. **`mask`** may be `None` only for a calibration-only candidate on a labeled
   state (matched, or below tau0). Every other candidate, and every candidate
   on unlabeled / additional, needs a mask.
6. Any order; unsorted returns print a warning (`not sorted by score in
   descending order`) and Tensorleap sorts them. Sorting is cheap — do it.

Choosing the two numbers:

- `operating_threshold`: the threshold the user deploys the model at (ask);
  else the one their eval script uses.
- `candidate_floor`: low but meaningful — **0.01–0.05** for most detectors.
  Keep the model's `max_det`. Below tau0 the engine keeps at most 300 boxes
  per image (100 on larger pools, see below), and memory still grows with the
  candidate count, so a floor of 0 on a detector with no cap mostly adds cost.

Confidence mode adds three built-in instance columns:
`builtin_instance_metadata_is_false_positive`,
`builtin_instance_metadata_confidence` and
`builtin_instance_metadata_above_operating_threshold` (`"1"` / `"0"`).

## Masks

Same geometry as the instance masks encoder (input-shaped float32, 1 = the
object). **For box detectors, return the filled box rectangle**: masks that are
exact rectangles travel and are stored as boxes, which is much smaller than a
dense mask. With `foundation=` declared, the FP masks also pool the OWLv2
instance space for FP and low-confidence boxes, so the `masks=` rules of
`element-instances.md` (*Foundation input on an instance project*) apply to
them too: on a dedicated foundation input with its own geometry, FP rows need
masks in that geometry as well.

## What the platform does with the candidates

On training, validation and test, the unmatched candidates at or above tau0
become FP rows, and every candidate's `(score, matched_gt)` sets an adaptive
threshold **tau_eff** below tau0. In the **pool** (unlabeled + additional
states, where Label Next and fixing pick from):

- **≥ tau0** — published as FP rows, like any row.
- **The band, [tau_eff, tau0)** — kept as compact "light rows" that only
  aggressor fixing and Label Next read. They are **not** in the sample table,
  UMAP, dashboards, heatmaps or insights. Expect fewer FP rows in the UI than
  candidates returned; that is by design, not a lost-data bug.
- **The tail, [candidate_floor, tau_eff)** — also light rows, for aggressor
  fixing only, on small pools.

How much below tau0 is kept depends on the pool's size in **images** (instance
rows are not counted), counted once when the evaluation starts:

| Pool images | Kept below tau0 |
|---|---|
| ≤ 100K | band + tail, up to 300 boxes per image |
| 100K – 500K | band + tail, up to 100 per image |
| 500K – 5M | band only |
| > 5M | nothing (adaptive threshold off) |

A continued evaluation recomputes the tier from the current pool but keeps the
per-image cap of the version it extends; if that version stored low-confidence
boxes, a pool above 5M is treated as band only instead of nothing. The
boundaries are engine feature flags on the evaluate pods
(`FEATURE_FLAG_FIXING_TAIL_MAX_POOL_IMAGES`,
`FEATURE_FLAG_INSTANCE_CONFIDENCE_MAX_POOL_IMAGES`, …) — server settings, not
integration code; send the user to their admin rather than changing the
integration. `use_additional_set_as_unlabeled_candidate=False` in the
integration's `LeapAnalysisConfiguration` stops the additional set from being
used as unlabeled candidates, but it does **not** lower the pool count: the
additional images still count toward the tier, so the flag does not get a
large pool under the 500K or 5M limits.

Aggressor fixing needs enough labeled failing images to calibrate: a failure
mode with fewer than ~50 core images falls back to a simpler scorer, and one
too small for a held-out set gets no fixing at all. On a detection project the
labeled split should be large enough for that.

## Messages after an evaluation

Relay these as they are; none is an integration bug:

| Message | Meaning | What to do |
|---|---|---|
| `The unlabeled pool has N images, more than M, so low-confidence boxes are not used in this evaluation.` (info) | The pool is above the band-only limit. | Nothing in the integration. Fewer pool images, or an admin raises the limit. |
| `… so aggressor fixing uses low-confidence boxes down to the adaptive threshold only.` (info) | The pool is above the tail limit. | Same. |
| `Low-confidence boxes of … could not be stored, so Label Next and aggressor fixing do not use them in this version. Run a new full evaluation to restore them.` (warning) | Storing the light rows failed (e.g. low disk on the pod). | A new full evaluation. |
| `Low-confidence boxes were left out of the labeling recommendations: …` (Label Next warning) | That latent space has no stored light rows. | Pick another latent space, or re-evaluate. |

Light rows are written in a format only this engine version and later read:
after a server downgrade the version needs a re-evaluation.

## Testing it locally

Registration is the binding — the encoder needs no call in
`integration_test`. But the confidence contract is only validated when the
function runs, so check it directly in `__main__` (plain Python, outside the
decorated test), on one **training** id and one **unlabeled** id:

```python
out = model_outputs_for(sid)                      # run the model on one sample
preds = {"detections": out[0]}                    # prediction-type name -> one row
inst = fp_instances(sid, train_response, preds)   # contract errors raise here
assert all(i.matched_gt is not None for i in inst)
assert {round(i.score, 4) for i in inst if i.score >= OPERATING_THRESHOLD} == at_tau0_scores(sid)  # rule 2
```

## Guardrails

- FP encoder ⇒ an empty GT for **every** GT encoder.
- Confidence mode ⇒ `candidate_floor` set and `< operating_threshold`.
- Return candidates down to the floor on **all** states, matched included;
  floor after NMS / `max_det`.
- `matched_gt` from the same matching rule as the detection metric.
- Rectangle masks for boxes. `mask=None` only on a labeled state for a
  matched or below-threshold candidate; a mask on every other candidate.
- Declare FP metadata keys in `instance_metadata_types`.
