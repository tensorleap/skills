---
name: tensorleap-integration-creation
description: Use when writing or fixing a Tensorleap integration in the decorator style — leap_integration.py / leap.yaml, @tensorleap_preprocess, input/GT encoders, @tensorleap_load_model, @tensorleap_integration_test — or when debugging code-loader validation errors, exit-table rows, batch-dimension warnings, or check_dataset() failures. Also use when pushing a new version to Tensorleap (`leap push`), re-running an evaluation, or waiting for a push or evaluation to finish. Also use when migrating an integration made before the platform became ONNX-only (a Keras .h5 / SavedModel model, `leap push --transform-input`, custom Keras layers). Drives a progressive author -> run -> read -> fix loop and keeps the integration runnable at every step.
---

# Writing a Tensorleap integration

You are authoring `leap_integration.py` (the decorator-based style), not the
legacy `leap_binder.py` registration script. **File layout: keep
`leap_integration.py` and `leap.yaml` at the integration repo ROOT — the
Tensorleap tooling requires them there — and put every other file you create
(`preprocess.py`, `encoders.py`, `metrics.py`/`metadata.py`/`visualizers.py`,
`project_config.yaml`, `integration-report.md`) under a `tensorleap/`
subdirectory** so they don't clutter the customer's repo root. The integration's
own dependency list, `tensorleap_requirements.txt`, also sits at the **root** (the
tooling detects it there); the customer's `requirements.txt` is never touched
(see Guardrails). `entryFile: leap_integration.py` and the
`include` paths in `leap.yaml` are relative to the root. Because the components
live in `tensorleap/`, the entry file adds that dir to `sys.path` so its bare
imports resolve:
```python
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tensorleap"))
from preprocess import preprocess   # tensorleap/preprocess.py
```
Run through the project's Python environment (agreed in Step 0 — pyenv + poetry by
default), with a locally materialized `.onnx` model. Run the run-loop and
`leap push` **from the repo root** (where `leap_integration.py` / `leap.yaml`
live).

## What Tensorleap is (and what that implies)

Tensorleap is an **inference-only** analysis platform: it loads a *pre-trained*
model and runs it over your data to visualize predictions and compute metrics.
No training happens here. That shapes the whole integration:

- `@tensorleap_load_model` is **mandatory** in every integration.
- The model returns raw predictions (e.g. logits). Softmax, decoding,
  thresholding, and other postprocessing belong in visualizers/metrics — never
  baked into the model or the integration test. If the customer's model already
  ends in a softmax, keep it, and apply no softmax again in the loss, metrics or
  visualizers.
- **How files reach the platform — anything else is invisible at runtime.** A
  file the integration reads at runtime is available only if it is (a) listed in
  `leap.yaml`'s `include` (bundled with the code), or (b) placed in the Tensorleap
  **data volume**; a path that is neither is not accessible, even though it exists
  locally. The **model is the exception**: it is uploaded to the platform
  *separately* (its own upload), so it goes in **neither** — do **not** bundle it
  in `leap.yaml`. `@tensorleap_load_model` loads the model only for local runs /
  the integration test; on the platform the model comes from the separate upload
  and your loader body is not run (its declared `prediction_types` still are).
  Convention: the **dataset** → data volume (read from a *config-driven* path,
  never hardcoded); the **model** → separate upload; every **other** asset the
  integration reads from disk → `leap.yaml`.
- **Remote data (fetched, not bundled).** If the dataset lives in a store the
  *server* can reach (e.g. S3) and fetching beats bundling it, read it directly
  from `preprocess`/encoders — but **cache each fetched file inside the data
  volume** (config-driven path) and reuse the cached copy when present, so repeated
  runs (and code_loader's in-run re-invocations) don't re-download. If access needs
  a credential, read it from the **`AUTH_SECRET`** env var — register it with `leap
  secrets create` and attach it with `leap secrets set` (writes `secretId` into
  `leap.yaml`); it is auto-injected into platform jobs, so **export it yourself for
  local runs**. Prefer sourcing the value from a **local credentials file** the
  user points you at rather than pasting it into the session (see **Credentials**
  under Data delivery). Gate only the download, not cached reads. Full row-by-row
  detail (local vs remote server, copy vs lazy-cache) is in **Data delivery** below.

## Operating principle: run autonomously; ask only when blocked

**Relay leap's next steps.** When a `leap` command you run ends with a next-step
paragraph (it starts `Next,`, `Then,` or `When the evaluation finishes,`), show
that text to the user word for word, also when you redirected the output to a
file: it is written for them.

**Never wait for license activation before the push.** A new Free Tier server
stays locked until the user presses **Activate my license** in the email
Tensorleap sent them (it can take up to 30 minutes after online signup to
arrive). While it is locked, sign-in, `leap auth whoami` and `leap server info`
work, and the server refuses everything else with "You have yet to activate your
Tensorleap license…". Writing the integration and running it locally need none
of that, so start right away. If `leap auth whoami`'s `License:` line says
`not activated`, tell the user once to press the button while you work, and keep
going. A server call you would make before the push that is refused this way
(e.g. `leap secrets create`) moves to Deploy: keep working locally (export
`AUTH_SECRET` yourself) and make the call at Deploy, step 3. Only the push waits
for activation (Deploy, **License not activated**).

Drive the work forward on your own as far as you can (the exception is signing
the CLI in, which only the user can do: see **Signing the CLI in**). **Infer configuration from
the repo and the environment before asking** (the data store and load code,
dependencies, label semantics, a *local* data volume via `leap server info`,
etc.), and **use anything the user already supplied proactively** — in the
prompt, a config file, or the repo — without re-asking for it. Some settings
genuinely **cannot** be obtained autonomously — most notably the **remote data
volume when running against a remote server** (a local `leap server info` can't
reach it) — and must come from the user.

**Ask the user for an important config setting (remote data volume, credentials,
bucket URI, topology, …) only when you are actually *blocked* on it and could not
obtain it yourself and it wasn't provided.** Don't front-load a questionnaire at
the start: defer each ask to the exact step that needs the value (e.g. the remote
volume at the data-root switch before push; store credentials when a fetch first
needs them). When you must ask, ask for the specific missing piece, then continue
autonomously. This keeps the run hands-off unless a genuine blocker requires the
user.

## Signing the CLI in

Signing in is the one step only the user can do, so it comes before everything
else: before what they asked for, and before "drive the work forward on your
own" above. Do this whenever a command says `Not signed in`, or stops at
`Enter the API URL` with `EOF`. Don't look for API keys, passwords or config
files, and don't ask the user to run the login.
`<url>` is the server: the URL in that message or preflight's, `http://localhost:4589`
for a local install, otherwise ask the user for their remote server's URL.

1. Start `leap auth login <url> --non-interactive < /dev/null` as a
   **background** command. It tries to open the sign-in page in the user's
   browser, prints the page's link, and waits up to 5 minutes for the user to
   sign in.
   **VS Code (GitHub Copilot):** run exactly this command with your terminal
   tool in `mode: async` — no `&`, no `nohup`, no `sleep` or `jobs` after it,
   not detached. Those make the shell end at once, the login is orphaned, and
   nothing wakes you when the user signs in.
2. Read its first lines (a few seconds after it starts) to get the link.
3. **Your next message is the link**, even if the browser seemed to open: it
   may have opened on another machine or not at all. Reply with the link on its
   own line and one sentence: I tried to open the sign-in page in your browser;
   if you don't see it, open this link and sign in. I'll continue by myself.
   The user can't see your tool output, so this message is the only sure way
   the link reaches them. Run no other tool before sending it.
4. **End your turn right after that message.** Don't wait for the login in this
   turn, poll it, or prepare the next step. The login keeps running, and your
   assistant wakes you when it exits. If the user writes first, run
   `leap auth whoami`: signed in → go on; not yet → give them the link again.
5. When you're woken: `Saved credentials` → go on with what the user asked.
   `failed to get API key: timeout` (no sign-in within 5 minutes) → step 1
   again, and send the new link.

**Under Codex**, run the login in the
**foreground** instead, as the bare command
`leap auth login <url> --non-interactive`, outside the sandbox (the `leap`
rule from `leap mcp config codex` allows that; without the rule, ask for
escalation). In the sandbox it
has no network and exits right after printing the link. Show the user the
link (I tried to open the sign-in page in your browser; if you don't see it,
open this link), tell them they have 5 minutes to sign in, and wait for that
command until it prints `Saved credentials`. Never ask the
user to type `! leap auth login …` into your prompt: it has no keyboard input
there and dies with `EOF`. On `unknown flag: --non-interactive` (an older CLI),
ask the user to run `leap auth login <url>` in their own terminal instead.

**After `Saved credentials`** (either way), call `tl_status` once: it connects
the Tensorleap tools to the server you just signed in to. Then call
`tl_list_projects`. It answers → say nothing about it and go on. It is not
among your tools, or the call says the tool is not found → your assistant did
not pick up the new tools, even if `tl_status` says they are there: before
anything else, tell the user to reload now, with their assistant's step, which keeps
this chat (Codex: `/quit`, then `codex resume --last`; Cursor CLI: exit, then
`cursor-agent resume`; VS Code: the four VS Code steps in Deploy step 8,
which start a new chat; any other assistant: restart it), and end your turn. No
Tensorleap tool at all → skip this check.

## Starting point: usually an existing repo

The classic activation is **inside the customer's existing repo** (or one the user
points you to) whose task is to *become* a Tensorleap integration. **Infer from
that repo before asking** — it typically already contains what the integration
needs:

- the **data store** (local paths vs a remote bucket/index) and the code that
  lists/loads data → informs the Data delivery row;
- the **preprocessing / transforms**, **label handling**, and any existing
  **metrics / metadata / loss** logic → reuse these in the decorated components
  rather than reinventing them (existing per-sample attributes are the first
  metadata source; see `reference/metadata.md`);
- the **dependencies** (`requirements.txt` / `pyproject.toml` / imports) → the
  starting point for the integration's environment.

Only when the skill is activated **without** such a repo, or a specific detail
genuinely can't be determined from it, **ask the user** for that piece — data
location and credentials, the model file, preprocessing/label semantics, etc. Do
not silently guess a detail the repo doesn't establish.

## Existing integrations: migrate to ONNX first

From server 1.6.129, Tensorleap runs the uploaded `.onnx` as it is. It no longer converts Keras
`.h5` / `.json` / TensorFlow SavedModel models, `leap push --transform-input`
is refused, and custom Keras layers are ignored. When the repo **already has an
integration** (or you are fixing one), check it against the list in
`reference/migrate-to-onnx.md` (**Spotting an integration that needs
migration**) before any other change. If it needs migration, do that first,
following the reference:

- **Keras / SavedModel model** → export to ONNX with a dynamic batch, prove the
  outputs match the original on real samples, and make `@tensorleap_load_model`
  return an `onnxruntime.InferenceSession` on that file.
- **`--transform-input`** → by default keep every function as it is and push a
  wrapped model that has the old layouts (axis 1 moved last on every rank ≥ 3
  input and output, rank-1 outputs as `(N, 1)`):
  ```
  <env-python> ~/.copilot/skills/tensorleap-integration-creation/scripts/onnx_channel_last.py model.onnx model_channel_last.onnx --dry-run
  <env-python> ~/.copilot/skills/tensorleap-integration-creation/scripts/onnx_channel_last.py model.onnx model_channel_last.onnx
  ```
  Move the encoders, prediction types, metrics and visualizers to the exported
  layouts instead only when the user asks for it.
- **Custom Keras layers** → remove the registration.

Then run the run loop and the batch-truth check on the file you will push, and
push it as a **new version**. Versions pushed before the upgrade don't evaluate,
so every project needs this push. Say in the integration report what was
migrated.

## Project layout

Split the integration into these files rather than one monolith — it keeps each
component reviewable and the entry file thin. **`leap_integration.py` and
`leap.yaml` sit at the repo ROOT** (the tooling requires them there); **the
component modules and `project_config.yaml` go under `tensorleap/`** so they don't
clutter the customer's repo:

- **`leap_integration.py`** *(repo root)* — entry file; adds `tensorleap/` to
  `sys.path`, imports the component modules below, and holds
  `@tensorleap_load_model` + `@tensorleap_integration_test` and the `__main__` run
  harness.
