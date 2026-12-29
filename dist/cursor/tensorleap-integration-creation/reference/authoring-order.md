# Authoring order and `__main__` evolution

Write the minimum next piece that unlocks a more informative validator run, then
run. The `__main__` block evolves stage by stage — it is your run harness, not
production code.

## File split (see skill.md "Project layout")

`leap_integration.py` and `leap.yaml` sit at the **repo root** (the tooling
requires them there); the component modules and `project_config.yaml` go under
**`tensorleap/`**; `tensorleap_requirements.txt` sits at the **root**. Each decorator
lives in its component file, all imported into the entry file:

- `tensorleap/preprocess.py` → `@tensorleap_preprocess`
- `tensorleap/encoders.py` → input + GT encoders
- `tensorleap/metrics.py` / `metadata.py` / `visualizers.py` → the matching optional components
  (`metrics.py` holds the **custom loss** `@tensorleap_custom_loss` alongside custom metrics)
- `tensorleap/project_config.yaml` → constants/config (data root, paths, `sample_limit_per_split`, flags) — no secrets
- `leap_integration.py` *(root)* → puts `tensorleap/` on `sys.path`, imports the
  above + `@tensorleap_load_model`, `@tensorleap_integration_test`, and the
  `__main__` harness

The decorator imports below come from `code_loader`; put each where its component
lives. The root `leap_integration.py` adds `tensorleap/` to `sys.path`, then
imports the component symbols with bare names:

```python
# leap_integration.py  (repo root)
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tensorleap"))
from preprocess import preprocess          # tensorleap/preprocess.py
from encoders import image_input, class_gt # tensorleap/encoders.py
# ... metrics / metadata / visualizers as added
```

Component modules under `tensorleap/` import each other with bare names too (they
share the same dir on `sys.path`), and read `project_config.yaml` relative to
their own `__file__`.

## Decorator imports (in each component file)

```python
from typing import List

import numpy as np

from code_loader.contract.datasetclasses import PreprocessResponse, PredictionTypeHandler
from code_loader.contract.datasetclasses import FoundationInput, ImageRange   # code-loader >= 1.0.221
from code_loader.contract.enums import DataStateType, MetricDirection
from code_loader.inner_leap_binder.leapbinder_decorators import (
    tensorleap_preprocess,
    tensorleap_input_encoder,
    tensorleap_gt_encoder,
    tensorleap_load_model,
    tensorleap_custom_loss,
    tensorleap_metadata,
    tensorleap_custom_visualizer,
    tensorleap_custom_metric,
    tensorleap_integration_test,
)
```

## Step 1 — skeleton + tiny `__main__`

Create the file set: `leap_integration.py` at the **repo root**, and
`preprocess.py`, `encoders.py`, `project_config.yaml` under **`tensorleap/`** (add
`metrics.py`/`metadata.py`/`visualizers.py` when those components arrive). Give
`tensorleap/project_config.yaml` at least the data root and
`sample_limit_per_split`. The entry file puts `tensorleap/` on `sys.path` (see
File split), then a tiny `__main__`:

```python
if __name__ == "__main__":
    print("integration module imported")
```

Run it. Confirms imports resolve, the file name is correct, and the exit hook is
attached. The status table will show mostly-missing interfaces — expected.

## Step 2 — preprocess (the root)

Lives in `preprocess.py`. Apply the **configurable, per-split-balanced sample
limit** from `project_config.yaml` (`sample_limit_per_split`; **no limit by
default** — set a cap only if the user explicitly asks; see skill.md Data
delivery):

```python
@tensorleap_preprocess()
def preprocess() -> List[PreprocessResponse]:
    limit = CONFIG.get("sample_limit_per_split")   # None/0 = no limit
    train_ids = all_train_ids[:limit] if limit else all_train_ids
    val_ids = all_val_ids[:limit] if limit else all_val_ids   # same cap per split
    train = PreprocessResponse(sample_ids=train_ids, data={...}, state=DataStateType.training)
    val = PreprocessResponse(sample_ids=val_ids, data={...}, state=DataStateType.validation)
    return [train, val]
```

`__main__`:

```python
if __name__ == "__main__":
    subsets = preprocess()
    print([(s.state, s.length) for s in subsets])
```

