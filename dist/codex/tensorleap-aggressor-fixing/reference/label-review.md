# Label review page

The page the user reviews suspected mislabels on (`SKILL.md` section 7.5).
You build it for each review, from the user's data and a dump of the user's
model predictions. It records decisions; it never draws.

## What the page is

- One self-contained local HTML file in the work dir, with its images next
  to it. On a desktop machine open it in the user's browser (`open` on
  macOS, `xdg-open` on Linux); over SSH or without a display, give the path
  and a one-line way to serve it and tunnel to it.
- Images come from the user's data on disk, through their own loaders, not
  from the platform. Nothing leaves the machine.
- One item at a time, with keyboard shortcuts for every action, a progress
  count, and a "back" key. The user can stop and resume: keep the verdicts in
  the browser's local storage and offer the export at any point.
- **Candidates and audit items are shuffled together and look the same.**
  The user must not know which items came from the cluster and which are the
  random audit (A.1); otherwise the audit share is not honest.
- Every item can be marked **unsure**. Unsure is not a verdict: it is left
  out of the corrected labels and counted in the summary.

## The verdict file

Every layout exports one JSON file in the same shape, so applying the
verdicts and re-scoring do not depend on the task:

```json
{
  "task": "classification | detection | segmentation",
  "verdicts": [
    {"sample": "sample id", "split": "train | validation",
     "unit": "image | object id | region id",
     "action": "keep | relabel | accept_prediction | delete | ignore | reannotate | unsure",
     "value": "the new class, box or region, when the action has one",
     "source": "candidate | audit"}
  ]
}
```

`source` is filled in by you when you read the file back, from your own
list; the page never shows it.

## Layout by task

Pick the layout from the task type. The model's outputs and the
integration code (`tl_get_integration_code`) tell you which it is.

### Classification

- **One item = one image**, with its label and the model's top predictions
  and scores.
- **Candidates:** the A.1 cluster; confident predictions that disagree with
  the label.
- **Actions:** keep, relabel to a class (the model's top choices first, then
  every class), ignore (not learnable from the input), unsure.

### Object detection

- **One item = one object, shown on its whole image.** Draw every
  ground-truth box and every prediction above the operating threshold;
  highlight the object under review. A missing box only shows on the whole
  image.
- **Candidates**, from matching predictions to ground truth at the user's
  matching rule:
  - missing label: a confident prediction with no ground-truth match,
  - spurious box: a ground-truth box no prediction comes near,
  - wrong class: high overlap with a confident prediction of another class,
  - loose or misplaced box: matched, but at low overlap,
  - duplicate boxes on one object.
- **Actions:** keep, accept the prediction as ground truth (covers missing
  and loose boxes without drawing), delete the ground-truth box, change the
  class, ignore region (crowd, heavy occlusion, too small to judge),
  re-annotate, unsure.
- **The audit samples whole random images, not random boxes**: random boxes
  never find a missing label. On an audit image the user marks every error
  they see. Report the error rate per image and per object.

### Segmentation

- **One item = one region**: a connected component of the ground truth, the
  prediction, or their disagreement. Show the image with the ground-truth
  mask, the predicted mask, and the disagreement, each one toggleable.
- **Candidates:**
  - a large predicted region with no ground truth under it,
  - a ground-truth region the model ignores,
  - a region labeled one class that the model confidently calls another,
  - a boundary the model draws consistently elsewhere.
- **Actions:** keep, accept the model's region, delete the region, change its
  class, void (ignore index), re-annotate, unsure.
- Boundary work needs drawing: it goes to re-annotate, never into the page.

## Re-annotate

What needs drawing (a new box, a boundary, a region the model did not find)
is exported as a re-annotation list in a format the user's annotation tool
imports (ask which tool they use; COCO JSON for boxes and masks is a safe
default), with the reason on each row. Training waits for it like any
labeling (A.3).

## Validation: the model must not grade itself

On the validation split, `accept_prediction` turns the user's model's
output into the ground truth it is then scored against, and inflates its
score. Default to `ignore` or `reannotate` for validation items; offer
`accept_prediction` there only when the user chooses it, and then count
those labels and state the count next to every re-scored number. On the
training split, `accept_prediction` is fine.

## Summary after the review

Read the file back and give, per split and per source (candidate or audit):
items reviewed, confirmed wrong (by action), unsure, and to re-annotate.
The audit's confirmed-wrong share decides local or wide (A.1).