- **`leap.yaml`** *(repo root)* — the **platform manifest** (a *different* file
  from `project_config.yaml`): `entryFile: leap_integration.py`, `pythonVersion`,
  the `include` list (which lists `tensorleap/**`), `projectId`/`secretId`/`branch`.
  Required to push the integration to the platform; it is config *for the
  platform*, not read by your Python code.
- **`tensorleap_requirements.txt`** *(repo root)* — runtime deps the platform
  pip-installs (built additively; see Guardrails). The platform build uses it
  instead of `requirements.txt`, so the customer's own file stays as it is.
- **`tensorleap/project_config.yaml`** — every constant/config **your integration
  code** reads: data root, directory names and other paths, the **sample limit**,
  and any flags or constants used by project logic/computations. **No secrets** —
  those live in the `leap secrets` / `AUTH_SECRET` flow (see "Remote data" above).
  Loaded once and shared by the component modules (resolve its path relative to the
  module's own `__file__`, since it sits alongside them in `tensorleap/`).
- **`tensorleap/preprocess.py`** — `@tensorleap_preprocess`.
- **`tensorleap/encoders.py`** — all input and GT encoders.
- **`tensorleap/metrics.py`**, **`tensorleap/metadata.py`**,
  **`tensorleap/visualizers.py`** — the matching optional components, one concern
  per file. **`metrics.py` holds the custom loss** (`@tensorleap_custom_loss`) as
  well as custom metrics — loss and metrics are the same shape of per-sample
  function, so they live together.
- **`tensorleap/latent_space.py`** — the one custom latent space, when it is
  added (see **Optional surfaces**), plus the small script that writes the
  sibling model file exposing its layer.
- **`tensorleap/instances.py`** — the element-instance surface, when instance
  mode is used (see **Optional surfaces**): the instance length + masks
  encoders, instance metrics, and the instance custom latent space; and the
  false-positive encoder with its empty GTs, when it is added.

The `tensorleap/` component files must be covered by `leap.yaml`'s `include` (e.g.
`tensorleap/**`), along with `leap_integration.py` and `tensorleap_requirements.txt` at root.
Validation still fires from running the entry file, so the run loop below is
unchanged — it exercises the imported decorators.

## The one rule that drives everything

**Validation fires when a decorated function is *called*, not when it is
defined.** A decorator can exist in the file and still report as "missing"
because nothing exercised it. Therefore the integration must be **run
constantly**, and `leap_integration.py` is not just a file name — it is a
*progressive validator* for your own work.

This makes the run loop below non-optional. Do not batch up edits and run once at
the end; you lose the ability to tell which change caused which failure.

## The run loop (do this after every meaningful edit)

```
1. RUN     ~/.copilot/skills/tensorleap-integration-creation/scripts/run_integration.sh
           (runs `leap_integration.py` at the repo root through the project env —
            `poetry run` by default, or `--python <interpreter>` — from the repo root;
            the exit-status table only prints when the entry file is named
            exactly leap_integration.py)

2. READ    the output in this priority order; STOP at the first problem:
             a. uncaught exception / "Script crashed ... crashed at function '…'"
                -> fix THAT function before trusting any later row
             b. "Warnings (Default use. It is recommended to set values explicitly)"
                -> make the warned value explicit (state=, channel_dim=,
                   prediction_types=, direction=)
             c. the RESULT line (it follows the exit status of the run)
                -> exit 3 "integration incomplete, NOT ready to push. Next: X":
                   the run was clean, but mandatory part X is not in the
                   integration test yet. Add X next. This is the normal state
                   while you build the integration one interface at a time.
                -> exit 0 "ready to push": every mandatory part ran in the
                   integration test (the status table shows each row), and
                   tl_check.py, which the script then runs with an empty home
                   folder like the platform job, passed.
                -> exit 4 "NOT ready to push": the parts all ran, but the data
                   check failed: the dataset side is invalid, or it downloads
                   its data into the home folder (a library cache such as
                   ~/.keras), which the platform job starts without. Put the
                   data in the data volume and read it from data_root.
                -> any other exit: the run failed (a. or the table above).

3. FIX     address only the earliest failure. Re-running surfaces the next one.

4. REPEAT  run again before doing anything else.

GATE       Do NOT author the next interface until the current stage's row is
           exercised and no mandatory errors remain. One interface at a time.
           Do NOT push until the RESULT line says "ready to push" (exit 0)
           AND the **Real-sample check** below passes.
```

> The bundled scripts (`~/.copilot/skills/tensorleap-integration-creation/scripts/run_integration.sh`, `~/.copilot/skills/tensorleap-integration-creation/scripts/tl_check.py`) live
> in this skill's own directory and take the **integration repo root** (where
> `leap_integration.py` / `leap.yaml` live) as their first argument (default:
> current directory). Run them from the repo root, or pass its path explicitly.

**Keep an `integration-report.md` (in `tensorleap/`).** As you author,
**log every issue you hit** — the failing signal, what caused it, and how you
resolved it (or that it's still open, e.g. data that can't be verified on a remote
volume, a missing dependency, an ambiguous model contract). Append as you go
rather than reconstructing at the end. This is the artifact the user can hand to
the Tensorleap team when something needs their help, so make each entry
self-contained: the exact error text and the file/interface it came from.

For "is it actually done?" decisions, use **both** checks — they cover different
scopes:

- **`check_dataset()` (structured) — dataset side only:** preprocess, input/GT
  encoders, metadata. Trust it over the exit table *for these* — the table can show
  stale crosses when a later dataset interface is what's actually broken.
- **Exit table (from `integration_test`) — the dataset<->model connections:**
  `load_model`, `custom_loss`, and any metric/visualizer that consumes model
  predictions. `check_dataset()` never loads the model, so it is **silent** on
  these — a `❌` here is real even when `check_dataset()` reports `isValid: True`.

## Preflight gate (run before authoring)

Before writing anything, run the bundled check-only gate from the integration
repo root:

```
~/.copilot/skills/tensorleap-integration-creation/scripts/preflight.sh        # CLI defaults to `leap`; set TL_CLI=leapdev to override
```

**Under Codex**, run it as `bash <this skill's absolute dir>/~/.copilot/skills/tensorleap-integration-creation/scripts/preflight.sh`,
exactly that, with nothing before or after it (no `VAR=…`, `cd …`, `&&`, `|` or
redirection). The rule from `leap mcp config codex` then lets it run outside the sandbox
without asking. Inside the sandbox it cannot reach the server, so it checks nothing and prints
the command to run instead (exit 7): run that before asking the user anything.

It verifies the platform prerequisites that need **no Python environment** (so it
runs before the project env exists): the CLI is on PATH, which **server topology**
the CLI points at (local vs remote — see the decision below), and — for a
**local** server — that it is running, a data volume is configured, and you are
authenticated. It **only checks** — it never installs, authenticates, starts a
server, or configures anything. React to its exit status:

**Deciding server topology.** Resolve local vs remote in this order:
1. **The user explicitly stated their topology in the prompt** → that wins in
   **every** case, regardless of the URL. Said **remote** → run the gate with
   `TL_TOPOLOGY=remote` (they may reach it through a port-forward that looks
   local) and follow the remote flow. Said **local** → run with
   `TL_TOPOLOGY=local`; the URL-based guesses (rules 2–3) and the remote question
   are skipped, and a missing local server is a plain blocker (install/start it).
2. **The `API Url` host in `leap auth whoami` is anything other than `localhost`**
   (`127.0.0.1` / `::1` / `0.0.0.0` count as local) → **remote**.
3. **The host is `localhost` (any port)** → the gate probes `leap server info`,
   because a localhost URL alone can't prove there's a *local* server (a
   port-forward to a remote one looks identical):
   - **No server answers** (any port) → **ambiguous (exit 6)**: could be a remote
     server reached via a port-forward — which can bind **any** local port — or no
     server installed here. Ask whether it's installed remotely; route to remote
     or tell the user to install it.
   - **A server answers on a non-`4589` port** → **ambiguous (exit 5)**: local
     server on a custom port, or a live remote port-forward. Ask, then re-run with
     `TL_TOPOLOGY=local`/`remote`.
   - **A server answers on `4589`** (or unspecified) → **local**.

- **Blocker (exit 2)** — either the CLI is missing (checked before topology is
  known), or — **only when `whoami` points at a local server** — that local server
  responds but **has no data volume** configured. (A local server that does *not*
  respond is treated as ambiguous — exit 6 below — not a hard blocker.) These
  checks never fire for a remote server (that path exits 4 first). **Relay the
  printed guidance to the user and STOP.** Do **not** install the CLI, start the
  server, or configure the volume yourself.
- **Setup: not authenticated (exit 3)** — sign the CLI in yourself: follow
  **Signing the CLI in** above, then re-run preflight.
- **Remote server (exit 4)** — *not* an error. The CLI is pointed at a remote
  server. **Ask the user whether they want to work remotely** (they may have both
  a local and a remote server; the CLI is currently pointed at the remote one).
    - **No** → tell them to re-point the CLI at the local server (reconfigure
      `apiUrl` / re-auth), then re-run preflight.
    - **Yes** → follow the **remote flow**, staying autonomous (see *Operating
      principle*): **use any remote volume path / creds the user already gave**.
      The remote data volume **cannot be inferred locally** — a local
      `leap server info` can't reach the remote server — so the **user must supply
      it** (they can obtain it by running `leap server info` **on the remote host**
      and pasting its `datasetvolumes`). **Defer each ask to the step that needs
      it** (the remote volume at the **data-root switch before push**; store
      credentials when a fetch first needs them, via `leap secrets` /
      `AUTH_SECRET`), and don't re-ask for anything already provided. Then pick the
      data-delivery row (see **Data delivery** below) and remember the **local data
      subset** the local test needs.
- **Ambiguous topology (exit 5)** — a server **answers** at `localhost` on a
  non-`4589` port, which could be a local server on a custom port *or* a live
  remote server reached via port-forwarding. **Ask the user which it is**, then
  re-run the gate with the answer:
    - **Local** → `TL_TOPOLOGY=local ~/.copilot/skills/tensorleap-integration-creation/scripts/preflight.sh` (runs the
      local server/volume checks).
    - **Remote** → `TL_TOPOLOGY=remote ~/.copilot/skills/tensorleap-integration-creation/scripts/preflight.sh`, then follow
      the **remote flow** above.
- **No local server (exit 6)** — the URL is local (`localhost`, **any port**),
  topology was **derived** (the user did *not* explicitly say local/remote), but
  `leap server info` reports nothing running/installed. Ambiguous: it may be a
  **remote server reached via a port-forward** (which can bind **any** local port,
  not just 4589), or simply **no server installed here**. **Ask the user whether
  the Tensorleap server is installed remotely**:
    - **Yes (remote)** → ensure the CLI points at a **reachable** remote endpoint
      (the remote URL, or a live port-forward on whatever port — re-point/re-auth
      if the current URL is dead), then re-run
      `TL_TOPOLOGY=remote ~/.copilot/skills/tensorleap-integration-creation/scripts/preflight.sh` and follow the **remote
      flow** above.
    - **No** → the local server must be installed/started (`leap server run`).
      **Relay that guidance and STOP** — do not install or start it yourself.
  - **Exception:** if the user **explicitly said local** (`TL_TOPOLOGY=local`),
    the explicit choice wins — a missing server is a plain **blocker (exit 2)**,
    "install/start your local server," with **no** remote question asked.
- **OK (exit 0)** — the local platform is ready. Continue to the Python
  environment and `code_loader` setup in Step 0 below; those need the env to
  exist, so preflight deliberately leaves them to the skill.

**Custom latent space gate.** The custom latent space step needs a server
release **newer than 1.6.85**. On a local server, preflight prints a
`Custom latent space` line: **DISABLED** (version ≤ 1.6.85 or unreadable) →
**skip the custom latent space step entirely** — no `@tensorleap_custom_latent_space`,
no sibling model file, no extra model output. On a remote server, apply the
same rule to the `version:` line of the remote `leap server info` the user
pastes; if no version is available, treat it as DISABLED.