Proves: no args, returns `list[PreprocessResponse]`, each element valid. Does NOT
yet prove training+validation both exist, positive lengths, or first-sample
fetch — those come after `integration_test` reaches `leap_binder.check()`.

`sample_ids` must be a plain Python **list** of unique ids (a tuple or `range`
also works). Ids are `str` by default; int ids need `sample_id_type=int` on
every subset, including what `@tensorleap_unlabeled_preprocess` returns (mixed
types fail with `Different id types in preprocess results`). Instance mode needs
str ids (`element-instances.md`), and so do simulations (`@tensorleap_simulation`):
the platform adds str synthetic ids to the additional subset. Convert NumPy and pandas
containers with `.tolist()`: `list(array)` keeps NumPy scalars (`np.int64`),
which code-loader >= 1.0.215 rejects. If the natural ids aren't unique, use the
row index: `df.index.astype(str).tolist()`, or `df.index.tolist()` with
`sample_id_type=int`. A pandas MultiIndex `.tolist()` (or `zip`) gives tuples,
which code-loader reads as grouped ids: join each composite id into one
(`["/".join(map(str, t)) for t in ids]`) or `reset_index` first. Read the
dataset from a **config-driven data root** (it is a mount point on the platform),
not a hardcoded one.

If preprocess returns a `DataStateType.additional` subset and the user says it
is labeled (skill.md, Authoring order step 2), keep it out of the labeling
candidates in `leap_integration.py`. Use `dataclasses.replace`, after any line
that assigns `leap_analysis_configuration`: assigning a fresh
`LeapAnalysisConfiguration(use_additional_set_as_unlabeled_candidate=False)`
would drop its other fields (`domain_gap_metadata`, `ignore_latent_spaces`, …).
Put it at module level, not under `if __name__ == "__main__":` — the platform
imports `leap_integration.py` without running `__main__`, so a flag set there
reaches only `python leap_integration.py` (`tl_check.py` and the platform both
skip `__main__`), and the platform's contract keeps `None`. Add it only on a
server release ≥ 1.6.109 (code-loader >= 1.0.216): on older servers additional
samples are never candidates, and their code-loader (≤ 1.0.215) rejects the
field when the platform imports the module, so the push fails although the
local check passes.

```python
import dataclasses
from code_loader import leap_binder

leap_binder.leap_analysis_configuration = dataclasses.replace(
    leap_binder.leap_analysis_configuration,
    use_additional_set_as_unlabeled_candidate=False)  # code-loader >= 1.0.216
```

The **partly labeled split** (skill.md, Authoring order step 2) has costs to tell
the user: the moved samples leave the additional set, so they lose that subset's
own grouping (e.g. its own metrics and filters), and they get no ground truth (GT
encoders are not called for unlabeled samples), so no GT-based loss or metrics.
Metadata functions still run on them, so metadata that reads labels must handle a
sample without labels. The merged ids must not collide with the ids already in the
unlabeled source: two sources that both use the row index collide, so prefix them
(str ids, e.g. `f"additional/{i}"`; with `sample_id_type=int`, offset them past the
largest existing id instead).

For a **remote store** (S3, Elasticsearch, …) `preprocess` **lists** the data and
stores a **pointer per sample** — the key/URI, not the bytes — in
`PreprocessResponse.data`; the actual download happens lazily in the encoders (see
Step 4). See skill.md **Data delivery** for the full row-by-row decision (local vs
remote server, copy vs lazy-cache, credentials via `AUTH_SECRET`, and the
data-root switch before push).

## Step 3 — inspect the model contract

Before writing the loader, answer: how many inputs, each name/dtype, each shape
without batch dim, how many outputs, what they mean, what labels /
`PredictionTypeHandler` are required. Do this outside Tensorleap code if easier.

**Then check that the declared batch dim is true.** A model may legitimately be
batch-1 only — but then its input must *declare* a fixed batch of 1. The failure
to catch is a model that declares a dynamic batch but only handles batch 1
(e.g. a trace-time Python loop over the batch, unrolled once). It may raise at
batch 2, or silently compute only sample 0. Every local check passes on it,
because the integration test feeds one sample; on the platform it fails or yields
wrong per-sample predictions and metrics at any `-b` > 1. Run this on the exact model file you will push —
an exception at batch 2 is a failure too:

