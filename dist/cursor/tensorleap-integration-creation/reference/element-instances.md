# Element instances: analyzing per-object rows, not just per-image rows

Reference for **instance mode** — the optional surface that makes each annotated
element of a sample (a GT box, a mask region, an object) a **first-class row**
on the platform, with its own metrics, metadata, and latent-space position.
Use it when the user's question lives at the object level ("which *defects*
cluster together?", "which *instances* does the model miss?") rather than the
image level.

**Version gate:** requires a server release **≥ 1.6.75** — that is what the
`Element instances` preflight line checks. When DISABLED, skip everything in
this file. The local env additionally needs `code-loader` **≥ 1.0.206** (the
version a 1.6.75 server pins); preflight does **not** check the code-loader
version, so pin it yourself in the project env.

## The row model

The preprocess declares, per sample, how many instances it has and how to mask
each one. The platform then expands the row universe: one row per image **plus
one row per instance**, with flat ids `f"{sample_id}_{instance_id}"`
(0-based). Instance rows are **full rows** — every encoder, metric, metadata
function, visualizer, and built-in latent space runs on them too. An instance
row's input is the **parent's frame** (the instance is defined by its mask; its
built-in latent spaces are pooled from the parent's activations under that
mask), so an image-level visualizer draws an instance row exactly like its
parent — see *Visualizing instance rows*. Three built-in metadata columns tie
the universe together:

| Column | Image row | Instance row |
|---|---|---|
| `builtin_instance_metadata_is_instance` | `"0"` | `"1"` |
| `builtin_instance_metadata_original_sample_id` | own id | **parent** sample id |
| `builtin_instance_metadata_instance_name` | `"none"` | the `ElementInstance.name` |

Join instance rows to their parent via `original_sample_id`, never by parsing
the flat id (a sample id containing `_` breaks the parse).

Incompatible with a **grouped** (nested-`sample_ids`) preprocess and with
**autoregressive integrations** (`@tensorleap_autoregressive_step`) — both
combinations raise at registration. Use **string sample ids**
(`sample_id_type=str`): the masks encoder's validation asserts `sample_id` is
a `str`, so integer-id datasets fail there even though the length encoder
accepts `int`.

## The decorators

### 1. Preprocess — `@tensorleap_element_instance_preprocess`

Replaces `@tensorleap_preprocess`. Takes the two instance encoders as
**arguments**:

```python
@tensorleap_element_instance_preprocess(instance_length_encoder,
                                        instance_mask_encoder)
def preprocess() -> List[PreprocessResponse]:
    ...   # ordinary preprocess body; ids must be scalars (not grouped)
```

- **Length encoder** — see next.
- **Mask encoder** — see §3.
- Optional third argument `instance_metadata_types={...}` — see *Instance
  metadata* below.

### 2. Length encoder

```python
def instance_length_encoder(sample_id: str, preprocess: PreprocessResponse) -> int:
    return count_of_instances(sample_id)      # e.g. this sample's GT boxes
```

Returns how many instances the sample has; the platform then calls the masks
encoder with `instance_id` in `range(k)`. `0` is fine — the sample simply
contributes no instance rows. With a padded GT (see authoring-order Step 8) count
the real rows only, and build the masks from the same rows, so instance `i` is GT
row `i`. The wiring is the **argument position** on the
preprocess decorator (a standalone `@tensorleap_instances_length_encoder("name")`
decorator also exists, but passing the function is what binds it).

### 3. Masks encoder — `@tensorleap_instances_masks_encoder("name")`

```python
@tensorleap_instances_masks_encoder("image")
def instance_mask(sample_id: str, preprocess: PreprocessResponse,
                  instance_id: int) -> Optional[ElementInstance]:
    box = ...                                   # this instance's annotation
    return ElementInstance(
        name=class_name,                        # -> instance_name column
        mask=mask,                              # float32, input-shaped, 1=instance
        instance_metadata={"area": float(a)},   # optional, see below
    )
```

The mask is the instance's spatial footprint on the input; the engine uses it
to build the instance row. Return `None` for an absent instance.

### 4. Instance metrics — `@tensorleap_custom_instances_metric`

Looks like a custom metric (batched `np.ndarray` args + one
`SamplePreprocessResponse` arg) but returns a **dict keyed by instance
position**, each value a `(batch,)` array:

```python
@tensorleap_custom_instances_metric("instance_iou", direction=MetricDirection.Upward)
def instance_iou(y_pred: np.ndarray, preprocess: SamplePreprocessResponse
                 ) -> Dict[int, np.ndarray]:
    ...   # {0: array([...]), 1: array([...]), ...} — one entry per instance
```