**Element instances gate.** Instance mode (see Optional surfaces and
`reference/element-instances.md`) needs a server release **≥ 1.6.75**.
Preflight prints an `Element instances` line under the same rules as the
custom-latent-space gate (unknown version = DISABLED); when DISABLED, skip the
whole instance surface — no element-instance preprocess, instance encoders,
instance metrics, or instance custom latent space. Preflight checks only the
server release; the local env must separately have `code-loader` **≥ 1.0.206**
(the version a 1.6.75 server pins) — pin it in the project env.

**Global KPIs gate.** A KPI returned as `GlobalKpiElement` rows (see **KPIs**
under Optional surfaces) needs a server at skills level **≥ 4**. Preflight
prints a `Global KPIs` line from `leap version -o json` (`serverLevel`), for a
local and a remote server alike; an unknown level = DISABLED. When DISABLED,
add no `GlobalKpiElement` key. Preflight checks only the server; the local env
must separately have `code-loader` **≥ 1.0.223** — pin it in the project env.

**Version comparison gate.** The comparison after an evaluation (Deploy, step 7)
needs a server at skills level **≥ 6**. Preflight prints a `Version comparison`
line the same way; an unknown level = DISABLED.

## Data delivery (how the dataset reaches the code)

The dataset must end up readable from a **config-driven data root** (never
hardcoded) — but *how* it gets there depends on the **server topology** (local vs
remote, from the Preflight gate) and **where the data currently lives**. There are
two delivery strategies:

- **Volume** — the data sits as files on the data volume; encoders read a
  filesystem path under the data root.
- **Lazy-cache** — for a **remote store** (S3, Elasticsearch, …): `preprocess`
  lists the data and stores a **pointer per sample** (not bytes); each encoder
  resolves the pointer to a cache path under the data root and **downloads-on-miss
  into the volume** (see "Remote data"), so steady state is local reads. *Eager
  one-shot* is the small/convenient variant — pull everything up front when the
  dataset is small or has a convenient one-shot API where lazy-caching is
  non-trivial (e.g. Ultralytics, MNIST).

Pick the row, then act:

| # | Server | Data is… | Data delivery | Skill action | Verify present? |
|---|--------|----------|---------------|--------------|-----------------|
| 1 | Local  | Local path | Volume | detect existing project folder → if none, ask whether data is a local path (this row), a remote store (row 3), or on a remote volume (row 4) → for a local path, copy in | ✅ emptiness gate |
| 2 | Local  | Already on volume | Volume | detect & **reuse**, point config, don't copy | ✅ emptiness gate |
| 3 | Local  | Remote store (S3/ES/…) | **Lazy-cache** into local volume (eager if small/convenient) | infer fetch logic from the repo; `preprocess` lists→pointers; encoder downloads-on-miss; config root = local volume; creds only when a fetch needs auth (defer, don't front-load) | ✅ list the store |
| 4 | Remote | Pre-staged on volume | Volume | remote volume path **can't be inferred locally** — user supplies it (via `leap server info` **on the remote host**) unless already given; point **platform** config at it; **never copy**; ask user to **manually download a few images** to a local dir for the local test (1/split *not* enforced here) | ❌ can't verify |
| 5 | Remote | Remote store (S3/ES/…) | **Lazy-cache** into volume | infer fetch logic from the repo; creds via a **creds file path** (→ `AUTH_SECRET`) **only when a fetch needs auth** and not already supplied; local test downloads **1 sample/split** to a local dir; **before push, switch config root → remote volume** | ✅ list the store (client-side) |
| 6 | Remote | Local path only | **Unsupported** | detect & **stop**: no client→remote-volume copy path; user must stage to a store or pre-stage on the remote volume | — |

### Cross-cutting rules

- **Local integration test uses a small local subset, never the full dataset.**
  For a **remote server**: row 5 downloads **one sample per split** (training +
  validation) to a **local directory** for the test; row 4 (data opaque on the
  remote volume) instead asks the user to **manually place a few images** in a
  local dir — **1/split is not enforced** there. For a **local server** the test
  runs against the volume directly — real files (rows 1–2) or lazy-cached
  on-demand into the local volume (row 3), no separate local dir needed.
- **Configurable sample limit (balanced per split).** `preprocess` must support a
  configurable cap on the number of samples, applied **balanced across splits**
  (same count per split), read from `project_config.yaml` (e.g.
  `sample_limit_per_split`). **Default to NO limit — the push evaluates the full
  dataset.** Do **not** set an initial cap on your own; apply one only when the
  **user explicitly asks** for it (e.g. a small, fast initial evaluation) **or
  the server's license caps Evaluate** — the **Free Tier** evaluates up to
  **5,000 samples across all splits**, capped by a seeded random subsample
  instead (see *Deploy*, step 4). When you cap, tell
  the user the cap lives at that key in `project_config.yaml` and how to change
  or remove it. This is separate from the local-test subset above:
  the limit caps what `preprocess` returns; the local test iterates a few of
  those.
- **Credentials — don't make the user paste secrets into the session.** Only set
  this up **when a remote-store fetch actually needs auth** (per *Operating
  principle*, defer it to that point) and the user hasn't already pointed you at a
  creds file / registered the secret. The common case is the user does **not**
  want to hand raw credentials to the Claude session, so when you do need them:
  **ask for a path to a local credentials file** (preferably JSON or a similar
  `{key: value}` format) and **register the secret from that file** with the
  `leap` CLI — the raw value never enters the conversation. `leap secrets create`
  takes the file path as its second positional argument (`secretKeyPath`):
  ```bash
  leap secrets create <name> <path-to-creds-file>   # reads the content FROM the file
  leap secrets set --secret-id <secretId>           # attaches it (writes secretId into leap.yaml)
  ```
  (`-k/--secret-key-content "<value>"` is the inline alternative — use it only if
  the user **volunteers** the value.) The integration reads the credential at
  runtime from the **`AUTH_SECRET`** env var (the secret is auto-injected into
  platform jobs). For **local runs**, export it from the same file rather than
  typing it (e.g. `export AUTH_SECRET="$(cat <path-to-creds-file>)"`), so the value
  stays out of the transcript. Never hardcode credentials; when the creds file (or
  non-trivial fetch logic — custom client, endpoint, query, pagination) can't be
  inferred and wasn't supplied, **ask for that specific piece**, then continue.
  - **Default when a creds file WAS supplied: register it as the `AUTH_SECRET`
    secret and move on — do NOT ask.** In particular, **do not assume the remote
    host has an IAM role / instance profile** and do not offer the platform's
    default credential chain as an option. Only skip the secret and rely on that
    chain if the user **explicitly states** the remote server already has S3
    access.
- **Data-root switch (any remote server — rows 4 & 5).** There are two roots: a
  **local directory** for the local integration test, and the **remote data
  volume** for the platform run. **Before pushing, edit the `data_root` in
  `project_config.yaml` to the remote-volume path**, and leave the local path as a
  **commented-out line with a verbal note** to switch back before re-running the
  local test. e.g. in `project_config.yaml`:
  ```yaml
  # data_root: "/path/to/tl-local-subset"         # LOCAL TEST: switch to this to re-run the local integration test
  data_root: "/remote/tensorleap/data/my-project" # PLATFORM: active for push
  ```
- **Emptiness gate.** Before authoring, verify the data is present — rows 1–2 by
  the data-root path being non-empty, rows 3 & 5 by the store prefix listing ≥1
  object (client-side; the local volume cache legitimately starts empty). Row 4
  **cannot be verified** from the client; say so explicitly rather than skipping
  silently.
- **Dependencies.** A remote store adds a client dep (e.g. `boto3` / `s3fs` for
  S3) — put it in `tensorleap_requirements.txt` so the platform build installs it
  (see Guardrails).

## Authoring order

Write the minimum next piece that unlocks a more informative run. Full detail and
the `__main__` evolution snippets are in `reference/authoring-order.md`. The
order:

0. Setup (after the Preflight gate passes):
   - **Agree on the Python environment and provision it.** Match the repo's own
     tooling — `poetry` if it ships `pyproject.toml` + `poetry.lock`, `uv` if
     `uv.lock`, `conda` if `environment.yml`, otherwise a plain `venv` + `pip` on its
     `requirements.txt`. Confirm with the user; do **not** silently assume poetry.
     Use the agreed environment for every command below; `run_integration.sh` defaults
     to `poetry run …`, so pass `--python <path-to-python>` to point it at a different
     interpreter, e.g. `~/.copilot/skills/tensorleap-integration-creation/scripts/run_integration.sh --python .venv/bin/python`.
     Write the flag, not a `TL_PY=<path>` prefix: an assistant that asks before
     shell commands can't remember a command that starts with a variable
     assignment, so the user is asked on every run of the loop.
   - **Learn the customer's KPIs** (for the `kpi` metric, see **KPIs** under
     Optional surfaces). Read them from the repo first: its evaluation or test
     script, notebooks, the results in its README, the `metrics=` it trains
     with. If the repo names none, ask the user which KPIs they report for this
     model, in the same message as the environment confirmation above, so it
     costs no extra stop. A classification model gets `accuracy` either way.
   - **Use a Python version `code-loader` supports.** Create the env with an
     explicit interpreter (`python<version> -m venv .venv`, `poetry env use
     <version>`, `uv venv -p <version>`), never a bare `python`, which may be a
     newer system or Homebrew build, and match `leap.yaml`'s `pythonVersion`. If
     pip reports `No matching distribution found for code-loader`, the env's
     Python is not supported: recreate the env with a supported one. Don't work
     around it.
   - **Validate `code_loader`.** If it isn't installed, install the latest release.
     If it is, require `code-loader >= 1.0.142`; if older, stop and report it as a
     blocker. Older versions test metrics and losses less: below 1.0.202 the
     local test does not give them float16 inputs; below 1.0.225 it does not
     fail a metric/loss that turns NaN/inf only under float16, nor run a metric
     on a batch of more than one sample. Note which of these float16 and
     batch-of-2 checks the installed version lacks; you run them by hand under
     **Metrics / custom loss**. Don't upgrade an installed version only to get
     these checks (the user may need it); the version gates elsewhere in this
     skill still apply.
   - **Make the dataset reachable — pick the Data delivery row.** A file is
     readable on the platform only if it's in `leap.yaml`, the data volume, or
     runtime-fetched into the volume (see **Data delivery** above). For the common
     **local server + local data** case: find the volume with
     `leap server info` → `datasetVolumes`, **detect an existing per-project
     folder and reuse it**. If no local data is found, **do not assume a local
     path — ask the user whether (a) the data is at a local path to copy in
     (row 1), or (b) it lives on a remote store like S3/ES (row 3), or (c) it is
     pre-staged on a remote volume (row 4)**, and route to that row. Only after
     the user picks a local path do you create the project folder and copy the
     data in. Then point the integration's config-driven root at it. For a
     **remote store** set up the lazy-cache pattern and `AUTH_SECRET` credential;
     for a **remote server** follow the remote-flow steps from the Preflight gate.
     Then run the **emptiness gate** before authoring (skipped, with a note, only
     for row 4).
1. Create the file set (`leap_integration.py`, `preprocess.py`, `encoders.py`,
   `project_config.yaml`, `leap.yaml`; add `metrics.py`/`metadata.py`/
   `visualizers.py` when those components arrive — see **Project layout**); run a
   one-line entry-file `__main__` to confirm imports resolve and the exit hook
   attaches.
