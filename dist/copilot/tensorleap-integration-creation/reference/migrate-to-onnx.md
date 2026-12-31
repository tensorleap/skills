# Migrating an integration to the ONNX-only platform

From server 1.6.129, Tensorleap runs the uploaded ONNX model as it is, in onnxruntime. It no
longer converts models, so these push options are gone:

| What the integration used | What the platform does now | Migration |
|---|---|---|
| A Keras `.h5`, a Keras `.json` + weights, or a TensorFlow SavedModel (`.tar.gz` / directory with `saved_model.pb`) | The push fails: `Only ONNX models are supported. Export your model to ONNX and push again.` | **A** below |
| `leap push --transform-input` on an ONNX model | The push fails: `--transform-input is not supported: Tensorleap now runs your ONNX model as exported. …` | **B** below |
| Custom Keras layers (`@tensorleap_custom_layer` / `leap_binder.set_custom_layer`) | Ignored, with a warning | **C** below |
| `@tensorleap_load_model` returning a Keras model | code-loader still accepts it locally, but the platform never runs it | **A**, step 4 |
| Training, pruning, Grad-CAM heatmaps in sample analysis | Removed from the platform | Nothing to change in the integration |

Versions pushed before the change don't evaluate on an upgraded server: every
project needs a new push. Push the migrated integration as a **new version**
(`-n <name>`), not over the old one, so the old results stay readable.

## Spotting an integration that needs migration

Check all of these before any other step. Any one of them is enough:

- the model file the integration loads or the push used is `.h5`, `.keras`,
  `.json`, `.pb`, a SavedModel directory, or a `.tar.gz` without an `.onnx`
  inside;
- `@tensorleap_load_model` imports `keras` / `tensorflow` or returns
  `tf.keras.models.load_model(...)`;
- `--transform-input` appears anywhere: a README, `Makefile`, CI file, shell
  script, notes, or the user's description of how they push;
- an input encoder returns a channel-last array (e.g. `(H, W, 3)`) while the
  ONNX input the loader opens is channel-first (`[N, 3, H, W]`). Read the
  ONNX shapes with `onnxruntime.InferenceSession(path).get_inputs()`. This is
  the case even when nobody remembers the flag: without `--transform-input` the
  old platform would have rejected the mismatch;
- `@tensorleap_custom_layer` or `leap_binder.set_custom_layer` is in the code.

If none of these apply, the integration needs no migration: run the run loop
and push as usual.

Migrate in the order A → B → C, then run the full run loop (`tl_check.py`) and
the batch-truth check (`authoring-order.md` Step 3) on the exact `.onnx` you
will push.

## A. Export a Keras / TensorFlow model to ONNX

1. **Install the exporter in the project environment only** (not in
   `tensorleap_requirements.txt`: the platform never needs it): `tf2onnx` with the
   TensorFlow version the model was saved with. Exporting is a one-time local
   step.
2. **Export with a dynamic batch** and opset 17:
   ```python
   import tensorflow as tf, tf2onnx
   model = tf.keras.models.load_model(H5_PATH, compile=False,
                                      custom_objects=CUSTOM_OBJECTS)   # {} if none
   spec = [tf.TensorSpec((None,) + tuple(i.shape[1:]), i.dtype, name=i.name.split(":")[0])
           for i in model.inputs]
   tf2onnx.convert.from_keras(model, input_signature=spec, opset=17, output_path=ONNX_PATH)
   ```
   For a SavedModel: `python -m tf2onnx.convert --saved-model <dir> --opset 17 --output <model>.onnx`.
   For a Keras `.json` + weights: `tf.keras.models.model_from_json(open(json_path).read(), custom_objects=...)`,
   then `model.load_weights(...)`, then `from_keras` as above.
   Keras models are channel-last, and tf2onnx keeps that layout at the ONNX
   inputs and outputs, so the encoders need no change. Do **not** add
   `--inputs-as-nchw`.
3. **Prove the ONNX matches the original** on a few real samples (not zeros),
   with the integration's own encoders:
   ```python
   import numpy as np, onnxruntime as ort
   sess = ort.InferenceSession(ONNX_PATH)
   x = np.stack([input_encoder(i, preprocess_response) for i in sample_ids[:4]])
   ref = model(x, training=False)
   ref = [ref] if not isinstance(ref, (list, tuple)) else ref
   out = sess.run(None, {sess.get_inputs()[0].name: x})     # feed every input if there are several
   assert len(out) == len(ref)
   for o, r in zip(out, ref):
       np.testing.assert_allclose(o, np.asarray(r), rtol=1e-3, atol=1e-4)
   ```
   Check the **output order** too: Tensorleap binds `PredictionN` to ONNX
   output `N` and model input `N` to ONNX input `N`. If tf2onnx changed the
   order, re-export with the right `input_signature` order or reorder
   `prediction_types` to match. A mismatch is a broken export: fix it before
   going on, never by editing the metrics to fit.
