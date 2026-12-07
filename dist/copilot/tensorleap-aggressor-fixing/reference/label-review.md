# Label review page

The page the user reviews suspected mislabels on (`SKILL.md` section 7.5).
You build it for each review, from the user's data and a dump of the user's
model predictions. It records decisions; it never draws.

## What the page is

- One self-contained HTML file in its own folder in the work dir, with its
  images next to it. Serve the folder with the skill's
  `review_server.py <folder>` (its path is in `SKILL.md` section 7.5; run
  it in the background): it listens on 127.0.0.1 only and prints `serving: <url>`.
  On a desktop machine open that URL in the user's browser (`open` on
  macOS, `xdg-open` on Linux); over SSH or without a display, give the URL
  and the `ssh -L <port>:127.0.0.1:<port> <host>` tunnel. Port taken (exit
  3): pass another with `--port`.
- **Finish** sends the verdicts to the server, which writes
  `<folder>/verdicts.json`, prints `saved: <path> (<n> verdicts)` and
  exits. That line is your signal that the review is done: read the file
  from there, never ask the user to find it. **Export** (a file download)
  stays as the fallback when the page was opened without the server; then
  ask for the downloaded file's path.
- Images come from the user's data on disk, through their own loaders, not
  from the platform. Nothing leaves the machine.
- One item at a time, with keyboard shortcuts for every action, a progress
  count, and a "back" key. The user can stop and resume: keep the verdicts in
  the browser's local storage and offer the export at any point.
- **Candidates and audit items are shuffled together and look the same.**
  The user must not know which items came from the cluster and which are the
  random audit (A.1); otherwise the audit share is not honest.
- Every item can be marked **unsure**: the reviewer cannot decide, so they
  do not guess. A forced guess adds label noise and skews the audit share.
  Unsure is not a verdict: the label stays as it is, the item is left out of
  the corrected labels, and it is counted in the summary (below).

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

## Ignore and void

Ignore (detection) and void (segmentation) leave an area out of training
and scoring: the model is neither rewarded nor penalized there. They are for
what nobody could label (a crowd, heavy occlusion, too small or blurred),
not for objects that are hard but clear.

- **Check support before you offer them.** Read the user's training code and
  their metric code: does the loss skip ignore boxes or an ignore index, and
  does the metric? If both do, offer the action. If not, hide it, or offer
  it with the workaround you will apply and say which: gray out or blur the
  area in the image, or drop the image (classification's "not learnable"
  drops the image).
- **Watch the share.** Ignoring hard objects makes the score look better
  without the model improving. In the summary, count ignores and voids per
  target group; a group where more than about a tenth of the reviewed items
  were ignored gets a warning, and its score is reported with and without
  them.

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
items reviewed, confirmed wrong (by action), unsure, ignored or void, and to
re-annotate.

- **The audit share is a range when items are unsure**: from "every unsure
  item was right" to "every unsure item was wrong". It decides local or
  wide (A.1) only when both ends point the same way; when they do not, take
  a closer look at the unsure audit items (below) before deciding.
- **Unsure items get a follow-up**, one of: more context on a second pass
  (full resolution, neighboring frames, metadata), a domain expert the user
  names, or re-annotation. Say which and why.
- **Unsure items clustered between the same two classes** (car and van, for
  example) are a finding of their own: the class definitions are ambiguous.
  Report it as a labeling-guideline problem; more data will not fix it, and
  the group it touches may not be learnable as labeled.

## Applying the verdicts

The verdict file is the same for every task; the user's labels are not.

1. **Find the label format** from the user's data loader and the integration
   (`tl_get_integration_code`): a class column in a CSV, COCO JSON, YOLO
   text files, mask images, or the user's own.
2. **Write the corrected copy** in that same format, in a new folder or file
   next to the original, never over it. Convert each action: relabel and
   change class rewrite the class, accept writes the model's box or region,
   delete removes it, ignore and void as the support check above decided,
   keep and unsure change nothing. Items to re-annotate are left as they are
   in the copy and listed for the annotation tool.
3. **Check the copy loads.** Run the user's own data loader on the corrected
   labels before any training: it reads every sample, the counts match the
   original minus what was deleted or dropped, and the changed items show
   their new label. A copy that fails this is fixed before anything else.
4. **Keep a change log**: one row per changed label, old and new value,
   so the user can review or revert it.