```python
import numpy as np, onnxruntime as ort
sess = ort.InferenceSession(MODEL_PATH)
inp = sess.get_inputs()[0]                      # feed every input if there are several
a, b = load_two_different_real_inputs()         # (1, ...) each; NOT zeros/copies — identical inputs prove nothing
if not isinstance(inp.shape[0], int):           # str/None = dynamic batch
    pair = sess.run(None, {inp.name: np.concatenate([a, b])})
    for i, x in enumerate((a, b)):
        for together, alone in zip(pair, sess.run(None, {inp.name: x})):
            np.testing.assert_allclose(together[i:i + 1], alone, rtol=1e-3, atol=1e-4)
```

On failure, stop: fix the export (see **Exporting a model** in the guardrails),
or re-export with a static batch of 1 and push with `-b 1`. Do not write the
loader around it.

## Step 4 — minimum input encoder set

One encoder per model input; enough for one real inference.

```python
@tensorleap_input_encoder(name="image", channel_dim=-1)
def image_input(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    row = preprocess.data["records_by_id"][sample_id]
    return load_image(row["image_path"]).astype(np.float32)
```

**Remote store — lazy download + cache in the data volume.** The pointer stored in
`preprocess` resolves to a cache path under the config-driven data root; download
on miss, then load locally. Credentials come from the **`AUTH_SECRET`** env var
(registered via `leap secrets`, auto-injected on the platform, exported yourself
for local runs) — never hardcoded:

```python
@tensorleap_input_encoder(name="image", channel_dim=-1)
def image_input(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    row = preprocess.data["records_by_id"][sample_id]
    local_path = os.path.join(DATA_ROOT, row["key"])   # cache path in the data volume
    if not os.path.exists(local_path):
        download_from_store(row["key"], local_path)     # auth via AUTH_SECRET env var
    return load_image(local_path).astype(np.float32)
```

`__main__`:

```python
if __name__ == "__main__":
    subsets = preprocess()
    train = next(s for s in subsets if s.state == DataStateType.training)
    x = image_input(train.sample_ids[0], train)
    print(x.shape, x.dtype)
```

Return a single sample, NOT a batch. Catches wrong shape/dtype/lookup fastest.

**Multi-frame inputs — `frame_dim`.** For a 4-D sample (several frames, e.g.
`[T, H, W, C]` video or a frame stack) set `frame_dim` to the frame axis,
counted like `channel_dim` on the *batched* tensor (`[T, H, W, C]` →
`frame_dim=1`, `channel_dim=-1`). Default `None`; set it only on a 4-D input —
on any other rank, or equal to `channel_dim`, it is a validation error.

### Foundation input — `foundation=` on the model's image input

The platform runs its own foundation image encoders over the dataset and stores
the result as extra latent spaces (SigLIP 2 at image level; on an instance
project also OWLv2 at instance level). No encoder code, weights or preprocessing
in the integration — only a declaration of what the image tensor's values mean,
so the platform can turn them back into RGB bytes (`code-loader` ≥ 1.0.221; on
an older one skip this).

**When:** add it **by default** to every model with an image input. Leave it out
only when (a) the user explicitly said they don't want the foundation latent
spaces, or (b) the server's license is **Free Tier** (`License:` line of `leap
auth whoami`) — the Free Tier doesn't include them. A model with no image input
has nothing to declare.



```python
@tensorleap_input_encoder(name="image", channel_dim=1,
                          foundation=FoundationInput(rgb_range=ImageRange.IMAGENET, rgb_channels=(0, 1, 2)))