4. **Switch `@tensorleap_load_model` to the `.onnx`**, returning an
   `onnxruntime.InferenceSession`, so local runs test the same file the
   platform runs:
   ```python
   @tensorleap_load_model(prediction_types)
   def load_model():
       import onnxruntime as ort
       return ort.InferenceSession(ONNX_PATH)
   ```
   In `@tensorleap_integration_test` replace `model(x)` / `model.predict(x)`
   with `model.run(None, {model.get_inputs()[0].name: x})[i]`. Remove
   `tensorflow` / `keras` from `tensorleap_requirements.txt` unless the integration
   code still imports them (a custom loss written with `tf` ops still works: the
   platform passes numpy arrays and converts a returned tensor to numpy).
5. Keep the original Keras file where it was. Push the `.onnx` with `-m`.

## B. Replace `--transform-input`

What the flag did: for **every** model input and output of rank 3 or more
(batch included), it moved axis 1 to the end. So the encoders fed NHWC to an
NCHW model, a segmentation output `(N, C, H, W)` arrived as `(N, H, W, C)`, a
YOLO output `(N, 84, 8400)` arrived as `(N, 8400, 84)`, and a sequence input
`(N, T, F)` was fed as `(N, F, T)`. A rank-1 output `(N,)` arrived as `(N, 1)`.
Rank-2 tensors such as `(N, classes)` were left alone. The rest of the
integration (prediction types, losses, metrics, visualizers, metadata, custom
latent space) was written against those layouts.

There are two ways to migrate. **Use B1 unless the user asks for B2.** It
keeps every function and every result as it was, and old and new versions stay
comparable.

### B1 (default): wrap the ONNX so it keeps the old layouts

```
<env-python> <scripts>/onnx_channel_last.py model.onnx model_channel_last.onnx --dry-run
<env-python> <scripts>/onnx_channel_last.py model.onnx model_channel_last.onnx
```

`<scripts>` is this skill's scripts directory, the one `run_integration.sh` and
`tl_check.py` run from.

It adds a `Transpose` after each rank ≥ 3 input and before each rank ≥ 3
output (and an `Unsqueeze` on each rank-1 output). These are exactly the
changes `--transform-input` made. Names and order of inputs and outputs stay
the same. The dry run prints each input and output with what will change:
compare it with what the encoders return and what the metrics expect. It needs
`onnx` in the project environment (a local tool, not a runtime dependency).
Then:

1. point `@tensorleap_load_model` at `model_channel_last.onnx`;
2. run the batch-truth check and the run loop: encoders, predictions and
   metrics now line up without other edits;
3. push `model_channel_last.onnx` with `-m`, and say in the integration report
   that it is the original model with layout transposes added, and which
   script made it.

A model over the 2 GB protobuf limit comes out as `.onnx` + external data:
push both together as a `.tar.gz` (`tar czf model.tar.gz model_channel_last.onnx model_channel_last.onnx.data`).

### B2: move the integration to the exported layouts

Choose this when the user wants the model unchanged, or when the original
repo's own pipeline is channel-first anyway. Change every place that touched a
transformed tensor, using the dry-run list above as the checklist:

- **input encoders**: return the ONNX input layout (`np.transpose(img, (2, 0, 1))`
  for an image) and set `channel_dim=1` (and `frame_dim` if used, counted on
  the new layout);
- **`foundation=`**: `rgb_channels` index along the new channel axis;
- **input visualizers**: transpose back to `(H, W, C)` before `LeapImage`;
- **`PredictionTypeHandler.channel_dim`** for every transformed output;
- **losses, metrics, visualizers, metadata, custom latent space** that read a
  transformed output: index along the exported axes (e.g. YOLO `(84, 8400)`
  per sample instead of `(8400, 84)`), and drop the extra `[:, 0]` a rank-1
  output used to need.

Then the run loop, as usual. Compare a few per-sample metric values with the
last good version of the old integration: they must be equal (up to float
noise). A difference means a layout was missed.

## C. Custom Keras layers

ONNX already contains every op, so a custom layer registration does nothing
now. Remove `@tensorleap_custom_layer` / `leap_binder.set_custom_layer`. For
the export (A, step 2), pass the classes in `custom_objects` so Keras can load
the model. If tf2onnx then fails on an op inside a custom layer, rewrite that
layer's `call` with standard TensorFlow ops, or export the original framework's
model to ONNX directly (e.g. `torch.onnx.export` when the Keras model was
itself converted from PyTorch). If a custom layer carried a custom latent space
(`custom_latent_space_attribute`), rebuild it as a model-output custom latent
space (`custom-latent-space.md`).

## Done check for a migration

- The pushed model is an `.onnx` (or an ONNX `.tar.gz`), and `load_model`
  returns an `onnxruntime.InferenceSession` on that same file.
- No `--transform-input` in any push command, script or doc the integration
  ships; no custom layer registrations.
- The batch-truth check passes on the pushed file.
- Per-sample outputs match the original model (A, step 3) or the last good
  version (B2).
- The integration report says what was migrated: which of A, B1/B2 or C, and
  the model file that was pushed.