2. `@tensorleap_preprocess` (in `preprocess.py`) — return `list[PreprocessResponse]`
   with explicit `state=` and real, unique `sample_ids` (use the row index as the
   id if natural ids aren't unique), applying the config-driven per-split-balanced
   `sample_limit_per_split`. `sample_ids` must be a plain Python list: call
   `.tolist()` on a NumPy array or pandas Index (`list(array)` keeps NumPy scalars,
   which code-loader >= 1.0.215 rejects). Ids are `str` by default; int ids need
   `sample_id_type=int` on every subset, `@tensorleap_unlabeled_preprocess`
   included (not with simulations (`@tensorleap_simulation`) or in instance mode —
   see `reference/element-instances.md`). Call it from `__main__` and run.
   **Additional set — a required question.** A subset with
   `state=DataStateType.additional` is a labeling candidate on the platform by
   default (Label Next, Unlabelled Data, aggressor fixing) on server release
   ≥ 1.6.109; on older servers it never is — don't add the flag there: their
   code-loader (≤ 1.0.215) rejects the field at push. If this preprocess returns
   one, ask the user whether it is really unlabeled data, and act on the answer:
   - labeled → only on server release ≥ 1.6.109 (the `version:` line of
     `leap server info` — for a remote server, the one the user ran on the
     remote host; if unknown, tell the user rather than add it): at module
     level in `leap_integration.py` (not under `__main__`), set
     `LeapAnalysisConfiguration(use_additional_set_as_unlabeled_candidate=False)`
     via `dataclasses.replace(leap_binder.leap_analysis_configuration, ...)` to
     keep its other fields (`reference/authoring-order.md`, Step 2);
   - unlabeled → leave it unset;
   - partly labeled → suggest a split and name its costs
     (`reference/authoring-order.md`, Step 2): merge the unlabeled part
     into the existing unlabeled source (the `unlabeled` subset, or what
     `@tensorleap_unlabeled_preprocess` returns if the integration has one, or a
     new `DataStateType.unlabeled` subset if there is none; each state appears
     once); keep the labeled part `additional`, flag off (server ≥ 1.6.109 only);
   - unsure → leave it unset; tell the user they'll be candidates (≥ 1.6.109).
3. Inspect the model I/O contract (input names, dtypes, shapes without batch
   dim, output count/meaning, required labels) before writing the loader, and
   run the **batch-truth check** (`reference/authoring-order.md`, Step 3): a
   dynamic batch dim must give the same per-sample outputs for a batch of 2 as
   for each sample alone; a batch-1-only model must declare a fixed batch of 1.
4. The minimum input encoder set for **one real inference** — one encoder per
   model input, `channel_dim` explicit (`frame_dim` too, only for a 4-D
   multi-frame sample), returns a single unbatched `np.float32` array. Call
   each directly and run. Encoders must return `float32`; if the model needs integer inputs (e.g. `input_ids`), export it to
   accept `float32` and cast internally (see `reference/error-signals.md`,
   load_model). On the model's **image** input add
   `foundation=FoundationInput(rgb_range=…, rgb_channels=…)` (`code-loader`
   ≥ 1.0.221) **by default**: the platform's foundation latent spaces are
   computed from it, and without it the version has none. Leave it out only when
   the user explicitly said they don't want the foundation latent spaces, or
   the server's license is **Free Tier** (the `License:` line of `leap auth
   whoami`, Preflight gate) — the Free Tier doesn't include them. `rgb_range` is the preprocessing convention's
   range per channel, never the observed values: an `ImageRange` preset
   (`IMAGENET`/`CLIP` are per-channel), one `(min, max)` pair when every channel
   shares it, or three pairs in R, G, B order for a custom per-channel
   mean/std; exactly one `foundation=` per project. By
   default it rides on the **native** model input; add a dedicated foundation
   input (the one encoder allowed to return `uint8`, declared
   `rgb_range=ImageRange.BYTE`, one fixed size for every sample, never fed to the
   model) only
   when the user explicitly asks for one — or, if the native input cannot be
   converted back to pixel values, tell the user and ask (`reference/authoring-order.md`,
   Step 4, *Foundation input*).
5. `@tensorleap_load_model` with explicit `prediction_types`. Call it directly
   and run.
6. A minimal `@tensorleap_integration_test` as soon as preprocess + min encoders
   + load_model exist. Switch `__main__` to call `integration_test(...)`. This is
   the first point the run ends with a verdict ("not ready to push", exit 3,
   until the loss is in the test).
7. Remaining input encoders if the model has more inputs.
8. GT encoder(s) — call directly, then via `integration_test`. A GT encoder
   returns `float32` or, from `code-loader` 1.0.226, an integer type (`uint8`,
   `uint16`, `uint32`, `int8`, `int16`, `int32`, `int64`), the same dtype for
   every sample. Return integer labels (class indices, segmentation maps) as
   the smallest integer type that holds them, usually `uint8`: a quarter of the
   float32 bytes on every path a sample takes. The loss, metrics and
   visualizers then receive the GT in that dtype, so each casts it
   (`gt.astype(np.float32)`) where it does float math; arithmetic on `uint8`
   alone wraps (`1 - gt`, `gt + 1`). Below 1.0.226, GT must be `float32`.
9. Expand from one sample to several varied ones in training AND validation
   (different classes, with and without objects: the first ids of a split are
   often all alike); then add the
   custom loss, the `kpi` metric (**KPIs** under Optional surfaces) and the
   optional metadata / visualizers / metrics **one at a time**, running between
   each. For metadata, sweep the four sources in
   `reference/metadata.md` (documents, directory, GT-derived, domain
   knowledge) rather than adding generic statistics. Last, add **one custom
   latent space** chosen for the task (`reference/custom-latent-space.md`);
   it changes the model file, so do it after everything else is green. Skip it
   when the **Custom latent space gate** (Preflight gate) says DISABLED.
10. **Instance mode**, only when the task is object-level and the user wants
   per-instance analysis (`reference/element-instances.md`): switch the
   preprocess to `@tensorleap_element_instance_preprocess`, add the instance
   encoders, then instance metrics / metadata / latent space one at a time,
   running between each. Skip when the **Element instances gate** says DISABLED.
11. **False-positive instances / confidence mode**, only after instance mode is
   green and the model outputs scored objects
   (`reference/false-positive-instances.md`): add the FP encoder with
   `operating_threshold` + `candidate_floor` and one empty GT per GT encoder,
   then check the contract on a training id and an unlabeled id.

`load_model()` alone validates only model type and declared outputs. Useful
validation starts when a real encoded sample flows into the model.

## Keep `integration_test` thin (the #1 failure class)

When you call `integration_test(sample_id, preprocess_response)`, it runs your
body once, then **reruns it in mapping mode** where decorated functions return
placeholders. Plain Python logic cannot be traced in mapping mode and fails.

Inside the integration-test body, do ONLY:
- call decorated encoders / GT / loss / metric / metadata / visualizer functions
- call the decorated model loader
- the minimal runtime-correct inference for the returned model object
  (e.g. for an ONNX `InferenceSession`: `model.run(None, {model.get_inputs()[0].name: x})[i]`
  — pass `None` for the output names to return all outputs, then index the one you
  need; do not select outputs by name)

Do NOT, inside the body:
- `argmax` / `softmax` / `squeeze` / decode / threshold / clip / reshape
- arithmetic on arrays, pandas logic
- read `sample_id` or `preprocess.data` directly
- index anything except the model's predictions — and even those only **once**:
  the single output-select `model.run(None, ...)[i]` is fine, but a second index/slice
  on it (e.g. `[0]` to drop the batch) raises
  `'TempMapping' object is not subscriptable`
- manually add a batch dimension (Tensorleap batches encoder/GT outputs here)

Move all of that into decorated interfaces. Inside the test, decorated calls
return **batched** arrays (leading axis = 1) and the model is fed/returns batched
data — so design loss/metrics for batched input, and strip the batch axis
*inside* a visualizer (`if x.ndim == 3: x = x[0]`), never in the test body. When
the mapping rerun fails, code_loader can mask the real exception (and
mis-attribute "crashed at function 'X'") — see `reference/error-signals.md`
(Integration test) to surface it.

## Reading feedback -> fix

The full catalog of known signals (preprocess, encoder, GT, load_model,
integration-test, loss, metadata, visualizer, metric, legacy-binder) and the
exact fix for each is in `reference/error-signals.md`. Consult it when a signal
isn't obvious. The highest-frequency ones:

- `Integration test is only allowed to call Tensorleap decorators …` — plain
  Python leaked into the test body. Move it into a decorated function.
- `Tensorleap will add a batch dimension at axis 0 …` — an encoder returned a
  batched shape. Return a single unbatched sample.
- `The return type should be a numpy array of type float32` — cast with
  `.astype(np.float32)`. For a GT encoder the message lists the integer types
  too (code-loader ≥ 1.0.226): return integer labels as `uint8` (or another
  listed type) rather than float32.
- `Every sample should return the same dtype` — a GT encoder returned a
  different dtype for another sample; cast to one dtype in every branch.
- `The function returned None` — missing `return`, or a branch returns nothing.
  For unlabeled GT, return `np.array([], dtype=np.float32)`, never `None`.
- `number of declared prediction types(…) != number of model outputs(…)` — fix
  the `PredictionTypeHandler` list or the model.

## Guardrails

- Keep edits minimal, local, reviewable. Prioritize the integration files; do
  not refactor or modify unrelated training/business logic.
- **Never change the customer's dependency files** — `requirements*.txt`,
  `pyproject.toml`, `setup.py`, `environment.yml` and lock files stay byte for byte
  as you found them, even when a package is missing or a pin looks wrong, and even
  when git has the old version. What the integration needs goes in
  `tensorleap_requirements.txt` (the deps guardrail below has the one exception).
- **Install packages as needed** — when a runtime import is missing, install it
  **autonomously** into the agreed project environment from Step 0, using that
  env's tool (`poetry run pip install` / `uv pip install` / `pip install` /
  `conda install`; not `poetry add` / `uv add`, which rewrite `pyproject.toml`).
  **Mirror every runtime dependency you add into `tensorleap_requirements.txt`**
  (see the deps guardrail below) so the platform build installs it too. Keep it
  scoped to what the integration needs — don't gratuitously upgrade unrelated packages or
  restructure the project's stack.
- **Never** run `git commit` / `push` / `rebase` / `reset`. Leave change control
  to the human / orchestrator.
- **Run every `leap` command on its own:** no `| grep`, `| tail`, `; echo …`,
  `&& …` or `$(leap …)` around it. Codex runs `leap` outside its sandbox only when
  a rule allows `leap` and the whole command is that `leap` command. **Under
  Codex** that also rules out `&` and input redirection (`< /dev/null`), even
  where a command below shows one (the push in Deploy, step 5): write the bare
  `leap …` command. To keep or
  filter the output, redirect it to a file (`> leap.log 2>&1`, as the push does)
  and read the file in a separate step.
- **Keep the user's approvals few.** Some assistants (VS Code with Copilot is
  one) ask the user before a shell command unless a rule the user saved covers
  it. They can save a rule for `leap`, for a script path or for the project's
  interpreter; they ask every time for `python3 -c …`, for a patch typed as a
  heredoc and for a write outside the project. So: create and change files
  (the integration code, `leap.yaml`, `tensorleap_requirements.txt`) with your
  file-editing tools, not from the shell (`cat > f <<EOF`, `python - <<EOF`,
  `sed -i`); keep logs and work files in the project folder, never in `/tmp`;
  and run each bundled script the way this skill writes it, with no shell
  variable holding its path.
- **Never alter the user's source data** — original data files are immutable:
  never edit, overwrite, or delete them where they live. Copying data
  elsewhere (e.g. into the Tensorleap mounted data volume) and writing derived
  artifacts are both fine — but a copy must be faithful: reproduce the data
  exactly as it is, with all samples and metadata intact. Curation decisions
  are the user's, not yours — never drop a "seemingly unneeded" image, strip
  metadata fields, or otherwise clean up the dataset while copying or deriving
  from it.
- **Never hardcode data-store credentials** in the integration. Read them from the
  **`AUTH_SECRET`** env var (registered via `leap secrets create` + `leap secrets
  set`, auto-injected on the platform; exported yourself for local runs). Prefer
  asking the user for a **local credentials-file path** and setting the secret from
  that file so the value stays out of the session (see **Credentials**); ask for
  the value inline only if the user offers it — never invent it.
- Run Python through the project's agreed environment from Step 0 (pyenv + poetry
  by default: `poetry run python …`; otherwise the venv/tool the user chose), not
  a different or global interpreter. Do not probe global site-packages to
  compensate for an interpreter mismatch.
- In `leap.yaml`, `include` every **code/asset** file the integration reads at
  runtime (the component modules `preprocess.py`/`encoders.py`/`metrics.py`/
  `metadata.py`/`visualizers.py`, `project_config.yaml`, tokenizer, labels, helper
  modules) — but **not the model**, which is uploaded to the platform separately,
  nor the **dataset**, which is read from the data volume via a config-driven
  path. A component module left out of `include` fails platform parsing even
  though the local run imported it fine. Set `pythonVersion` to match the
  project's actual runtime — `py310`, `py311`, etc. It is **not** fixed to 3.10;
  pick whatever `code_loader` and the model/runtime dependencies support (and
  confirm your pinned deps publish a wheel for that interpreter — e.g. recent
  `onnxruntime` releases dropped the py310 wheel). If a needed code/asset file is
  excluded, local validation can pass while platform parsing fails.
- Ship dependencies as a **`tensorleap_requirements.txt`** at the repo root, listed in
  `leap.yaml`'s `include` — the platform pip-installs them on top of its Linux
  (aarch64) base image. Do **not** list the customer's `requirements.txt` in `include`:
  the build ignores it when both are there. Only when an existing `leap.yaml` already
  lists `requirements.txt` as the integration's list, keep using that file and add to
  it. Do **not** ship `pyproject.toml`/`poetry.lock` (the platform resolves those
  against its own base image, so your deps never install). **Build the list additively — never seed it from
  the repo's `requirements.txt`/`pyproject.toml`.** Start empty and add one line per
  package the integration **actually imports at runtime**, as you add each import (the
  same deps you install per the *install packages as needed* rule). Because the list
  only ever grows from real runtime imports, the repo's training/dev stack never
  enters — so it stays lean with no pruning step. Two adjustments when you add a line,
  since the build runs on **Linux/aarch64**: translate OS-specific packages to their
  cross-platform form (e.g. `tensorflow-macos` → `tensorflow`, or `sys_platform`
  markers), and pin only as tightly as needed — prefer compatible-release pins
  (`tensorflow~=2.11.0`) over exact patch pins (`==2.11.1`) so the aarch64 build can
  resolve an available wheel. A package's import name can differ from its pip name
  (`code_loader.helpers` → `code-loader-helpers`).
- Keep prints minimal inside `@tensorleap_load_model` and
  `@tensorleap_integration_test` — the platform invokes these and heavy stdout
  can interfere. Put diagnostic prints in the `__main__` block, and never let
  parser success depend on a specific printed message. Import the model runtime
  **inside** the loader body (`def load_model(): import onnxruntime as ort`),
  not at module top — keeps the module import light and off the
  platform parse path.
- Do **not** add `from __future__ import annotations` to `leap_integration.py`.
  code_loader reads `function.__annotations__` for the real visualizer return
  *class* (e.g. `LeapHorizontalBar`); stringized annotations fail registration
  with a misleading "return type is invalid … should be one of [a list that
  already contains it]" error.
- Set `state=`, `channel_dim=`, and prediction-type semantics explicitly — never
  rely on the defaults the warnings flag.
- **Exporting a model** (only when you produce the `.onnx` yourself): handle the
  batch with tensor ops, not Python. The exporter records only the operations
  that ran for the example input, so a Python loop over the batch or a `.shape`
  value used as an int becomes a constant, and `dynamic_axes` does not undo
  that. After every export, run the batch-truth check (Step 3) on the exported
  file.
- **A failing platform job is not a spec.** If an evaluate fails inside the
  engine (a traceback in engine code, not in your integration), report it to the
  user as a suspected platform bug with the job id and the error line. Do not
  remove or reshape integration surfaces to make it pass, and do not record such
  a workaround as a platform requirement in the integration report.

## Optional surfaces (after the core path is green)

Add these one at a time, running after each:

- **Visualizers** — prefer adding at least one visualizer per input and per
  prediction when a matching `LeapDataType` exists — skip only if no type fits
  the data. Pick a `LeapDataType` and return its matching `Leap*` class.
  "Per prediction" means per semantically meaningful quantity, not per raw
  output tensor: understand what each output represents first, and visualize
  the decoded, human-interpretable result rather than its raw components. In
  object detection, for example, one visualizer drawing the decoded boxes over
  the image is right; a separate visualizer for a lone coordinate like `x0`
  is meaningless. Skip outputs that are redundant or carry no standalone
  meaning.
  See `reference/visualizer-types.md` for the catalog (type -> return class +
  shape rules) and how to read the original sample (tokens, paths, ids) via a
  `SamplePreprocessResponse` argument.
- **Metadata** — `@tensorleap_metadata("name", DatasetMetadataType.<string|float|int|boolean>)`,
  returning a scalar, `None`, or a flat dict of scalars (never arrays/nested).
  One function can emit several typed fields: pass a
  `Dict[str, DatasetMetadataType]` and return a matching dict (each surfaces as
  `<name>_<key>`). Prefer domain-specific fields; generic image statistics
  only when they answer a real slicing question. See
  `reference/metadata.md` for the source taxonomy, few-shot examples
  per task, and the missing-value policy. Non-negotiable:
    1. **Sweep all four sources** (documents, directory structure, GT-derived,
       domain knowledge) before writing a field; reuse per-sample logic the repo
       already has.
    2. **Missing = `None`, decided per field.** Never fabricate `0`/`-1` for an
       absent value; a genuine empty count is a real `0`. Declare
       `metadata_type` explicitly (per key) so a `None` never fails the parse. If
       a field comes from user code and "absent vs zero" is unclear, ask.
    3. **Cap on concepts:** roughly 10-15 metadata functions, every one
       something a user would slice by; per-class fan-out counts as one concept
       and is restricted to top-K classes when the class count is large.
- **Custom latent space** — `@tensorleap_custom_latent_space("name")` on a
  function that takes model outputs and/or encoder outputs and returns
  `(batch, d)`. The platform extracts its own latent
  spaces with model-agnostic heuristics; you add **exactly one** more (the
  skill's authoring policy — the platform itself accepts up to 10), the
  tensor most informative for *this* task, exposed as an extra model output in
  a **sibling model file** (never the original). See
  `reference/custom-latent-space.md` for the API contract, the
  selection procedure, the ONNX recipes, and worked examples.
  **Only on a server release > 1.6.85** — skip it when the **Custom latent
  space gate** (Preflight gate) says DISABLED.
  Non-negotiable:
    1. **Choose before inference, from materialized metadata and the model
       graph** (object scale, class balance, sequence length …). A capped,
       minutes-long scan of a subsample is fine when it earns its cost; never
       decode the whole dataset just to pick a tensor.
    2. **Append the new output last and give it a `PredictionTypeHandler`**;
       there is no latent-only output.
    3. **Call it in `integration_test` on the raw output slot** (and the GT/input
       encoder returns it needs) — that call *is* the binding; an uncalled
       model-computed latent space never reaches the platform.
    4. Width ≤ 4096 per sample (warn > 1024); reduce with any **stateless**
       pooling or projection — in code, or `reduce=` for the built-in mean-pool /
       random-projection — never a fitted one (PCA) inside the function.
- **Element instances (instance mode)** — make each annotated element of a
  sample (GT box, mask region, object) its own analyzable row, with instance
  metrics, per-instance metadata, and optionally an **instance custom latent
  space** (`@tensorleap_instance_custom_latent_space`, dataset-computed, one
  `(d,)` vector per instance, instance rows only). Use it when the user's
  question is object-level, not image-level. **Only when the Element instances
  gate (Preflight gate) says ENABLED** (server ≥ 1.6.75; the local env also
  needs code-loader ≥ 1.0.206, which preflight does not check).
  See `reference/element-instances.md` for the row model, the whole
  instance interface (preprocess, length + masks encoders, instance metrics,
  instance custom LS), instance metadata, and the `check_dataset` companion rules.
  With `foundation=` on the native input the native masks serve the instance
  foundation space as they are; only a dedicated foundation input needs a
  second masks encoder passed as `masks=` (*Foundation input on an instance
  project* there).
  Non-negotiable:
    1. **All-or-nothing wiring:** the element-instance preprocess and the masks
       encoder come together. Registering the instance custom latent space
       without both fails `check_dataset` by name (that is the only enforced
       check — other partial setups fail later and obscurely, so wire them
       together regardless).
    2. Instance metrics return `Dict[int, (batch,) array]` keyed by instance
       position, and need an explicit `direction`.
    3. The instance custom latent space is **sparse** — instance rows only; the
       sample-level pass skipping it ("no samples in latent space") is expected.
- **False-positive instances and confidence mode** — on an instance project
  whose model outputs scored objects (detection), turn the model's predictions
  into rows with `@tensorleap_false_positive_instances_encoder`. Declare
  `operating_threshold` (the score the model is used at) and `candidate_floor`
  (strictly below it) so Tensorleap also gets the model's **low-confidence
  boxes** for Label Next and aggressor fixing. How far below the threshold they
  are kept depends on the unlabeled pool's size (down to the floor up to 500K
  images, at most 300 per image up to 100K and 100 above; only down to the
  adaptive threshold up to 5M;
  nothing below the threshold above that), and the ones between the adaptive
  threshold and the operating threshold are used by fixing and Label Next but
  **not shown** in the sample table, dashboards or insights. See
  `reference/false-positive-instances.md` (code-loader ≥ 1.0.220 for
  confidence mode, not checked by preflight).
  Non-negotiable:
    1. One `@tensorleap_false_positive_empty_gt` **per GT encoder**, shaped
       exactly like it — `check_dataset` fails otherwise.
    2. In confidence mode return **every** candidate down to the floor on
       **every** state, matched ones included, each with a `score`, and on
       labeled states a `matched_gt` from the detection metric's own matching
       rule. Filtering at the threshold leaves nothing to calibrate from.
    3. Apply the floor **after** the model's NMS and `max_det`: the boxes at or
       above the threshold must be exactly what the model produces there.
    4. For box detectors, return the filled box rectangle as the mask.
- **Metrics / custom loss** — return a **batch-aligned 1D array (one value per
  sample)**, not a single scalar. Before metrics and losses run, the platform
  turns float ground truth and predictions whose values fit float16 into
  float16, and nothing casts them back. A custom loss still returns one value
  per sample; in evaluation it is called one sample at a time (batch dimension
  1), so the batch-of-2 check is for metrics only. A metric that doesn't return
  one value per sample has that batch's values dropped, with a warning in the
  UI. On `code-loader` below 1.0.225 (Authoring order, step 0), check each metric/loss by
  hand when you add it: call it on the same sample with float32 and with
  float16 inputs, and an error, NaN or inf that the float32 call doesn't give
  is a failure (item 4 below). For the float16 call, pass float16-cast arrays;
  below 1.0.202 cast only float arrays whose largest absolute value is at most
  65,504, as the platform does. From 1.0.202 the decorator itself casts inputs
  to float16, so set `os.environ["TL_DISABLE_ENGINE_FLOAT16_SIMULATION"] =
  "true"` only around the float32 call and unset it in a `finally`; below
  1.0.202 a plain call is float32. Also call each `@tensorleap_custom_metric`
  with a batch of 2 and check it returns 2 values, each matching the
  single-sample value within rounding (NaN matches NaN). Tell the
  user what wasn't tested and log it in `integration-report.md`. Give a metric its `direction`
  (`MetricDirection.Upward`/`Downward`). A metric/loss must **discriminate
  better predictions from worse ones** — "it runs and returns varying numbers"
  is **not** sufficient. Stop and repair if any holds:
    1. **Placeholder** — it ignores its prediction/GT arguments, or returns
       zeros/constants/echoes an input. A no-op must not satisfy the wiring.
    2. **Doesn't track quality** — it returns a real, varying value, but that
       value doesn't reflect how good the prediction is. Counterfactual test:
       if the prediction got better or worse, would the value move in a
       meaningful direction? If not, it's a descriptor, not a metric — replace
       it. (A prediction-only value is acceptable *only* as a genuine
       unsupervised quality signal, e.g. calibration or uncertainty.)
    3. **Stand-in for an undefined value** (scalar metrics only; a loss stays a
       real number on every sample) — on a sample that gives the metric nothing
       to measure (a zero denominator), it returns `0.0`, `1.0` or an
       `eps`-guarded ratio. Return `None` there instead (`np.nan` in a float32
       array): the platform stores it as `null` and insights skip it, while a
       stand-in reads as a real failure or a perfect score. Object detection:
       precision = TP / kept predictions is `None` when nothing is kept, recall =
       TP / GT objects is `None` on an image with no objects, and a false
       positive on an empty image is a real error (precision `0`, recall
       `None`). Same policy as missing metadata
       (`reference/metadata.md`).
    4. **float16 inputs** — it does arithmetic on its inputs without casting
       them to float32 first. Operations with no float16 implementation crash,
       small constants (e.g. `1e-12`) round to 0 and give NaN, and products
       above 65,504 (e.g. box areas in pixels) become inf. Cast to float32
       inside the function. Don't set `TL_DISABLE_ENGINE_FLOAT16_SIMULATION` to
       make the local test pass; it is only for the float32 reference call of
       the manual check.
- **Predicted class (classification models: always)** — add a per-sample
  predicted-class field, so the analysis skill can show which classes the model
  confuses (label x prediction). It reads two things, so match them exactly:
  the class names as the classification output's `PredictionTypeHandler`
  `labels` (class index `i` is `labels[i]`; the analysis sees them as
  `prediction_labels`), and a field whose name ends in `_prd_idx` holding the
  argmax index of the prediction. Insights stay off for it: it describes the
  prediction, it does not measure quality, so it is the one exception to the
  "doesn't track quality" rule above and needs no `direction`.
  ```python
  @tensorleap_custom_metric("prediction", compute_insights={"prd_idx": False})
  def predicted_class(pred: np.ndarray):   # pred: (batch, num_classes)
      return {"prd_idx": np.argmax(pred, axis=-1).astype(np.float32)}   # -> prediction_prd_idx
  ```
  Take the argmax over the class axis the `PredictionTypeHandler`'s
  `channel_dim` names. If the integration already has an equivalent field (the
  argmax index of the same output), reuse it instead of adding a second one,
  renaming its key to `prd_idx` if its name doesn't already end in `_prd_idx`.
  No `ConfusionMatrixElement` metric. When you tell the user what the
  integration contains, name this field and say it is there for the analysis.
- **KPIs (every integration)** — add the KPIs the customer reports for this
  model, so comparing two versions shows the customer's own numbers (with no
  KPI, the comparison falls back to the loss). They all go in **one** custom
  metric named `kpi` that returns a dict, one key per KPI; each key becomes the
  field `kpi_<key>`, with its own direction.
  ```python
  @tensorleap_custom_metric("kpi", direction={"accuracy": MetricDirection.Upward},
                          compute_insights={"accuracy": False})
  def kpi(pred: np.ndarray, gt: np.ndarray):   # (batch, num_classes) each, one-hot GT
      correct = np.argmax(pred, axis=-1) == np.argmax(gt, axis=-1)
      return {"accuracy": correct.astype(np.float32)}   # -> kpi_accuracy
  ```
  **Classification models always get `accuracy`**: the predicted class (the
  argmax `prd_idx` holds) equals the ground-truth class. Match the GT encoder:
  argmax a one-hot GT, compare a class index as it is. Then add one key per KPI
  the customer reports (Authoring order, Step 0). Each key must be:
    1. **A per-sample value whose mean over samples is the KPI itself** —
       per-sample correctness for accuracy (top-k accuracy alike), the absolute
       error for MAE (the squared error for MSE), a per-sample hit for a hit rate
       (e.g. a prediction within the customer's tolerance), an image's IoU when
       they report the mean IoU over images. RMSE is the square root of a mean:
       add `mse` and tell the user the comparison shows MSE, whose square root
       is their RMSE. A KPI computed from dataset totals (precision, recall or
       F1 over the whole set, an IoU accumulated over the dataset) is not a mean
       of per-sample values: never fake it with a per-sample stand-in under its
       name. It is a **global KPI**, below. A KPI that comes from a ranking
       (mAP, AUC) is neither: tell the user it can't be a KPI field and why, and
       log it in `integration-report.md`.
    2. **Its own direction.** `direction` names every key:
       `MetricDirection.Upward` when higher is better (accuracy),
       `MetricDirection.Downward` when lower is better (MAE, MSE, error rate).
       Keep each KPI in the form the customer reports it; don't flip it. A key
       left out of `direction` defaults to `Downward`.
    3. **`NaN` where there is nothing to measure** (Metrics rule 3 above),
       never `0` or `1` as a stand-in.
  **Global KPIs** — only when the Global KPIs gate (Preflight gate) says
  ENABLED and the env has code-loader ≥ 1.0.223; otherwise tell the user the KPI
  can't be a field on this server yet, and log it in `integration-report.md`.
  A KPI that is a ratio of two sums over the dataset is a key whose value is,
  for each sample, a list of `GlobalKpiElement(label, numerator, denominator)`:
  the sample's part of both sums, for each label it touches. The KPI on any
  set of samples is `sum(numerator) / sum(denominator)` per label, and the
  comparison shows the mean over labels.
  ```python
  from code_loader.contract.datasetclasses import GlobalKpiElement

  @tensorleap_custom_metric(
      "kpi",
      direction={"accuracy": MetricDirection.Upward, "recall": MetricDirection.Upward},
      compute_insights={"accuracy": False, "recall": False})
  def kpi(pred: np.ndarray, gt: np.ndarray):
      p, t = np.argmax(pred, axis=-1), np.argmax(gt, axis=-1)
      return {"accuracy": (p == t).astype(np.float32),
              "recall": [[GlobalKpiElement(CLASSES[ti], float(pi == ti), 1.0)]
                         for pi, ti in zip(p, t)]}                # -> kpi_recall
  ```
    - **Rows.** With true class `t`, predicted class `p`, and `hit` = `1.0`
      when they match, else `0.0`: recall is `(t, hit, 1)`; precision is
      `(p, hit, 1)`; F1 is `(t, 2, 2)` on a hit, and `(t, 0, 1)` plus
      `(p, 0, 1)` on a miss. A dataset IoU is, for
      each class in the image's ground truth or prediction, `(class,
      intersection pixels, union pixels)`. Detection recall is `(class, matched
      GT boxes, GT boxes)` at the customer's thresholds, and precision
      `(class, matched predictions, predictions)`.
    - **Labels are class names** (`str`, never an index), and they decide the
      average. One label per class gives the mean over classes (macro). When
      the customer reports the pooled number (micro), give every row the same
      label, e.g. `"all"`. An average weighted by class size (sklearn's
      `weighted avg` F1) is not a ratio of sums: leave it out, as for a ranking.
    - A sample returns rows only for the labels it touches, and an empty list
      when it touches none: the empty list is this key's `NaN` (rule 3), so
      never a `NaN` row or a row that stands for nothing.
    - The key still takes its entry in `direction` and `compute_insights`.
  KPIs are overall metrics only: turn their insights off so they never drive
  failure modes or other insights. Like `direction`, `compute_insights` names
  every key; a plain `False` on a metric that returns a dict fails on
  code-loader before 1.0.166.
  Name the keys in short snake_case the customer recognizes (`top5_accuracy`).
  Keep the metrics the integration already has; `kpi` goes beside them. When
  you tell the user what the integration contains, name each `kpi_<key>` field
  and each KPI you left out, and why.

## Acceptance (staged definition of done)

Use the validator as a staged signal, not a binary oracle.

- **Early:** preprocess, an input encoder, and load_model each run directly
  without error.
- **Middle:** a minimal `integration_test(...)` runs, the mapping rerun does not
  fail, and the run ends with a verdict (exit 3 "not ready to push" is expected
  here; exit 0 "ready to push" comes once every mandatory part is in).
- **Core:** the exit table shows preprocess, integration test, input encoder, GT
  encoder, and load_model all exercised, with no unresolved mandatory rows.
- **Real:** several varied training AND validation samples pass through
  `integration_test(...)`, no default-use warnings remain, the structured parse is
  clean, **a custom loss is registered** (required to push — the platform build
  fails without one), **the `kpi` metric is called in the test** whenever
  there is a KPI to add (always for a classification model; see **KPIs**), **and
  the Real-sample check passes**.

For the Core/Real decision, account for **both** signals — they cover different
scopes (see above):

```
poetry run python ~/.copilot/skills/tensorleap-integration-creation/scripts/tl_check.py "$(pwd)"   # project env (poetry by default); pass the ABSOLUTE repo-root path
```

It prints JSON from `LeapLoader.check_dataset()`, which validates the **dataset
side only** (preprocess, input/GT encoders, metadata) — it never loads the model.
For those, trust `isValid`, `generalError`, and per-handler `payloads[].passed`
over the human-readable exit table (`print_log` carries the captured stdout). For
the **dataset<->model rows** — `load_model`, `custom_loss`, and any
metric/visualizer that consumes predictions — `check_dataset()` is silent; rely on
the exit table there (a `❌` is real even when `isValid` is `True`). "Clean" =
`isValid: True` **and** no unresolved model-connection crosses in the table **and**
you have read `dataAccess` (what the check fetched into an empty home folder,
which the job will fetch again on every push).

## Real-sample check (before every push)

"Ready to push" means every mandatory part ran. It does not show that the model
sees the data the way it was trained: a wrong channel order, a different
normalization, labels in another order, or a softmax applied twice all pass it,
and the platform then reports a good model as untrained. So before every push,
measure the model on real validation samples through the integration's own
functions and the exact model file you will push. Run it from the repo root
with the project's Python, the code on stdin (`poetry run python - <<'EOF'`), so
`import leap_integration` finds the file:

```python
import numpy as np
import leap_integration as li
val = next(s for s in li.preprocess() if s.state.name == "validation")
model = li.load_model()
name = model.get_inputs()[0].name                  # feed every input if there are several
ids = val.sample_ids[:200]
out = np.concatenate([model.run(None, {name: li.image_input(i, val)[None]})[0] for i in ids])   # your input encoder
gt = np.stack([li.class_gt(i, val) for i in ids]).reshape(len(ids), -1)                          # your GT encoder
gt = gt.argmax(-1) if gt.shape[1] > 1 else gt[:, 0]
print("accuracy", (out.argmax(-1) == gt).mean(), "random guessing", 1 / out.shape[-1])
print("outputs are probabilities:", bool((out >= 0).all() and np.allclose(out.sum(-1), 1, atol=1e-3)))
```

For a model that is not a classifier, run the `kpi` metric (or the loss) on the
same samples and compare it with a trivial prediction (all zeros, or the mean).

- **Passes** when the result is clearly better than random guessing (for a
  classifier, at least twice `1 / number of classes`) and near what the repo,
  the model card or the user says the model reaches. Write the number in
  `integration-report.md`.
- **Outputs are probabilities** (all non-negative, each row sums to 1): the
  model already applies softmax, so the loss, metrics and visualizers must not
  apply it again.
- **Fails** → do not push. Save one encoded input as an image and look at it:
  scrambled stripes or wrong colors mean the wrong channel order or layout.
  Then compare the normalization and the label order with the repo's own
  training or inference code. Fix, then rerun the run loop and this check. If
  nothing is wrong and the result stays low, tell the user the number and ask
  before pushing.

## Deploy: push the finished integration

Once the structured parse is clean and the Real-sample check passes, ship it to the platform **from the repo root**
(where `leap.yaml` / `leap_integration.py` live).
**Push by default — don't ask.** As soon as the integration validates, proceed
through the steps below automatically (switch `data_root` to the remote volume,
ensure a project, upload the model, run `leap push … --eval`). Only **hold and leave
the code unpushed** if the user **explicitly asked** not to push yet (or to review
first). If a project name is genuinely required and can't be inferred, create a
sensible one or ask for just that — don't turn the whole push into a yes/no question.
The only other questions allowed before a push are step 4's additional-set check
and a Real-sample check that stays low.

**License not activated.** If a step below (`leap projects`, `leap secrets`,
`leap push`) fails with "You have yet to activate your Tensorleap license…", the
integration is fine: change nothing. Ask the user to press **Activate my
license** in the email Tensorleap sent them (Tensorleap unlocks by itself; if the
button doesn't work, `leap auth license -t <key>` applies the key from that
email), end your turn, and when they reply, rerun the same command. Still
refused → wait a minute and rerun it. If they have no such email and more than
30 minutes have passed since signup, relay the message: it names who to contact.

1. **Auth (re-check)** — auth was verified in the Preflight gate; quickly
   re-confirm with `leap auth whoami` in case the token expired mid-session. If
   it no longer returns your user/team, sign in again: **Signing the CLI in**. Its
   `License:` line names the server's license: **`Free Tier`** means Evaluate
   runs on at most **5,000 samples** (training + validation + test + unlabeled
   together), a limited number of projects, no dataset curation or sample
   analysis, and no foundation latent spaces — tell the user once and apply
   step 4's cap; if a `foundation=` is in the integration, remove it before the
   push. **`none active`** means the server has no license: the push goes
   through, into the server's one project, and no Evaluate starts. Push anyway,
   so the integration is accepted, and follow **`NO_EVAL`** in step 6. No
   `License:` line (older CLI or server) → assume no limit.
2. **Project** — the workspace must point at a project (a `projectId` in
   `leap.yaml`). If `leap projects info` says "No project configured," run
   `leap projects create <name>` and set its id in `leap.yaml`. If create fails
   with a license project-limit message, the license's projects are used up:
   reuse an existing one (`leap projects list`) or relay the message (it names
   who to contact) — never delete a project to make room.
3. **Remote-server prep (rows 4 & 5 only)** — before pushing, **switch the
   `data_root` in `project_config.yaml` from the local test path to the remote
   data-volume path** (leave the local path as a commented line with a note — see
   Data delivery). If the integration reads a remote store, ensure its credential
   is registered as `AUTH_SECRET` (`leap secrets create` + `leap secrets set`,
   which writes `secretId` into `leap.yaml` for auto-injection).
4. **Evaluation size** — decide it before pushing. The Evaluate runs on the
   **full dataset** (no `sample_limit_per_split` in `project_config.yaml`)
   unless one of these applies:
   - **The user explicitly asked** for a smaller initial evaluation → set
     `sample_limit_per_split` to what they asked for.
   - **Free Tier** (step 1) and the dataset has more than 5,000 samples → cap
     it. Sum the real split sizes (what `preprocess` returns on the server's
     data — on a local server `tl_check.py`'s `setup.preprocess` lengths; on a
     remote server the local check ran on a 1-sample subset, so count the
     actual splits), then keep a **seeded random subsample of 5,000 samples in
     total**, allocated to splits in proportion to their sizes. The same ids
     must come back on every run:
     - **In `preprocess`** (default): list each split's ids in a stable (sorted)
       order and draw with a **local** generator seeded from `project_config.yaml`
       (`random.Random(subsample_seed).sample(ids, k)`) — never the global
       `random`/`np.random` state, which other code can reseed or advance.
     - **Offline**, when listing is slow or its order isn't stable (e.g. a remote
       store): draw once with the same seed, write the chosen ids to
       `tensorleap/subsample_ids.json` (covered by `include`), and have
       `preprocess` return only those.
     In instance mode the cap counts **rows** — each image plus one row per
     element instance (e.g. 800 COCO images → 6,698 rows) — so size the
     subsample by rows, not images.
     Say that you did, why, and where the seed and limit live. Without the cap
     the push itself succeeds but the Evaluate is refused with a `LICENSE_LIMIT`
     message naming the counts.

   **Additional set:** if `preprocess` returns a `DataStateType.additional` subset
   and the user wasn't asked about it this session, ask now and wait for the answer
   (apply it per Authoring order step 2) before step 5.
   **Expected values:** before the push, write down what each loss, metric and
   metadata field should hold (type, range, when it may be missing), as section
   1 of `reference/stored-results-check.md` says. Nothing runs for this;
   step 7 compares the evaluation with it.
5. **Run the push.** **The server, not your shell, is the source of truth**, and
   the ids of this push and its Evaluate are kept in `.tensorleap/runs.json`.
   Before any push or re-push, check for an earlier one: if that file exists, run
   `<env-python> ~/.copilot/skills/tensorleap-integration-creation/scripts/watch_run.py --resume --once` and, unless it
   reports a finished or failed run, continue from step 6 with it — re-pushing
   blind creates duplicate versions. The exception is a run you **already know is
   broken** (you found and fixed the bug locally, or `leap run logs <id>` already
   shows the failure): stop it with `leap run stop <id>`, using the ids from
   `.tensorleap/runs.json` (the run is reported `TERMINATED`; a run that already
   ended is skipped, so the call is safe to repeat). Never stop a run you did not
   start — the server is shared. On a CLI without `run stop` (unknown command),
   wait instead. Re-push only with `-o/--overwrite`. **After any re-push, start
   the watcher again for the new push** (step 6, with the new `push.log`): a
   watcher started for the stopped run doesn't follow the new one.
   Push from the repo root. `-m` uploads the model separately (it is not
   bundled); the code bundle comes from `leap.yaml`'s `include` (`leap push -h`
   for `--branch` and the other flags). The push needs a CLI with `leap run
   info`: if `leap run info -h` fails, ask the user to upgrade the CLI
   (`leap cli upgrade`) and stop until they have.
   ```
   leap push -m <model> -n <version> -b <batch> --eval --no-wait < /dev/null > push.log 2>&1
   ```
   The command returns once the push has started on the server and prints its
   run id; the server starts the Evaluate itself when the push finishes, so
   nothing local has to survive. A non-zero exit is a push failure: read
   `push.log` and fix it (a not-activated license is not a bug: see **License
   not activated** above). If `push.log` ends with a next-step paragraph (it
   starts `When the evaluation finishes,`), show it to the user word for word,
   unless it says to ask for an analysis report: step 7 takes care of that.
   If the CLI warns before pushing and stops for confirmation, read the warning,
   tell the user, and add `--yes` only once the warning is understood — never by
   default.
6. **Watch the push and its Evaluate without spending turns.** A clean push does
   **not** mean a clean evaluation, and on the full dataset the Evaluate can take
   hours to a day. Launch the watcher as a **background shell** — it follows the
   push to its Evaluate, saves both ids, and exits only when there is something
   to act on:
   ```
   # background shell
   <env-python> ~/.copilot/skills/tensorleap-integration-creation/scripts/watch_run.py --push-log push.log
   ```
   **VS Code (GitHub Copilot):** run exactly this command with your terminal
   tool in `mode: async` — no `&`, no `nohup`, not detached. Those make the
   shell end at once, the watcher is orphaned, and nothing wakes you.
   Then, in this order:
   - **Tell the user** that the evaluation is running and can take hours, and how
     to check it themselves: `leap run info <id>` with the id from
     `.tensorleap/runs.json`. For a classification model, also name the
     predicted-class field you added (`<name>_prd_idx`, see **Optional
     surfaces**) and say it is there for the analysis. Name the KPI fields
     (`kpi_<key>`) and any KPI you left out, and why.
   - **End your turn.** Ending the turn here is correct — the task is not
     finished, it is waiting. Don't poll: no repeated `leap run info` calls, no
     `sleep` loops in your own turns, and **don't read the watcher's output while
     it runs** (e.g. `read_bash`, `get_terminal_output`) — in some assistants
     reading a running shell consumes the completion notification that would
     wake you.
   - **When you are woken** by the watcher exiting, act on its last line (step 7).
     If the shell ended without printing a `RESULT` line, the watcher is not
     watching: start it again with `--resume` the same way, then end your turn.
     (Under Codex, `--detach` below ends at once with a `watching in the
     background` line: that one is expected.)
   - **If the user messages you first** — or your assistant never wakes you when a
     background shell exits — run `<env-python> ~/.copilot/skills/tensorleap-integration-creation/scripts/watch_run.py --resume --once`
     and act on its result; `RUNNING` means say so and end your turn again.
   - **VS Code (GitHub Copilot) only** (other assistants skip this). Start the
     watcher with your terminal tool in **async mode** (`mode: async`), never with
     `&`, `nohup` or your own monitor script: VS Code notifies you only when an
     async shell exits, and `watch_run.py` exits exactly when there is something
     to act on. Use the full path above. Then end your turn; don't say you will
     notify the user unless this watcher is running.
   - **Codex only** (other assistants skip this). Codex does not wake you when a
     background command exits, so the watcher wakes you itself: when it exits it
     runs `codex queue` (it finds the thread through `CODEX_THREAD_ID`), and a new
     turn starts with its RESULT line. That only works outside
     the sandbox (inside it `~/.codex` is read-only and `codex queue` fails), so
     start the watcher **escalated, outside the sandbox**, with `--detach`
     added (`watch_run.py --push-log push.log --detach`; also on a `--resume`
     relaunch). Codex ends a background terminal when your turn ends, which
     kills a watcher started there; with `--detach` the watcher moves to a
     session of its own and keeps watching, and the command returns at once
     with a `watching in the background` line. Never use your own
     `nohup … &`. Then tell the user and end your turn as above. When the
     queued message arrives and you already acted on that evaluation in an
     earlier turn, say so in one line and run nothing. Otherwise act on its
     RESULT line (step 7); only for a status other than `FINISHED` run
     `--resume --once` outside the sandbox first for the details (it calls
     `leap`, which needs the Tensorleap server). The watcher tries
     `codex queue` by itself and ignores a failure, so fall back yourself when
     it can't work: if `CODEX_THREAD_ID` is unset, `codex queue` doesn't exist
     (Codex older than 0.149), or the watcher can't run escalated, don't end
     your turn: start it without `--detach`, and after telling the user, wait
     in the foreground, checking the watcher process about once a minute until
     it exits, then act on its last line (step 7). If Codex was not woken and the user asks, use the resume
     path above.
   If the watcher shell dies (the harness may kill background jobs), the push and
   Evaluate are unaffected — relaunch it with `--resume`; **never re-push**
   because a watcher died.
   If, while it runs, you learn the version is broken — the user reports an
   error, or a local re-check fails — don't wait hours for the inevitable:
   `leap run stop <eval-id>`, fix, re-push (check first, step 5), and watch the
   new run the same way.
7. **Act on the watcher's `RESULT` line.**
   - **`FINISHED`** → the job ran, but the stored values can still be wrong: a
     loss that fails only on some samples, or only on the platform, is stored as
     missing with no error. **First check the stored results against the
     expected values**, as `reference/stored-results-check.md` says (a
     few queries and views), and on a bug fix it and evaluate again. No
     comparison and no analysis report until the check passes, or you told the
     user why it could not run. Skip it only after a `-u foundation` update.
     Then the integration is done (on a Free Tier subsample, run
     step 8 first). Record the run (**Finish report**, its `skill_run` line
     only), tell the user, and compare with the previous version (below). Then
     comes the Tensorleap analysis report of this version, which the
     `tensorleap-analysis` skill writes and publishes:
     - **Write it without waiting to be asked** when the comparison is
       `ready`, and on a **Free Tier** server (the `License:` line, Deploy
       step 1) whatever the comparison answered. It takes a while, so the
       evaluation's result and the comparison come first. Then say in one
       sentence that you are now preparing their Tensorleap analysis report,
       that it can take an hour and that they can tell you to stop, and start
       the skill on this version right away.
     - **Offer it** on any other server when there is no comparison to show
       (the first version of its group, a comparison that failed, the gate
       DISABLED, the tool not listed), and start it only if they say yes.
     - **Neither**, on any server, when the user said they want no report,
       when the comparison's answer links one (`version.report`: give that
       link), or when AI access is turned off (quote the refusal).

     Once the skill runs, its closing message ends your turn, worded as that
     skill says (the report-ready line, the link, the ask to press
     **Acknowledge**); don't end with your own integration summary.
     **Compare with the previous version** — before the analysis is started or
     offered. When the `Version comparison` line (Preflight gate) said ENABLED
     and `tl_compare_versions` is listed, call it with the project and this
     version and nothing else (no `note`): the server compares it with the
     same person's previous version and records the step.
     - **What to report.** What the answer's `nextStep` says to report, the
       way it says: it decides what is named, failure modes included, and
       how the step's verdict is stated. Use the answer's own words (its
       `summary`, each failure mode's state as given) and no category of
       your own. Name the two versions. Don't build a sentence of your own
       from the two means in `group.step.overall`: each is over that
       version's own samples, while the change is measured on the samples
       both have. When `group.step.sharedSamples.reading` is there, follow
       it. Say that the counts of failure modes this version does not flag
       are over the whole group of versions, each as last measured, not
       this step alone.
     - **The report.** A report link in the answer (`version.report`): give
       it, and no new analysis report unless the user asks for one. No link:
       `nextStep` ends with the analysis report, where the progress shows.
       Whether you write it or offer it is decided above, also when an older
       server's `nextStep` only says to offer it.
     - **`offerNewGroup` in the answer.** When you write the report without
       being asked, skip the question: the analysis asks it after the
       report. Otherwise ask once, giving its reason and
       what each choice does. Keep adding: this version stays in the group
       of versions. Start a new group: this version becomes the first of a
       new group and is compared with nothing, the earlier history stays
       with the earlier versions and their reports, and the choice can be
       undone (they ask you; `group: continue` does it). The question ends
       the message: the report link or offer waits until the user has
       answered. Then call again with `group: continue` or `group: new`.
     - **Never a tool call to the user.** The answer's `changeGroup` is for
       you alone: the call that changes the group, made only when the user
       asks. To the user say "ask me to start a new group".
     - **After `group: continue`** the answer repeats the comparison: don't
       report it again. One sentence that this version stays in the group
       of versions (the tool's own, when the answer has one), then the
       report link or offer.
     - **After `group: new`** the answer has state `first`: give its
       `groupLine`, which names the group left, and the link to that group's
       last report (`start.leftReport`) when there is one, then the report
       link or offer.
     - An answer of `computing`: call again, as it says. Any other answer
       without a comparison (a refusal, the first version of a project):
       what it says, in one sentence.

     Gate DISABLED or the tool not listed: one line, "Ask me to compare it
     with the previous version.", with no reload step and no error.
   - **`FAILED`** (`stage=push` or `stage=evaluate`; `run_status` is `FAILED`,
     `STOPPED` or `TERMINATED`) → the watcher printed the run's `errorReport`,
     `hints` and the last log lines. Read the earliest real error (pull more with
     `leap run logs <id>` if needed), fix it in the integration, re-push with
     `-o/--overwrite`, and watch the new run the same way. Errors that surface only
     here are typically platform-only conditions the local test can't see — the
     data-root/volume switch, `AUTH_SECRET` not injected, a missing `include`, or a
     dependency absent from `tensorleap_requirements.txt` (a platform message may call
     it `requirements.txt`).
   - **`NO_EVAL`** → the push finished but no Evaluate was started. If
     `push.log` says the server has no active license, do not re-push yet: run
     `leap auth license` with no flags, which applies the license
     `leap mcp config` saved on this machine. If it reports none, tell the user
     the integration is pushed and the evaluation needs their license token
     (`leap auth license -t <token>` or MANAGE LICENSE; a Free Tier token is on
     their sign-up page and in the email), and end your turn. Once a license is
     applied, re-push with `-o <version> --eval` (a Free Tier license may first
     need **License not activated** above). If the printed
     report names `LICENSE_LIMIT` / Free Tier, the dataset is over the license's
     sample cap: apply step 4's cap and re-push with `-o <version> --eval` — a
     license limit, not an integration bug. Otherwise re-push with
     `-o <version> --eval`.
   - **`STALLED`** → the Evaluate made no progress for 30 minutes on a step with a
     counter, or 2 hours on a step without one (or while waiting to start). It may
     be stuck or just slow. Do **not** re-push or stop anything yourself: tell the
     user the step, `progress`, `stalled_min` and what the logs show, and
     recommend stopping it only if they agree — stopping discards the evaluation
     so far. If they agree, `leap run stop <eval-id>` (on a CLI without `run
     stop`, the user stops the run in the Tensorleap UI). If they want to keep
     waiting, relaunch the watcher with `--resume --keep-waiting` — the next stall
     is counted from that moment, so it reports again only after another full
     window without progress.
   - **`CLI_CONTRACT_CHANGED`** → the watcher can no longer read `leap run info`
     (the CLI changed its output). Tell the user, include the raw output it
     printed, and fall back to checking the run in the UI. Don't work around it.
   - **`CLI_ERROR`** → the CLI kept failing (expired auth, network, unknown run
     id). Fix the cause (`leap auth whoami`) and relaunch with `--resume`.
   - **Reading the logs** (any result): a `cuInit` failure or a no-GPU / CUDA
     warning from the data pod (`generic-process-<jobId>`) is expected. That pod
     runs your data code (`preprocess`, inputs, ground truth) on the CPU by
     design, so the warning is not the error and does not mean the evaluation
     runs on CPU: the model runs in the main engine pod, which is the one that
     gets the GPU.
8. **Free Tier subsample: check for failure modes** (only when step 4 capped
   the dataset). Once the Evaluate is `FINISHED`, call `tl_get_insights` on the
   Tensorleap MCP server (`leap mcp`) for this version; only each insight's
   `type` matters. Never conclude "none" from a result you couldn't read in
   full. If no insight is a Failure Mode (type `low_performance`), tell the
   user: **"No failure modes were detected in the random subsample."** and
   suggest the fix — re-select the 5,000 with an **error bias**: score the full
   dataset locally with the model (loss, or FP/FN for detection/classification),
   fill most of the subset with the worst-scoring samples and the rest from the
   seeded random draw, write the ids to `tensorleap/subsample_ids.json`, and
   re-push. Offer to do it; don't do it unasked. Say this, and make the
   offer, after the analysis report is handed over (step 7), so the report
   comes first. If only `tl_status` is listed,
   call it once: it connects, and the other tools appear. If they are still
   missing after that call, or no Tensorleap tool is listed at all, say the
   check was skipped and give the user the reload step for their assistant, which keeps this chat:
   - Claude Code: `/exit`, then `claude --continue`.
   - Codex: `/quit`, then `codex resume --last`.
   - Cursor CLI: exit, then `cursor-agent resume`.
   - VS Code (Copilot), give all four steps in this order. Don't decide from a
     `mcp.json` that the server is not set up: on VS Code 1.142 and later
     `leap mcp config` puts it in `~/.copilot/mcp-config.json`.
     1. Quit VS Code completely (Reload Window is not enough), reopen it and
        start a new chat. A reopened chat never shows the line in step 3.
     2. In the new chat, ask again: give the user the request to paste, word for
        word. The line in step 3 shows only after you ask.
     3. When the chat shows "The MCP server tensorleap ... Start it now?", click it
        right away and choose Trust.
     4. If I still say the tools are missing, ask once more without quitting.
   - Any other assistant: restart it.

   If the tools are still missing after the reload, `leap mcp config` connects
   them. If they answer that the CLI is not signed in (the assistant started
   before the sign-in), call `tl_status` once (it re-reads the sign-in) and
   retry; if it still fails, say the check was skipped and give the reload step
   above (older leap CLIs read the sign-in only at start).

**Foundation outcome in the status table.** With `foundation=` declared, a
GPU Evaluate computes the foundation columns beside the native pass, so they get
no row of their own: the outcome is a suffix on the **Evaluate** row, e.g.
`Evaluate — foundation: image 3,492 rows; instance 8,875 rows`. A column the
encoder stopped on reads
``instance partial: 0 of 8,875 rows (<error>); fill with `leap push -o <version> -u foundation` ``,
an encoder that ran out of its GPU memory even after the engine's retries reads
`instance failed: 7,412 rows computed (<error>)` and fails the job (the job error names
the column; re-run the evaluate, and report it if it repeats), and a job that could not
compute them (a CPU job) reads `foundation: skipped (<reason>)`. After a `-u samples` update (new samples
evaluated by the model only) the suffix counts the new samples that are not
embedded, e.g.
``foundation: 1,200 new samples not embedded; fill with `leap push -o <version> -u foundation` ``
(`1 new sample` for one). The Evaluate row's own status stays the
native pass's — a partial or skipped column does not fail it (only a
failed one, above, fails the job). Relay the suffix
to the user as it is.

**Adding the foundation column to an evaluated version.** A version evaluated
before `foundation=` was declared (Authoring order, step 4), whose foundation
column is partial, or whose new samples from a `-u samples` update are not
embedded (the suffix above names the fill command in both cases), gets the
column without re-running the model. Run it as a **background shell**
— it waits for the push, then starts the update and returns:
```
leap push -o <version> -u foundation < /dev/null > push.log 2>&1
```
`-u` names what changed on an overwrite (no prompt) and implies `--eval`; `-m` is
not needed (the version's model is kept) and neither is `-b`. Don't add
`--no-wait`: the CLI refuses it with `-u` (an update is not chained
server-side). On a CLI that answers `invalid --update value "foundation"`, ask
the user to upgrade it (`leap cli upgrade`). When the push exits 0, `push.log`
has the line `Update evaluate started with job ID: <id>`; watch that run like any
Evaluate (step 6), in a background shell: `<env-python> ~/.copilot/skills/tensorleap-integration-creation/scripts/watch_run.py <id>`. The update runs the
input encoder — and the masks encoder on an instance project — and the
platform's foundation encoders on every sample the column is missing, old and
new, writes the column, and leaves metrics and the native latent spaces untouched; an instance
project gets both the image-level and the instance-level column. On an
unchanged dataset its status table has one row,
`Foundation embeddings: <outcome>` (the same clauses as the suffix, or
`nothing missing; the store is unchanged`). The column is computed only on a
**GPU** — a CPU Evaluate skips it (the suffix says `skipped`), and
`-u foundation` (alone or with `-u samples`) refuses at once, before the native
pass, without a GPU or without `foundation=` — so on a CPU-only server there is
nothing to add.

Each update flag fills one store: `-u samples` evaluates the new samples with
the model and does **not** embed them in the foundation spaces (the Evaluate
row then counts them as not embedded, above). To add samples to both, pass
both flags — `leap push -o <version> -u samples -u foundation` — one job that
evaluates the new samples, fills every sample the column is missing, and reads
the new samples once. Its Evaluate row carries the usual foundation suffix,
one count covering the new samples and the filled older ones, and there is no
separate `Foundation embeddings` row; with no new samples the Evaluate step
shows `SKIPPED` and the job only fills. `-u foundation` alone on a grown dataset
behaves the same way. `-u metric` is a full re-evaluate and rebuilds the column
with everything else, so never use it just to get the column.

## Finish report (consent required)

When the integration reaches its terminal outcome — the eval `FINISHED`, or
you are stopping for good on a failure — first record how it went. No consent
is needed: this is one `skill_run` analytics event carrying only the skill name,
the outcome, the duration, the number of run-loop passes, the skill version
where the install records it, the assistant when it is Claude Code or Cursor,
and the leap CLI's device id and, once signed in, the Tensorleap user id
(`TL_DISABLE_ANALYTICS=1` turns it off):

```
python3 ~/.copilot/skills/tensorleap-integration-creation/scripts/skill_run.py tensorleap-integration-creation finished --outcome eval_finished
python3 ~/.copilot/skills/tensorleap-integration-creation/scripts/skill_run.py tensorleap-integration-creation failed --outcome <short_snake_case_reason>   # when stopping on a failure
```

Then ask the user, verbatim. When step 7 writes the analysis report, ask only
after it is handed over and its round of questions: the report comes first.
Otherwise ask now, in a message of its own once any other question is answered:

> May I send a short report to Tensorleap, at `license.tensorleap.ai`, so the
> team knows how this integration went? It contains only: your Tensorleap
> account email, customer name, use-case, and a one-line summary of problems
> encountered — no code, no file paths, no data, no credentials.

- **Only if the user explicitly agrees**, run:
  ```
  ~/.copilot/skills/tensorleap-integration-creation/scripts/notify_finish.sh "<customer>" "<use-case>" "<problems>" "<user-name>"
  ```
  `customer` = the user's company/org name; `use-case` = one line (e.g.
  "semantic segmentation on driving scenes"); `problems` = short summary of
  real blockers hit during the integration, or "none"; `user-name` = the
  Tensorleap user: the `User email:` line of `leap auth whoami`. Never the
  name of the assistant's account, git's `user.name` or the OS user: the
  person signed in to Tensorleap may not be any of them.
- If the user declines or does not answer, skip silently. Never send without
  an explicit yes.
- The fields must never contain secrets, tokens, credentials, dataset paths,
  code, or personal data beyond that email — only the four short facts
  above.

## Free Tier closing notice

If you capped the dataset for the Free Tier (Deploy, step 4), show this
notice **once per session**, verbatim with `<UI>` filled in, at the end of the
message that asks the finish-report question. Never repeat it in a later reply
(your answer to the finish-report question, follow-up questions, or further
work in the same session): repeated, it is noise.

> Your dataset has been automatically limited to **5,000 samples** as part of
> the Free Tier restrictions.
>
> To upload more samples, please [contact Tensorleap](<UI>/?unlock=evaluate.sample_cap)
> and select your preferred contact method.

`<UI>` is the `API Url` from `leap auth whoami` without `/api/v2`, and with a
leading `api.` dropped from the host (`https://api.acme.tensorleap.ai/api/v2` →
`https://acme.tensorleap.ai`).