Each instance metric lands as one scalar `metrics.<name>` column on instance
rows (no subkeys). Declare `direction` — insights silently default to
`Downward` otherwise. **Call it in `integration_test`** (on the raw prediction
slot plus the `SamplePreprocessResponse`) like any other metric.

It is called on **parent rows only**: `y_pred` and the preprocess are the
parents', and the keys are the instance positions `0..n-1` in the order the
length / masks encoders define — build all three from one helper. The platform
copies each value into its instance row (image rows get NaN). Test it with a
**parent** id; an instance id would only recompute its parent.

### Visualizing instance rows

Every visualizer runs on every row, so a visualizer that should mark the
instance has to tell the two kinds of row apart itself. Take a
`SamplePreprocessResponse` and resolve the row through the mappings:

```python
@tensorleap_custom_visualizer("instance_box", LeapDataType.ImageWithBBox)
def instance_box(image: np.ndarray, preprocess: SamplePreprocessResponse) -> LeapImageWithBBox:
    sid = str(np.atleast_1d(preprocess.sample_ids)[0])
    resp = preprocess.preprocess_response
    parent = (resp.instance_to_sample_ids_mappings or {}).get(sid)   # None -> an image row
    if parent is None:
        boxes = instance_boxes(sid, resp)                            # all of this image's boxes
    else:
        pos = resp.sample_ids_to_instance_mappings[parent].index(sid)
        boxes = instance_boxes(parent, resp)[pos:pos + 1]            # only this instance's box
    ...                                                              # draw `boxes` on `image`
```

`instance_boxes` is the same helper the length and masks encoders use, so
position `pos` is the instance the row stands for. Call the visualizer in
`integration_test` with an image id **and** an instance id.

### 5. Instance custom latent space — `@tensorleap_instance_custom_latent_space`

The instance-level counterpart of the custom latent space. **Dataset-computed
only** (no model-computed variant), called once per instance:

```python
@tensorleap_instance_custom_latent_space(name="object_features")
def object_features(sample_id: str, preprocess: PreprocessResponse,
                    instance_id: int) -> np.ndarray:
    ...                                        # -> (d,) float32, this instance only
```

- **Sparse:** it holds instance rows only — no image row is fabricated, a
  `k == 0` sample contributes nothing. The sample-level insights pass skipping
  it with "no samples in latent space" is **expected**, not an error.
- Never called with `instance_id=None`; `instance_id` is a plain int.
- Same width caps as the sample-level decorator (≤ 4096 hard, > 1024 warns;
  `ndim > 1` returns are flattened with a warning) and it counts toward the
  platform's ≤ 10 custom latent spaces / unique-names budget. It does **not**
  conflict with `custom-latent-space.md`'s "exactly one" rule — that rule
  governs the sample-level space; the instance LS is a separate, likewise
  single, addition.
- Do **not** pass `use_ls_for_analysis` — it is unsupported on an
  instance-aware latent space and silently forced to `False` (with a warning);
  don't copy it over from the sample-level decorator.
- No model output, no sibling model file, no `PredictionTypeHandler`, and no
  `integration_test` binding — registration alone wires it. It needs the model's
  view of the instance? Then compute it from what `preprocess` can reach; if the
  signal must come from activations, that is the sample-level
  (`custom-latent-space.md`) decorator's job instead.
- `check_dataset` **fails by name** if it is registered without *both*
  companions (the masks encoder and the element-instance preprocess) — the
  companions are a hard requirement, not a convention.

## Instance metadata (user-defined, per instance)

Not a decorator — it rides on the masks encoder's return value:

1. Put scalar values (`str`/`int`/`bool`/`float`, never arrays) in
   `ElementInstance.instance_metadata`. Keep the **key set identical across
   instances**; types are locked from the first instance probed.
2. If a value can be `None`, its type cannot be inferred — declare it:
   `@tensorleap_element_instance_preprocess(..., instance_metadata_types=
   {"area": DatasetMetadataType.float})`. The declaration wins on type and
   guarantees the column even when the probed instance lacks the key.
   The `instance_metadata_types` argument exists from **code-loader 1.0.206**
   (the version a 1.6.75 server pins); on 1.0.204–1.0.205 the rest of the
   instance surface exists but metadata types are probe-inferred only, so
   every key must have a real (non-`None`) value on the first probed instance.