def image_input(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    ...
```

- `rgb_range` (required) — the **convention's theoretical** `[min, max]` of the
  tensor the encoder returns, **per channel**, never the observed min/max of
  samples. Its pairs are in R, G, B order and apply after `rgb_channels` picks
  the channels. Three forms:
  - an `ImageRange` preset — `BYTE` `(0, 255)`, `UNIT` `(0, 1)`, `SIGNED`
    `(-1, 1)` (same on every channel); `IMAGENET` and `CLIP` are per-channel
    (each channel's own `((0 - mean) / std, (1 - mean) / std)`; IMAGENET R
    `(-2.118, 2.249)`, G `(-2.036, 2.429)`, B `(-1.804, 2.640)`);
  - **one** `(min, max)` pair — enough whenever every channel shares the
    convention (`/255`, `/127.5 - 1`, caffe-style `(-123.68, 151.06)`, a single
    scalar mean/std); it applies to all three channels;
  - **three** `(min, max)` pairs in **R, G, B order** — for a custom
    per-channel `Normalize(mean, std)` that is neither ImageNet's nor CLIP's:
    `rgb_range=tuple(((0 - m) / s, (1 - m) / s) for m, s in zip(mean, std))`,
    with `mean`/`std` the RGB-ordered values the preprocessing uses.

  Any other number of pairs is rejected at import. Read it off the
  preprocessing code: `/255` → `UNIT`; a `Normalize(mean, std)` after it with
  ImageNet's mean/std → `IMAGENET`, with CLIP's → `CLIP`, with other per-channel
  values → three pairs. Never collapse a per-channel normalisation to one pair
  (e.g. ImageNet's `(-2.118, 2.640)`): the colours come back shifted.
- `rgb_channels` — the three indices on the `channel_dim` axis that are R, G, B.
  Default `(0, 1, 2)`; `(2, 1, 0)` for BGR (OpenCV-fed), `(0, 0, 0)` for
  grayscale, `(3, 2, 1)` for multispectral true colour.
- **Exactly one `foundation=` per project** — a second one raises at
  decoration (import), naming both. None → the version has no foundation latent space, and the
  Evaluate row of the status table carries no foundation suffix.
- **Multi-frame (4-D) input:** the foundation encoders take the **middle
  frame** on `frame_dim` (with a warning). With `frame_dim` unset on a 4-D
  input the frame axis is inferred, also with a warning — set `frame_dim`
  (Step 4, *Multi-frame inputs*) to make it explicit.
- Deliver the image at **≤ 960 px on the longest side** (the largest encoder
  input); 256 px on the short side is enough when only the image-level space
  matters. The platform keeps the geometry as the model saw it (resize,
  letterbox, crop) and only converts the values back to pixel values, so
  native instance masks line up.

`check_dataset` (`tl_check.py`, payload `foundation_input`) checks the declared
range on a few random samples per split, converting each channel back to pixel
values with its own bounds: the pixel values must fall within `[-2, 257]`, and
the pixel-value range is printed per split; its `input` line says whether the
input is the model's own (converted back to pixels) or dedicated (read only by
the foundation encoders). A byte or signed tensor declared `UNIT` fails with
that range shown — fix the declaration, not the encoder.

**Default: on the native input.** Put `foundation=` on the model's own image
encoder (above). Add a dedicated foundation input **only when the user explicitly
asks for one** (typically for more resolution than the model sees, e.g. 2048×1024
scenes squashed to 640×640). If the native input cannot be converted back to
pixel values (non-affine preprocessing, bands without a shared range, a
non-image tensor), don't switch on your own: tell the user and ask whether to
add a dedicated input.

**Dedicated foundation input.** One more input encoder that carries the flag and
is **never passed to the model**. Build it from the native preprocessing and
change only what has to differ, and say what differs in a comment:
- **Resize — the main decision.** Keep the native **geometry** (the same crop,
  letterbox/padding and aspect handling, so instances and masks stay where the
  model saw them) and choose only the **target size**: larger than the native
  input when the point is more resolution, never above 960 px on the longest side
  (the largest encoder input). A different geometry than the native input needs
  a `masks=` encoder on an instance project (`element-instances.md`).
- **One fixed size for every sample** — resize to one fixed target (e.g.
  960×540); samples of different shapes are a `check_dataset` error. Not "any
  size": samples are batched like every other input.
- **No normalisation** — return the RGB pixels as `uint8` `[0, 255]`
  (`rgb_range=ImageRange.BYTE`), RGB channel order.
- Everything else (which image, which crop, augmentations off) as the native
  encoder does it.

```python
@tensorleap_input_encoder(name="foundation_image", channel_dim=-1,
                          foundation=FoundationInput(rgb_range=ImageRange.BYTE))
def foundation_image(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    # Same geometry as the native encoder (crop/letterbox); differs only in size and no normalisation.
    return native_geometry_resize(load_original(sample_id), longest=960)   # uint8, HWC, RGB
```

It **should return `uint8`** — RGB pixels in `[0, 255]` — at any **fixed** size (the same
for every sample); it is the one input encoder allowed to. A `uint8` input **must**
declare `rgb_range=ImageRange.BYTE`: any other range on it is a `check_dataset` error. Do not scale it to `[0, 1]` or
normalise it: the platform carries it as `uint8` end to end (a quarter of the bytes of a
float32 copy, never cast), and the foundation encoder applies its own preprocessing. A
visualizer connected to this input receives the same `uint8` array on the platform as in
the local `integration_test`. Still one
`foundation=` per project: on the model's input *or* on the dedicated one, never
both. Native vs dedicated is decided by **wiring** — whether `integration_test`
feeds the encoder's output to the model — not by a flag, so call it in
`integration_test` like any encoder but never pass it to the model. Instance
projects: see `element-instances.md`, *Foundation input on an instance project*.

## Step 5 — load_model

```python
prediction_types = [PredictionTypeHandler(name="classes", labels=[...], channel_dim=-1)]

@tensorleap_load_model(prediction_types)
def load_model():
    ...
```

`__main__`:

```python
if __name__ == "__main__":
    model = load_model()
    print(type(model))
```

Validates model type + prediction-type declarations. Does NOT yet validate the
full inference path or that declared types match output count. Return an ONNX
Runtime `InferenceSession` on the same `.onnx` you will push: the platform runs
ONNX only (a Keras model passes this local check but can't be pushed; see
`migrate-to-onnx.md`). Note: called outside
`integration_test`, `load_model()` returns a `ModelPlaceholder` — only
`print(type(model))`; calling `.get_inputs()`/`.run()` on it in `__main__` fails.

## Step 6 — minimal integration_test

Add it as soon as preprocess + min encoders + load_model exist.

```python
@tensorleap_integration_test()
def integration_test(sample_id: str, preprocess: PreprocessResponse):
    x = image_input(sample_id, preprocess)
    model = load_model()
    _ = model(...)  # minimal runtime-correct inference only
```

`__main__`:

```python
if __name__ == "__main__":
    subsets = preprocess()
    train = next(s for s in subsets if s.state == DataStateType.training)
    integration_test(train.sample_ids[0], train)
```

First point mapping-mode validation and `leap_binder.check()` run, and the first
point the run ends with a verdict. Until the loss is in the test it says "not
ready to push" and exits 3: expected at this stage. Keep the body thin (see SKILL.md).

## Step 7 — remaining input encoders

If the model has more inputs than the first pass covered, add the rest, each
called directly then via `integration_test`.

## Step 8 — GT encoder(s)

```python
@tensorleap_gt_encoder(name="classes")
def class_gt(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    row = preprocess.data["records_by_id"][sample_id]
    return row["one_hot_label"].astype(np.float32)
```

Call directly first (is the encoder itself right?), then via `integration_test`
(does the whole path stay mappable + binder-valid?). For an unlabeled path return
`np.array([], dtype=np.float32)`, never `None`.

**Integer labels** (code-loader ≥ 1.0.226): a GT encoder may return an integer
array (`uint8`, `uint16`, `uint32`, `int8`, `int16`, `int32`, `int64`) instead of
float32, the same dtype for every sample. Class indices and segmentation maps
belong in the smallest type that holds them; the platform stores and moves the
GT in that dtype and hands it to the loss, metrics and visualizers unchanged, so
they cast it themselves where they need float:

```python
@tensorleap_gt_encoder(name="mask")
def mask_gt(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
    return load_mask(sample_id).astype(np.uint8)      # class ids 0..C-1, 255 = ignore

@tensorleap_custom_loss("ce")
def ce(logits: np.ndarray, mask: np.ndarray) -> np.ndarray:
    labels = mask.astype(np.int64)                     # index with it; never `1 - mask` on uint8
    ...
```

Below 1.0.226 every GT must be float32.

Return the **same shape for every sample**. A variable count (boxes, keypoints) is
padded to a fixed `MAX_*` taken from the dataset's real maximum, with NaN rows, and
the loss, metrics, visualizers and GT-derived metadata drop the NaN rows. Unequal GT shapes cannot be
batched: the evaluate runs one sample per batch and the engine warns to pad.

## Step 9 — expand beyond the first sample, then optional interfaces

`leap_binder.check()` / `check_dataset()` validate only the FIRST sample. Expand
to several samples that differ. Datasets are often sorted, so the first ids of a
split can all be one class, or all empty images, and a loss that breaks on the
others passes. Pick by whatever makes samples different in this task, from data
`preprocess` already holds, so choosing them loads nothing:

```python
def varied_samples(subset, key, n=4):
    """Up to n ids, each with a different key(sample_id)."""
    picked = {}
    for sample_id in subset.sample_ids:
        picked.setdefault(key(sample_id), sample_id)
        if len(picked) == n:
            break
    return list(picked.values())


if __name__ == "__main__":
    for subset in preprocess():
        if subset.state not in {DataStateType.training, DataStateType.validation}:
            continue
        records = subset.data["records_by_id"]
        # classification: one sample per class
        for sample_id in varied_samples(subset, key=lambda i: records[i]["label"]):
            integration_test(sample_id, subset)
        # detection / segmentation: key=lambda i: min(len(records[i]["boxes"]), 2)
        # gives an empty image, one with a single object, and one with several
```

Catches sample-specific missing files, shape drift, label edge cases, metadata
drift. Then add custom loss / metadata / visualizers / metrics **one at a time**:
define -> call directly if possible -> call from `integration_test` -> rerun -> fix
before adding the next. The **custom loss is required to push** (the platform build
fails without one) even though `check_dataset()` can report `isValid: True` without
it. The `kpi` metric comes next whenever the customer has a KPI (a
classification model always does: see skill.md **KPIs**); metadata / visualizers /
other metrics are optional.

## leap.yaml

Lives at the **repo root**; `entryFile` and every `include` path are relative to
the root. The entry file and `tensorleap_requirements.txt` are at root; the component
modules and `project_config.yaml` are under `tensorleap/`. Run `leap push` from the repo
root.

```yaml
entryFile: leap_integration.py       # at the repo root
pythonVersion: py310        # match the project's runtime (py310/py311/...), not a fixed value
include:
  - leap.yaml
  - leap_integration.py     # entry file (root)
  - tensorleap_requirements.txt  # deps the platform installs with pip (root), not the customer's requirements.txt
  - tensorleap/**           # component modules + project_config.yaml (preprocess/encoders/metrics/...)
  - tokenizer/**            # tokenizer / vocab assets (wherever they live)
  # any extra helper modules the integration imports — under tensorleap/ if you
  # created them; if it imports the customer's existing repo modules, include those
  # paths too (e.g. <pkg>/**.py at the root).
  # NOT the model — it is uploaded to the platform separately, not bundled
exclude:
  - .git/**
  - .concierge/**
```

Include every **code/asset** the integration reads from disk — the component
modules, `project_config.yaml`, tokenizer, labels, helper modules — and declare
`pythonVersion` to match the project's actual
runtime (`py310`, `py311`, …; whatever `code_loader` and the model/runtime deps
support — it is not fixed to 3.10). A locally-readable but un-included file makes
local validation pass while platform parsing fails.

Dependencies ship as a **`tensorleap_requirements.txt`** in `include`: the platform
pip-installs them additively on top of its Linux/aarch64 base image, and never looks at
the customer's `requirements.txt`, which you leave unchanged. Build the list from what the
integration imports at runtime (not the training/dev stack) and let pip resolve the
transitives; do **not** rely on `pyproject.toml`/`poetry.lock` — the platform's poetry
path resolves against the base image's own pyproject, so your deps wouldn't install.
Prefer compatible-release pins (`~=`) over exact patch pins (`==`) so the aarch64 build
finds a wheel, and translate OS-specific deps (`tensorflow-macos` → `tensorflow`, or
`sys_platform` markers).

Do **not** include the **model** (it is uploaded to the platform separately; your
`@tensorleap_load_model` loads it only for local runs / the integration test) or
the **dataset** (it lives on the data volume — either copied there or
runtime-fetched from a remote store — so `preprocess()`/encoders read it from a
config-driven data root rather than a bundled file).

If the integration reads a **remote store**, add its client dep (e.g. `boto3` /
`s3fs`) to `tensorleap_requirements.txt`, and register the store credential as `AUTH_SECRET`
via `leap secrets create` + `leap secrets set` (writes `secretId` into `leap.yaml`
for auto-injection). (`projectId` / `secretId` / `branch` are managed by the
platform.)
