# Stored-results check (after every evaluation)

The local test runs several samples, never the whole dataset. A loss that fails
only on some samples, or only on the platform, is stored as missing: the
evaluation still ends `FINISHED`, and the insights are found without it. So say
in advance what every field should hold, and compare after the evaluation.

## 1. Before the push: write the expected values

One row in `integration-report.md` for every loss, metric key and metadata key
the integration test calls. Take it from the code and the task, never from the
evaluation's results. On a version evaluated without it, write it before you
look at the results.

| Field | Type | Expected values | May be missing |
|---|---|---|---|
| `metrics.bce` | number | >= 0 | never on a labeled sample |
| `metrics.kpi_accuracy` | 0/1 | 0, 1 | never on a labeled sample |
| `metrics.recall` | number | 0 to 1 | only when the image has no objects |
| `metadata.label_digit` | category | 0 to 9 | only on unlabeled samples |
| `metadata.num_objects` | count | whole number, 0 to 50 | only on unlabeled samples |

- **May be missing** is a condition on the sample, not yes or no. A metric
  defined on one class is rightly missing on most samples, so the share that is
  missing says nothing by itself.
- A loss is never missing on a labeled sample. On unlabeled samples the loss and
  everything computed from the ground truth, metadata included, **must** be
  missing: a value there leaks the label into the analysis.
- Add the number of samples `preprocess` (and the unlabeled preprocess) returns
  per split.

## 2. After `FINISHED`: compare

With the Tensorleap MCP tools, on the evaluated version:

1. **Fields.** `tl_describe_fields`: every field of the table is there. One with
   no value on any sample is not listed at all, so go by your table, not by the
   platform's list. (`metadata.<input>_mean`, `_std`, `_min` and `_max` are the
   platform's own.)
2. **Counts.** `tl_query` with `groupBy: ["dataset_state.keyword"]` and a
   `Count` of every field. `n` is the samples in the split, `Count(field)` those
   with a value, so `n - Count(field)` are missing. Check `n` against the split
   sizes, and the fields that are never missing.
3. **Conditions.** For a field that may be missing, the same query filtered on
   the samples that must have a value (e.g. `metadata.num_objects` greater than
   0): `Count(field)` equals `n`. When no stored field expresses the condition,
   check it on samples from `tl_list_samples`.
4. **Ranges.** `tl_query` with `Min` and `Max` for numbers, and `groupBy` the
   field for categories and 0/1. Everything is inside the expected values, and
   a value that should vary does.
5. **Look.** `tl_view_samples` on a few labeled samples marked `rendered` by
   `tl_list_samples`: the highest losses and an ordinary one. Each view shows
   what it should (not blank, black, shifted or wrongly named), and the highest
   losses are real errors or hard samples, not a broken input or view.

## 3. When something doesn't match

Look at a few of the samples before deciding which side is wrong. `tl_list_samples`
can't filter on "missing": list samples with the field in `fields` (up to 100 a
call) and pick those without a value, narrowing by class or by wrong predictions
if needed. Run the function on two or three of them through the integration's
own encoders and model, when their data is readable here.

- **The code is wrong** → fix it (section 4). Usual cause of a missing loss: the
  platform passes float16 inputs, where a small epsilon rounds away and a small
  probability becomes 0, so `log` gives `NaN` or inf. Cast to float32 inside the
  function, and keep an epsilon that float16 inputs can't defeat.
- **The expectation was wrong** → correct the row and write the reason, from the
  code or the sample. "The platform shows it" is not a reason.

## 4. Fix and evaluate again

1. Fix every bug found, and run the failing samples locally: each gives the
   right value. Keep one of them in `__main__`. Then the run loop as usual.
2. Push over the version, naming it by its **id**. The push makes a new version
   with the same name and keeps the old one, so the name alone is ambiguous from
   then on, for `-o` and for the tools:
   - A loss, metric, encoder or `preprocess` changed → a full evaluation: the
     command of Deploy step 5 with `-o <version id>` in place of `-n <version>`.
   - Only metadata or visualizers changed →
     `leap push -o <version id> -u metadata < /dev/null > push.log 2>&1` (or
     `-u visualization`, or both), in a background shell, without `--no-wait`.
     When it exits, watch the job id `push.log` gives after
     `Update evaluate started with job ID:`.
3. Watch it (Deploy step 6), then do section 2 again on the new version: its id
   is the one with the highest `serial` in `tl_list_versions`. Use that id for
   the comparison and the analysis report too, and tell the user that the older
   version of the same name holds the wrong values. Don't delete it.

Do this **once without asking**: say in one sentence what was wrong and that you
are evaluating again. Ask first when a bug is still there after that, or when
the evaluation takes more than about 3 hours.

## 5. Report

Add the result to `integration-report.md` (what matched, what was wrong, what
was fixed), and tell the user in one or two sentences what was checked, what was
fixed and which fields are missing on purpose.

## When the check can't run

Say that the stored results were **not checked** and why; never that they are
fine. Tools not listed: call `tl_status` once if it is listed, otherwise give
the reload step from Deploy step 8. AI access refused: quote the refusal.
Per-sample access off: do the parts that need only `tl_query` and
`tl_describe_fields`, and say no sample was looked at. Then go on with step 7.