Each key surfaces as a `builtin_instance_extra_metadata_<key>` column on
instance rows (declared-but-empty on image rows) — filterable and usable for
coloring exactly like sample metadata. The metadata concept cap from
`metadata.md` applies to the combined set.

## Foundation input on an instance project

`foundation=` on the image input (`authoring-order.md` Step 4, *Foundation
input*) gives an instance project **two** foundation latent spaces: an
image-level one on image rows (SigLIP 2) and an instance-level one on instance
rows (OWLv2, pooled under each instance's mask). Which masks the instance space
uses follows from where the flag sits:

- **On the model's image input** (the usual case): the native masks encoder
  applies as is — the image converted back to pixel values has the model's
  geometry, so the masks already line up. `masks=` here is a `check_dataset` error.
- **On a dedicated foundation input with the native geometry** (the default
  for a dedicated input: the same crop and letterbox, only a different size —
  `authoring-order.md` Step 4, *Dedicated foundation input*): no `masks=`. The
  native masks are resized to the foundation image's H×W, which is exact
  when only the size differs; `check_dataset`'s size warning is expected here.
- **On a dedicated foundation input with its own geometry** (the original image,
  a different crop, no letterbox): pass `masks=` the **function object** of a
  second `@tensorleap_instances_masks_encoder` that returns just the instance's
  H×W mask in the foundation image's coordinates (or `None` when the sample has
  no such instance). Only the mask is used from it; the instance's name and
  metadata come from the native encoder:

  ```python
  @tensorleap_instances_masks_encoder("foundation_image")
  def foundation_mask(sample_id: str, preprocess: PreprocessResponse,
                      instance_id: int) -> Optional[np.ndarray]:
      box = instance_boxes(sample_id, preprocess)[instance_id]   # same helper, same order
      return draw(box, original_hw)                                # the H×W mask only

  @tensorleap_input_encoder(name="foundation_image", channel_dim=-1,
                            foundation=FoundationInput(rgb_range=ImageRange.BYTE, masks=foundation_mask))
  def foundation_image(sample_id: str, preprocess: PreprocessResponse) -> np.ndarray:
      ...
  ```

  Without `masks=` the native masks are used, resized to the foundation
  image when their H×W differs — `check_dataset` warns, and the result is right
  only when the two images differ by size alone. A different crop, letterbox or
  tiling between the native and the foundation image → write the second encoder.

Rules:

- **The enumeration stays shared**: one length encoder, one `instance_id`, so
  instance `i` must be the same object in both masks encoders — build both from
  the one helper the length encoder uses.
- **Only the mask is used** from the foundation encoder, so it returns the bare
  H×W array. Instance identity and metadata (`name`, `instance_metadata`) come
  from the native encoder.
- On the sampled images the mask's H×W must equal the foundation image's (or an
  integer divisor of it); `None` where the native encoder returned a mask is an
  error.
- The element-instance preprocess still takes the **native** masks encoder as
  its argument; the foundation one is bound only through `masks=`.
- Without an element-instance preprocess (a classification project) `masks=`
  is ignored with a warning.

## How insights use the two populations

One insights run sweeps both: a **sample-level pass** (built-in latent spaces,
image clusters) and an **instance pass** (restricted to the pooled built-in
space plus custom instance latent spaces, instance clusters). Instance rows
carry the sample-level losses too, so both metric families can produce
instance-level insights. Image-level and instance-level insights coexist in
the same run; each is tagged with its latent space and population.

## Model predictions as rows

Instance rows here come from the **ground truth**. To add the model's own
predictions — false positives, and with confidence mode its low-confidence
boxes for Label Next and aggressor fixing — add the false-positive encoder on
top of this surface: `false-positive-instances.md`.

## Guardrails

- Both instance encoders **and** the element-instance preprocess, or none —
  `check_dataset` enforces it; don't wire a partial setup.
- Masks and instance LS functions receive the **parent** `sample_id` plus
  `instance_id: int`; never parse the flat row id.
- In a function that gets a `SamplePreprocessResponse` (visualizers, metrics),
  resolve a row with the mappings — `instance_to_sample_ids_mappings.get(sid)`
  for the parent, `sample_ids_to_instance_mappings[parent].index(sid)` for the
  position — not with `sid.split("_")`.
- Instance metadata: consistent keys, scalar values, declare types for
  `None`-able keys.
- Declare `direction` on every instance metric.
- Instance mode multiplies the row count (one row per GT element): mind the
  sample cap in `project_config.yaml` when datasets are instance-dense. The Free
  Tier's 5,000-sample Evaluate cap counts these rows too.
