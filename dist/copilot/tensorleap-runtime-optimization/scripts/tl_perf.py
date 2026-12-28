#!/usr/bin/env python3
"""tl_perf — measurement CLI for the tensorleap-runtime-optimization skill.

Runs inside the integration's own Python environment (it imports code_loader).
Stdlib + numpy + code_loader; psutil is used when present. Python 3.8+.

Subcommands:
  preflight  environment, devices, code-loader features, integration + model load
  floor      standalone model inference time (percentiles, batch-size sweep)
  fit        per-sample size and server memory/disk headroom per batch size
  profile    every integration component, run the way Tensorleap runs it
  score      rank optimization candidates from a profile
  compare    equivalence + timing/memory delta against the baseline
  restore    put the code back to the last accepted run (perf_code.py)
  report     render report.json into report.md
  online     online diagnostics of one Tensorleap run: plan / collect / analyze
             (perf_online.py)

Every subcommand writes JSON under --out (default: tensorleap/runtime-optimization/
in the integration root) and prints a short human summary.

Exit codes:
  0 ok            2 blocker                 3 integration invalid
  4 env mismatch  5 predicted not to fit    6 model won't load
  7 run failed    8 not equivalent          9 no gain
  10 memory regression                      11 invalid report.json
  20 online collect: the run is still going (run the same command again)
"""

import argparse
import collections
import contextlib
import cProfile
import datetime
import enum
import functools
import inspect
import io
import json
import math
import os
import platform
import pstats
import random
import re
import shutil
import subprocess
import sys
import time
import traceback

EXIT_OK = 0
EXIT_BLOCKER = 2
EXIT_INVALID_INTEGRATION = 3
EXIT_ENV_MISMATCH = 4
EXIT_NOT_FIT = 5
EXIT_MODEL_LOAD = 6
EXIT_RUN_FAILED = 7
EXIT_NOT_EQUIVALENT = 8
EXIT_NO_GAIN = 9
EXIT_MEMORY_REGRESSION = 10
EXIT_BAD_REPORT = 11
EXIT_RUNTIME_REGRESSION = 12
EXIT_BATCH_UNSUPPORTED = 13

DEFAULT_OUT = os.path.join("tensorleap", "runtime-optimization")
# Tensorleap runs import + preprocess again in every worker process it starts: the evaluation
# pod, each generic-process pod (the engine scales these with the load, up to 30 per job) and
# the visualizer workers. Expected totals charge startup this many times; 4 is a conservative
# floor. Pass --startup-workers with the count the user's server runs when it is known.
DEFAULT_STARTUP_WORKERS = 4
# 2: float16 metric/loss inputs, losses one sample at a time (profiles without "format" are 1)
PROFILE_FORMAT = 2
DEFAULT_BATCH_SIZES = "1,2,4,8,16,32,64"

# Measurement stability: keep code-loader's usage analytics off the timed path.
_ANALYTICS_OFF = bool(os.environ.get("TL_DISABLE_ANALYTICS"))
os.environ.setdefault("TL_DISABLE_ANALYTICS", "1")
# Headless: a plt.show() in integration code must not open (and block on) a GUI window.
os.environ.setdefault("MPLBACKEND", "Agg")

try:
    from skill_run import skill_run
except ImportError:  # source tree: build/generate.py copies the shared helper into scripts/
    sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "_shared", "scripts"))
    try:
        from skill_run import skill_run
    except ImportError:
        def skill_run(*args, **kwargs):
            pass


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def percentiles(values):
    """mean + P50/P90/P95/P99 (linear interpolation) + min/max/n, in the input's unit."""
    if not values:
        return {"n": 0}
    xs = sorted(values)
    n = len(xs)

    def q(p):
        if n == 1:
            return xs[0]
        pos = (n - 1) * p
        lo = int(pos)
        hi = min(lo + 1, n - 1)
        return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)

    return {
        "n": n,
        "mean": sum(xs) / n,
        "p50": q(0.50),
        "p90": q(0.90),
        "p95": q(0.95),
        "p99": q(0.99),
        "min": xs[0],
        "max": xs[-1],
    }


def finding(level, code, message, **extra):
    item = {"level": level, "code": code, "message": message}
    item.update(extra)
    return item


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, default=str)
        fh.write("\n")


def out_dir(args):
    return args.out if os.path.isabs(args.out) else os.path.join(args.root, args.out)


OUT_GITIGNORE = """# tl_perf measurement artifacts: large and machine-specific. Only the deliverables are kept.
*
!.gitignore
!report.md
!report.json
!optimization-log.md
!static.json
"""


def ensure_out(path):
    """Create the output dir with its own .gitignore, so measurement artifacts never land
    in the user's commits whatever the repo's own .gitignore says."""
    os.makedirs(path, exist_ok=True)
    ignore = os.path.join(path, ".gitignore")
    if not os.path.exists(ignore):
        with open(ignore, "w", encoding="utf-8") as fh:
            fh.write(OUT_GITIGNORE)


def fmt_ms(seconds):
    return "%.3f ms" % (seconds * 1000.0)


@contextlib.contextmanager
def captured_stdout():
    """User integration code prints freely; keep it out of our output but keep it."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        yield buf


@contextlib.contextmanager
def working_dir(path):
    """Integration code resolves relative paths from its own root, as on the platform."""
    prev = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


# --------------------------------------------------------------------------- #
# Environment
# --------------------------------------------------------------------------- #

def cpu_info():
    info = {"logical_cores": os.cpu_count(), "machine": platform.machine(),
            "processor": platform.processor() or None}
    if sys.platform == "darwin":
        try:
            info["model"] = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
    return info


def memory_info():
    info = {"total_gb": None, "available_gb": None, "source": None}
    try:
        import psutil  # optional
        vm = psutil.virtual_memory()
        info.update(total_gb=vm.total / 2 ** 30, available_gb=vm.available / 2 ** 30,
                    source="psutil")
        return info
    except ImportError:
        pass
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        info.update(total_gb=total / 2 ** 30, source="sysconf")
    except (ValueError, OSError, AttributeError):
        pass
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        info["available_gb"] = int(line.split()[1]) / 2 ** 20
        except OSError:
            pass
    return info


def load_info():
    """1-minute load average relative to cores: timings taken on a busy machine are noisy
    and shift batch-size recommendations."""
    try:
        load1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        return None
    cores = os.cpu_count() or 1
    return {"load1": load1, "cores": cores, "busy": load1 > 0.5 * cores}


def peak_rss_gb():
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux kilobytes.
        return peak / 2 ** 30 if sys.platform == "darwin" else peak / 2 ** 20
    except (ImportError, OSError):
        return None


def disk_info(path):
    usage = shutil.disk_usage(path)
    return {"path": os.path.abspath(path), "free_gb": usage.free / 2 ** 30,
            "total_gb": usage.total / 2 ** 30}


def nvidia_gpus():
    if not shutil.which("nvidia-smi"):
        return None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def framework_info(include_tensorflow=True):
    info = {}
    try:
        import onnxruntime as ort
        info["onnxruntime"] = {"version": ort.__version__,
                               "available_providers": ort.get_available_providers()}
    except ImportError:
        info["onnxruntime"] = None
    if include_tensorflow:
        try:
            with captured_stdout():
                import tensorflow as tf
            info["tensorflow"] = {
                "version": tf.__version__,
                "gpus": [d.name for d in tf.config.list_physical_devices("GPU")],
            }
        except ImportError:
            info["tensorflow"] = None
    return info


def code_loader_info():
    try:
        import code_loader  # noqa: F401
    except ImportError:
        return None
    try:
        from importlib.metadata import version
        ver = version("code-loader")
    except Exception:
        ver = None
    features = {}
    try:
        from code_loader.contract.datasetclasses import PreprocessResponse
        features["grouped_preprocess"] = hasattr(PreprocessResponse, "is_grouped")
    except ImportError:
        features["grouped_preprocess"] = False
    try:
        import code_loader.utils as cl_utils
        features["float16_metric_simulation"] = hasattr(cl_utils, "ENGINE_STORAGE_DTYPE")
    except ImportError:
        features["float16_metric_simulation"] = False
    return {"version": ver, "features": features}


# --------------------------------------------------------------------------- #
# Integration loading
# --------------------------------------------------------------------------- #

def read_entry_file(root):
    """entryFile from leap.yaml (plain line scan; no YAML dependency)."""
    path = os.path.join(root, "leap.yaml")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip().startswith("entryFile:"):
                    value = line.split(":", 1)[1].strip().strip("'\"")
                    if value:
                        return value
    return "leap_integration.py"


def _yaml_scalar(text):
    """One plain or quoted YAML scalar, without a trailing ` # comment`."""
    text = text.strip()
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        return text[1:end] if end > 0 else text[1:]
    return re.split(r"\s+#", text, maxsplit=1)[0].strip()


def _flow_items(text):
    """The items of a flow list from the text after its `[` up to its closing `]`, split on
    commas outside quotes and `{...}` (`'{a,b}.py'` is one item), skipping ` # comments`.
    None while that `]` has not come yet (the list goes on over the next lines)."""
    items, item, quote, depth, j = [], "", None, 0, 0
    while j < len(text):
        ch = text[j]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"" and not item.strip():
            quote = ch
        elif ch == "#" and (j == 0 or text[j - 1].isspace()):
            end = text.find("\n", j)
            j = len(text) if end < 0 else end
            continue
        elif ch == "{":
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        elif ch == "," and not depth:
            items.append(item)
            item, j = "", j + 1
            continue
        elif ch == "]" and not depth:
            return items + [item]
        item += ch
        j += 1
    return None


def read_leap_yaml_patterns(root):
    """(include, exclude) glob lists from leap.yaml: block lists (`- item`) and flow lists
    (`key: [a, b]`, also over several lines), with comments (plain line scan; no YAML dependency)."""
    lists = {"include": [], "exclude": []}
    path = os.path.join(root, "leap.yaml")
    if not os.path.isfile(path):
        return None
    current, flow = None, None
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if flow is not None:
                flow[1] += line
                items = _flow_items(flow[1])
                if items is not None:
                    lists[flow[0]].extend(v for v in (_yaml_scalar(x) for x in items) if v)
                    flow = None
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not line[:1].isspace() and not stripped.startswith("-"):
                key, _, rest = stripped.partition(":")
                current = key.strip() if key.strip() in lists else None
                rest = rest.strip()
                if current and rest.startswith("["):
                    items = _flow_items(rest[1:] + "\n")
                    if items is None:
                        flow = [current, rest[1:] + "\n"]
                    else:
                        lists[current].extend(v for v in (_yaml_scalar(x) for x in items) if v)
                    current = None
                continue
            if current and stripped.startswith("-"):
                value = _yaml_scalar(stripped[1:])
                if value:
                    lists[current].append(value)
    return lists["include"], lists["exclude"]


def _glob_regex(pattern, include=False):
    """A doublestar glob (what `leap push` matches leap.yaml patterns with) as a regex. An
    include pattern is joined to the project dir, which drops a leading `./`; an exclude
    pattern is matched as written against the relative path, so `./x/**` excludes nothing. A `{`
    with no closing `}` is a plain character."""
    pattern = pattern.replace("\\", "/")
    if include and pattern.startswith("./"):
        pattern = pattern[2:]
    opens, closed = [], set()
    for j, ch in enumerate(pattern):
        if ch == "{":
            opens.append(j)
        elif ch == "}" and opens:
            closed.add(opens.pop())
    out, i, depth = "", 0, 0
    while i < len(pattern):
        if pattern[i] == "{" and i in closed:
            out, i, depth = out + "(?:", i + 1, depth + 1
        elif pattern[i] == "}" and depth:
            out, i, depth = out + ")", i + 1, depth - 1
        elif pattern[i] == "," and depth:
            out, i = out + "|", i + 1
        elif pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + "$")


def push_would_upload(root, rel_path):
    """Whether `leap push` from `root` would upload `rel_path`: matched by an include pattern
    (none listed = everything) and by no exclude pattern. None without a leap.yaml."""
    patterns = read_leap_yaml_patterns(root)
    if patterns is None:
        return None
    include, exclude = patterns
    rel_path = rel_path.replace(os.sep, "/")
    if not any(_glob_regex(p, include=True).match(rel_path) for p in (include or ["**"])):
        return False
    return not any(_glob_regex(p).match(rel_path) for p in exclude + [".tensorleap/**"])


def _upload_findings(args, findings):
    """tl_perf writes hundreds of MB of snapshots under its output dir. `leap push` does not read
    the dir's .gitignore, so when leap.yaml's patterns reach it the next push uploads them all
    and stops at a large-file prompt."""
    rel = os.path.relpath(os.path.abspath(out_dir(args)), os.path.abspath(args.root)).replace(os.sep, "/")
    if rel.startswith(".."):
        return
    if push_would_upload(args.root, rel + "/runs/001/snapshot/snapshot.npz"):
        findings.append(finding(
            "warn", "push-uploads-artifacts",
            "leap.yaml would upload this tool's output dir (%s/) on the next `leap push`: its "
            "measurement files can reach hundreds of MB and the push stops at a large-file prompt. "
            "Add this line under `exclude:` in leap.yaml (create the list if it is missing) and "
            "commit it on its own: - %s/**" % (rel, rel), exclude_pattern="%s/**" % rel))


def _state_name(state):
    return getattr(state, "name", str(state))


def _instance_row_ids(loader, state):
    """Ids of a state's element-instance rows (`<parent>_<k>`). They are not samples of their
    own: the engine builds each one from its parent with get_sample(parent, instance_id=k)."""
    try:
        resp = loader._preprocess_result()[state]
    except Exception:
        return set()
    return set(getattr(resp, "instance_to_sample_ids_mappings", None) or {})


def _flat_ids(ids):
    if ids and isinstance(ids[0], (list, tuple)):
        return [sid for group in ids for sid in group]
    return list(ids)


class Integration:
    """A loaded integration: LeapLoader + check_dataset result + sample ids."""

    def __init__(self, root, entry):
        self.root = os.path.abspath(root)
        self.entry = entry
        self.loader = None
        self.result = None
        self.sample_ids = {}      # state name -> flat list of sample ids
        self.states = {}          # state name -> DataStateEnum
        self.grouped = False
        self.log = ""

    def load(self):
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        from code_loader import LeapLoader
        with working_dir(self.root), captured_stdout() as buf:
            self.loader = LeapLoader(self.root, self.entry)
            self.result = self.loader.check_dataset()
            if self.result.is_valid:
                raw = self.loader.get_preprocess_sample_ids()
                for state, ids in raw.items():
                    ids = list(ids)
                    self.grouped = self.grouped or bool(ids and isinstance(ids[0], (list, tuple)))
                    name = _state_name(state)
                    rows = _instance_row_ids(self.loader, state)
                    self.sample_ids[name] = [i for i in _flat_ids(ids) if i not in rows]
                    self.states[name] = state
        self.log = buf.getvalue()
        return self

    def load_light(self, on_stage=None):
        """What a Tensorleap worker does at startup: import the integration and run
        preprocess (no validation probes). Timed as startup_seconds. `on_stage(name)` is
        called after "import", "preprocess" and "first_calls" (the memory pass uses it)."""
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        from code_loader import LeapLoader
        stage = on_stage or (lambda name: None)
        t0 = time.perf_counter()
        with working_dir(self.root), captured_stdout() as buf:
            self.loader = LeapLoader(self.root, self.entry)
            self.loader.exec_script()
            stage("import")
            raw = self.loader.get_preprocess_sample_ids()
            stage("preprocess")
            # The first get_sample of a process lazily probes every handler once per state
            # (code-loader's metadata-type table). It is a once-per-worker cost: pay it here
            # so it lands in startup instead of skewing the first sample.
            probe = getattr(self.loader, "_metadata_name_to_type", None)
            if callable(probe):
                try:
                    probe()
                except Exception:
                    pass
            stage("first_calls")
        self.startup_seconds = time.perf_counter() - t0
        self.groups = {}
        for state, ids in raw.items():
            ids = list(ids)
            name = _state_name(state)
            self.states[name] = state
            if ids and isinstance(ids[0], (list, tuple)):
                self.grouped = True
                self.groups[name] = [list(g) for g in ids]
            rows = _instance_row_ids(self.loader, state)
            self.sample_ids[name] = [i for i in _flat_ids(ids) if i not in rows]
        self.log = buf.getvalue()
        return self

    @property
    def valid(self):
        return bool(self.result and self.result.is_valid)

    def failed_payloads(self):
        if not self.result:
            return []
        return [{"name": p.name, "message": (getattr(p, "display", None) or {})}
                for p in self.result.payloads if not p.is_passed]

    def setup_summary(self):
        setup = self.result.setup if self.result else None
        if setup is None:
            return None
        return {
            "inputs": [{"name": i.name, "shape": list(i.shape)} for i in setup.inputs],
            # dtype: float32, or the integer type a GT encoder returns (code-loader >= 1.0.226; None before).
            "ground_truths": [{"name": o.name, "shape": list(o.shape),
                               "dtype": getattr(o, "dtype", None) or "float32"} for o in setup.outputs],
            "metadata": [m.name for m in setup.metadata],
            "metrics": [m.name for m in getattr(setup, "metrics", [])],
            "custom_losses": [c.name for c in setup.custom_losses],
            "visualizers": [v.name for v in setup.visualizers],
            "state_lengths": {k: len(v) for k, v in self.sample_ids.items()},
            "grouped": self.grouped,
        }

    def get_sample(self, state_name, sample_id):
        with working_dir(self.root), captured_stdout():
            return self.loader.get_sample(self.states[state_name], sample_id)


def _tensor_bytes(entries):
    """Bytes of one sample of these setup tensors: float32 unless an entry names its dtype (an
    integer ground truth, code-loader >= 1.0.226, travels at its own size)."""
    import numpy as np
    return sum(np.dtype(e.get("dtype") or "float32").itemsize * int(np.prod(e["shape"])) for e in entries)


def find_model_loader():
    """The integration's @tensorleap_load_model function.

    code-loader stores the user's raw integration-test function on the binder; its
    __globals__ is the integration module's namespace, where the decorated loader lives.
    """
    from code_loader.inner_leap_binder import global_leap_binder
    test_fn = getattr(global_leap_binder, "integration_test_func", None)
    if test_fn is None:
        return None, "no @tensorleap_integration_test function is registered"
    found = [v for v in getattr(test_fn, "__globals__", {}).values()
             if callable(v) and getattr(v, "__qualname__", "").startswith("tensorleap_load_model.")]
    if not found:
        return None, "no @tensorleap_load_model function found in the integration module"
    if len(found) > 1:
        return None, "more than one @tensorleap_load_model function found"
    return found[0], None


class LoadedModel:
    def __init__(self, model, framework, fixed_batch_size):
        self.model = model
        self.framework = framework
        self.fixed_batch_size = fixed_batch_size

    def device(self):
        if self.framework == "onnxruntime":
            providers = self.model.get_providers()
            gpu = [p for p in providers if p not in ("CPUExecutionProvider", "AzureExecutionProvider")]
            return {"label": "GPU" if gpu else "CPU", "providers_used": providers}
        try:
            import tensorflow as tf
            gpus = tf.config.list_logical_devices("GPU")
        except ImportError:
            gpus = []
        return {"label": "GPU" if gpus else "CPU", "tensorflow_gpus": [g.name for g in gpus]}


def static_batch_dim(model, framework):
    """The model's leading input dimension when every input fixes it to the same integer
    (e.g. an ONNX exported with batch 1), else None."""
    try:
        if framework == "onnxruntime":
            dims = [i.shape[0] if i.shape else None for i in model.get_inputs()]
        else:
            dims = [list(t.shape)[0] if len(t.shape) else None for t in model.inputs]
    except Exception:
        return None
    dims = set(dims)
    if len(dims) == 1:
        dim = dims.pop()
        if isinstance(dim, int) and not isinstance(dim, bool) and dim > 0:
            return dim
    return None


def load_model(integ):
    loader_fn, error = find_model_loader()
    if loader_fn is None:
        raise RuntimeError(error)
    with working_dir(integ.root), captured_stdout():
        handle = loader_fn()
    model = getattr(handle, "model", handle)
    try:
        import onnxruntime as ort
        is_onnx = isinstance(model, ort.InferenceSession)
    except ImportError:
        is_onnx = False
    framework = "onnxruntime" if is_onnx else "keras"
    fixed = getattr(handle, "fixed_batch_size", None) or static_batch_dim(model, framework)
    return LoadedModel(model, framework, fixed)


# --------------------------------------------------------------------------- #
# Model inputs + inference
# --------------------------------------------------------------------------- #

_ORT_DTYPES = {
    "tensor(float)": "float32", "tensor(double)": "float64", "tensor(float16)": "float16",
    "tensor(int64)": "int64", "tensor(int32)": "int32", "tensor(uint8)": "uint8",
    "tensor(int8)": "int8", "tensor(bool)": "bool",
}


def model_input_specs(lm):
    specs = []
    if lm.framework == "onnxruntime":
        for i in lm.model.get_inputs():
            shape = [d if isinstance(d, int) and d > 0 else None for d in i.shape]
            specs.append({"name": i.name, "shape": shape,
                          "dtype": _ORT_DTYPES.get(i.type, "float32")})
    else:
        for t in lm.model.inputs:
            shape = [d if isinstance(d, int) else None for d in list(t.shape)]
            dtype = getattr(t.dtype, "name", None) or str(t.dtype)
            specs.append({"name": getattr(t, "name", "input"), "shape": shape, "dtype": dtype})
    return specs


def _shape_matches(per_sample_shape, spec_shape):
    spec = spec_shape[1:]
    if len(per_sample_shape) != len(spec):
        return False
    return all(s is None or s == d for s, d in zip(spec, per_sample_shape))


def map_inputs(specs, dataset_inputs):
    """Model input -> dataset input encoder name: same name first, else the first unused
    encoder with a compatible per-sample shape. None if any model input has no match."""
    mapping, used = {}, set()
    for spec in specs:
        name = spec["name"].split(":")[0]
        if name in dataset_inputs and _shape_matches(dataset_inputs[name], spec["shape"]):
            choice = name
        else:
            choice = next((k for k, shape in dataset_inputs.items()
                           if k not in used and _shape_matches(shape, spec["shape"])), None)
        if choice is None:
            return None
        mapping[spec["name"]] = choice
        used.add(choice)
    return mapping


def real_input_pool(integ, specs, k):
    """Up to k real samples mapped onto the model inputs (see map_inputs), plus the mapping.
    (None, None) when the inputs can't be matched; synthetic inputs are used then."""
    import numpy as np
    for state, ids in integ.sample_ids.items():
        if not ids:
            continue
        first = integ.get_sample(state, ids[0])
        shapes = {name: np.asarray(a).shape for name, a in first.inputs.items()}
        mapping = map_inputs(specs, shapes)
        if mapping is None:
            return None, None
        pool = []
        for sid in ids[:k]:
            sample = first if sid == ids[0] else integ.get_sample(state, sid)
            pool.append([np.asarray(sample.inputs[mapping[s["name"]]]) for s in specs])
        return pool, mapping
    return None, None


def make_batch(specs, bs, pool, rng):
    import numpy as np
    batch = []
    for j, spec in enumerate(specs):
        if pool:
            rows = [pool[i % len(pool)][j] for i in range(bs)]
            batch.append(np.stack(rows).astype(spec["dtype"], copy=False))
            continue
        if any(d is None for d in spec["shape"][1:]):
            raise ValueError("input %r has dynamic dimensions %s and no dataset sample matches it"
                             % (spec["name"], spec["shape"]))
        shape = [bs] + spec["shape"][1:]
        if spec["dtype"].startswith("float"):
            batch.append(rng.random(shape).astype(spec["dtype"]))
        else:
            batch.append(np.zeros(shape, dtype=spec["dtype"]))
    return batch


def run_model(lm, specs, batch):
    import numpy as np
    if lm.framework == "onnxruntime":
        # Feed each input in the model's declared dtype (an encoder may return float32 for
        # an int64 input, which the integration test accepts); onnxruntime itself won't cast.
        feed = {}
        for s, a in zip(specs, batch):
            a = np.asarray(a)
            if s.get("dtype") and a.dtype != np.dtype(s["dtype"]):
                a = a.astype(s["dtype"])
            feed[s["name"]] = a
        outs = lm.model.run(None, feed)
        return [np.asarray(o) for o in outs]
    out = lm.model(batch if len(batch) > 1 else batch[0], training=False)
    outs = out if isinstance(out, (list, tuple)) else [out]
    return [np.asarray(o) for o in outs]  # forces completion of async device work


def knee(entries, gain):
    """(entry, reached): the smallest batch size from which no larger one adds `gain` P50
    throughput or more per doubling (diminishing returns). Checking every larger size, not
    only the next, keeps a plateau at small sizes from hiding a later rise (CPU inference is
    often flat from 1 to 4 and then climbs). A "fraction of peak" rule flips between runs
    when the curve is flat; the per-doubling rule doesn't. reached=False means throughput
    was still climbing at the largest batch tried."""
    for i, cur in enumerate(entries):
        tp_cur = cur["throughput_p50_samples_per_second"]
        if all(nxt["throughput_p50_samples_per_second"] <
               tp_cur * (1.0 + gain * math.log2(nxt["batch_size"] / float(cur["batch_size"])))
               for nxt in entries[i + 1:]):
            return cur, i < len(entries) - 1 or len(entries) == 1
    return entries[-1], len(entries) == 1


def time_batches(lm, specs, batch, warmup, min_iters, max_iters, min_seconds):
    for _ in range(warmup):
        run_model(lm, specs, batch)
    times = []
    start = time.perf_counter()
    while len(times) < max_iters:
        t0 = time.perf_counter()
        run_model(lm, specs, batch)
        times.append(time.perf_counter() - t0)
        if len(times) >= min_iters and time.perf_counter() - start >= min_seconds:
            break
    return times


# --------------------------------------------------------------------------- #
# preflight
# --------------------------------------------------------------------------- #

def cmd_preflight(args):
    _perf_code().save_start(args.root, out_dir(args))
    report = {
        "python": platform.python_version(),
        "platform": "%s-%s" % (sys.platform, platform.machine()),
        "cpu": cpu_info(),
        "memory": memory_info(),
        "disk": disk_info(args.root),
        "nvidia_gpus": nvidia_gpus(),
        "code_loader": code_loader_info(),
        "findings": [],
    }
    findings = report["findings"]

    if report["code_loader"] is None:
        findings.append(finding("blocker", "code-loader-missing",
                                "code_loader is not importable in this Python environment; "
                                "run tl_perf inside the integration's environment."))
        return _finish_preflight(args, report)

    report["load"] = load_info()
    if report["load"] and report["load"]["busy"]:
        findings.append(finding("warn", "machine-busy",
                                "Load average %.1f on %d cores: timings will be noisy and the "
                                "recommended batch size may shift. Measure on a quiet machine."
                                % (report["load"]["load1"], report["load"]["cores"])))
    mem = report["memory"]
    if mem["total_gb"] is not None and mem["total_gb"] < 8:
        findings.append(finding("warn", "low-ram", "Less than 8 GB of RAM (%.1f GB)." % mem["total_gb"]))
    if mem["available_gb"] is not None and mem["total_gb"] and mem["available_gb"] < 0.2 * mem["total_gb"]:
        findings.append(finding("warn", "ram-busy", "Less than 20%% of RAM is available (%.1f GB); "
                                "measurements will be noisy." % mem["available_gb"]))
    if report["disk"]["free_gb"] < 2:
        findings.append(finding("blocker", "low-disk", "Less than 2 GB free at %s." % report["disk"]["path"]))
    _upload_findings(args, findings)

    integ = Integration(args.root, args.entry or read_entry_file(args.root))
    try:
        integ.load()
    except Exception as exc:  # user code raised while loading
        findings.append(finding("invalid", "integration-load-failed", repr(exc)))
        report["integration"] = {"entry": integ.entry, "valid": False}
        return _finish_preflight(args, report)

    report["integration"] = {
        "entry": integ.entry,
        "valid": integ.valid,
        "general_error": integ.result.general_error,
        "failed_checks": integ.failed_payloads(),
        "setup": integ.setup_summary(),
    }
    if not integ.valid:
        findings.append(finding("invalid", "integration-invalid",
                                "check_dataset() failed; fix the integration before optimizing it."))

    uses_keras = True
    if not args.no_model:
        try:
            lm = load_model(integ)
            uses_keras = lm.framework == "keras"
            report["model"] = {"framework": lm.framework, "device": lm.device(),
                               "fixed_batch_size": lm.fixed_batch_size,
                               "inputs": model_input_specs(lm)}
        except Exception as exc:
            findings.append(finding("invalid", "model-load-failed", repr(exc)))

    report["frameworks"] = framework_info(include_tensorflow=uses_keras)
    _device_findings(report, findings)
    return _finish_preflight(args, report)


def _device_findings(report, findings):
    model = report.get("model")
    gpus = report.get("nvidia_gpus")
    if not model:
        return
    label = model["device"]["label"]
    if gpus and label == "CPU":
        findings.append(finding(
            "mismatch", "gpu-unused",
            "An NVIDIA GPU is present but the model runs on CPU (%s). Install the GPU build of "
            "the model runtime so the floor is measured on the GPU." % model["framework"],
            gpus=gpus))
    if not gpus and label == "CPU":
        findings.append(finding(
            "info", "cpu-floor",
            "The model runs on CPU here, so the local floor is a CPU floor. It is valid for local "
            "before/after comparisons; server inference may run on a GPU."))


def _finish_preflight(args, report):
    levels = {f["level"] for f in report["findings"]}
    if "blocker" in levels:
        code = EXIT_BLOCKER
    elif "invalid" in levels:
        code = EXIT_INVALID_INTEGRATION
    elif "mismatch" in levels:
        code = EXIT_ENV_MISMATCH
    else:
        code = EXIT_OK
    report["exit_code"] = code
    path = os.path.join(out_dir(args), "preflight.json")
    write_json(path, report)

    print("tl_perf preflight")
    cl = report.get("code_loader") or {}
    print("  python %s on %s, %s cores, %.1f GB RAM" % (
        report["python"], report["platform"], report["cpu"]["logical_cores"],
        report["memory"]["total_gb"] or 0))
    print("  code-loader %s  features=%s" % (cl.get("version"), cl.get("features")))
    integ = report.get("integration")
    if integ:
        setup = integ.get("setup") or {}
        print("  integration %s: %s  states=%s  grouped=%s" % (
            integ["entry"], "valid" if integ["valid"] else "INVALID",
            setup.get("state_lengths"), setup.get("grouped")))
    if report.get("model"):
        m = report["model"]
        print("  model: %s on %s  fixed_batch_size=%s" % (
            m["framework"], m["device"]["label"], m["fixed_batch_size"]))
    for f in report["findings"]:
        print("  [%s] %s: %s" % (f["level"].upper(), f["code"], f["message"]))
    print("  -> %s (exit %d)" % (path, code))
    return code


# --------------------------------------------------------------------------- #
# floor
# --------------------------------------------------------------------------- #

def cmd_floor(args):
    import numpy as np
    integ = Integration(args.root, args.entry or read_entry_file(args.root))
    try:
        integ.load()
        lm = load_model(integ)
    except Exception as exc:
        print("tl_perf floor: model could not be loaded: %r" % (exc,), file=sys.stderr)
        return EXIT_MODEL_LOAD

    specs = model_input_specs(lm)
    pool, mapping = real_input_pool(integ, specs, args.pool) if integ.valid else (None, None)
    rng = np.random.default_rng(0)

    if lm.fixed_batch_size:
        batch_sizes = [lm.fixed_batch_size]
    else:
        batch_sizes = [int(x) for x in args.batch_sizes.split(",") if x.strip()]

    sweep = []
    for bs in batch_sizes:
        entry = {"batch_size": bs}
        try:
            batch = make_batch(specs, bs, pool, rng)
            times = time_batches(lm, specs, batch, args.warmup, args.min_iters,
                                 args.max_iters, args.min_seconds)
        except Exception as exc:  # OOM or shape trouble: larger batches won't do better
            entry["error"] = repr(exc)
            sweep.append(entry)
            break
        stats = percentiles(times)
        entry.update(batch_seconds=stats,
                     per_sample_mean_seconds=stats["mean"] / bs,
                     throughput_samples_per_second=bs / stats["mean"],
                     throughput_p50_samples_per_second=bs / stats["p50"])
        sweep.append(entry)

    ok = [e for e in sweep if "error" not in e]
    if not ok:
        print("tl_perf floor: no batch size ran successfully: %s" % sweep, file=sys.stderr)
        return EXIT_MODEL_LOAD

    recommended, knee_reached = knee(ok, args.knee_gain)
    report = {
        "framework": lm.framework,
        "device": lm.device(),
        "environment": {"platform": "%s-%s" % (sys.platform, platform.machine()),
                        "cpu": cpu_info().get("model") or platform.processor()},
        "inputs": specs,
        "input_source": "dataset" if pool else "synthetic",
        "input_mapping": mapping,
        "fixed_batch_size": lm.fixed_batch_size,
        "sweep": sweep,
        "recommended_batch_size": recommended["batch_size"],
        "knee_gain": args.knee_gain,
        "knee_reached": knee_reached,
        "t_inf_per_sample_mean_seconds": recommended["per_sample_mean_seconds"],
        "peak_rss_gb": peak_rss_gb(),
        "load": load_info(),
    }
    path = os.path.join(out_dir(args), "floor.json")
    write_json(path, report)

    print("tl_perf floor: %s on %s (inputs: %s%s)" % (
        lm.framework, report["device"]["label"], report["input_source"],
        " %s" % mapping if mapping else ""))
    print("  %6s %12s %12s %12s %14s" % ("batch", "p50/batch", "p99/batch", "mean/sample", "samples/s"))
    for e in sweep:
        if "error" in e:
            print("  %6d  failed: %s" % (e["batch_size"], e["error"][:80]))
            continue
        b = e["batch_seconds"]
        print("  %6d %12s %12s %12s %14.1f" % (
            e["batch_size"], fmt_ms(b["p50"]), fmt_ms(b["p99"]),
            fmt_ms(e["per_sample_mean_seconds"]), e["throughput_samples_per_second"]))
    print("  recommended batch size %d; floor = %s per sample (mean)" % (
        report["recommended_batch_size"], fmt_ms(report["t_inf_per_sample_mean_seconds"])))
    if not knee_reached and not lm.fixed_batch_size:
        print("  note: throughput was still rising at batch %d; larger batches may be faster "
              "(re-run with a larger --batch-sizes)" % recommended["batch_size"])
    print("  -> %s" % path)
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Handler instrumentation (the registry code-loader dispatches through)
# --------------------------------------------------------------------------- #

class Recorder:
    """Per-call timings of instrumented handlers, tagged with the current block/sample."""

    def __init__(self):
        self.calls = []          # (block, kind, name, sample_key, seconds, rows)
        self.block = None
        self.sample = None
        self.rows = 1

    def set(self, block, sample=None, rows=1):
        self.block, self.sample, self.rows = block, sample, rows

    def wrap(self, kind, name, fn):
        recorder = self

        @functools.wraps(fn)
        def timed(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                recorder.calls.append((recorder.block, kind, name, recorder.sample,
                                       time.perf_counter() - t0, recorder.rows))

        # code-loader reads handler annotations with inspect.getfullargspec, which ignores
        # __wrapped__ but honors __signature__: keep the handler's own signature visible.
        try:
            timed.__signature__ = inspect.signature(fn, follow_wrapped=False)
        except (TypeError, ValueError):
            pass
        return timed


def iter_registry():
    """(handler object, kind, name) for every registered handler."""
    from code_loader.inner_leap_binder import global_leap_binder
    sc = global_leap_binder.setup_container
    if getattr(sc, "preprocess", None) is not None:
        yield sc.preprocess, "preprocess", "preprocess"
    for h in getattr(sc, "inputs", None) or []:
        yield h, "input", h.name
    for h in getattr(sc, "ground_truths", None) or []:
        yield h, "gt", h.name
    for h in getattr(sc, "metadata", None) or []:
        yield h, "metadata", h.name
    for h in getattr(sc, "metrics", None) or []:
        yield h, "metric", h.metric_handler_data.name
    for h in getattr(sc, "instance_metrics", None) or []:   # tensorleap_custom_instances_metric
        yield h, "metric", h.metric_handler_data.name
    for h in getattr(sc, "custom_loss_handlers", None) or []:
        yield h, "loss", h.custom_loss_handler_data.name
    for h in getattr(sc, "visualizers", None) or []:
        yield h, "visualizer", h.visualizer_handler_data.name
    if getattr(sc, "custom_latent_space", None) is not None:
        yield sc.custom_latent_space, "custom_latent_space", "custom_latent_space"
    for h in getattr(sc, "instance_masks", None) or []:      # tensorleap_instances_masks_encoder
        yield h, "instance_mask", h.name
    fp = getattr(sc, "false_positive_instances", None)       # tensorleap_false_positive_instances_encoder
    if fp is not None:
        yield fp, "false_positive", fp.name


# --------------------------------------------------------------------------- #
# Element instances: the masks encoders and the false-positive encoder, profiled only
# when the integration registers them, on every state (unlabeled included).
# --------------------------------------------------------------------------- #

def instance_encoders():
    """(masks encoders registered?, false-positive encoder registered?)"""
    from code_loader.inner_leap_binder import global_leap_binder
    sc = global_leap_binder.setup_container
    return bool(getattr(sc, "instance_masks", None)), getattr(sc, "false_positive_instances", None) is not None


def instance_count(integ, state, sid):
    """Element instances of one sample, from the preprocess result (0 when it has none)."""
    resp = integ.loader._preprocess_result()[integ.states[state]]
    mapping = getattr(resp, "sample_ids_to_instance_mappings", None) or {}
    ids = mapping.get(sid)
    if ids is None:
        ids = mapping.get(str(sid))
    return len(ids or [])


class InstanceOutputs:
    """What the instance encoders return: count, bytes, and each (shape, dtype) seen. A mask
    held as more than one H x W grid, or in a wider dtype than it needs, shows here."""

    def __init__(self):
        self.out = {}

    def add(self, kind, instances):
        import numpy as np
        e = self.out.setdefault(kind, {"calls": 0, "instances": 0, "mask_bytes": 0, "shapes": {}})
        e["calls"] += 1
        for inst in instances or []:
            if inst is None:
                continue
            e["instances"] += 1
            mask = getattr(inst, "mask", None)
            if mask is None:
                continue
            a = np.asarray(mask)
            e["mask_bytes"] += int(a.nbytes)
            key = "%s %s" % (tuple(a.shape), a.dtype)
            e["shapes"][key] = e["shapes"].get(key, 0) + 1

    def summary(self, n_rows):
        out = {}
        for kind, e in self.out.items():
            out[kind] = dict(e, mask_bytes_per_sample=e["mask_bytes"] / n_rows if n_rows else None,
                             instances_per_sample=e["instances"] / n_rows if n_rows else None)
        return out


def run_instance_masks(integ, state, sid):
    """Every instance row of one sample, built the way the evaluation builds it:
    get_sample(state, parent, instance_id=k), which runs the parent's encoders again plus the
    masks encoders for instance k. Returns the instances' ElementInstance objects."""
    out = []
    for k in range(instance_count(integ, state, sid)):
        with working_dir(integ.root), captured_stdout():
            row = integ.loader.get_sample(integ.states[state], sid, instance_id=k)
        out.extend((getattr(row, "instance_masks", None) or {}).values())
    return out


def prediction_dict(integ, preds):
    """Predictions keyed the way the engine hands them to the false-positive encoder."""
    try:
        names = list(integ.loader.get_prediction_names_in_order())
    except Exception:
        names = []
    if len(names) != len(preds):
        names = ["prediction_%d" % k for k in range(len(preds))]
    return dict(zip(names, preds))


def engine_mask(mask):
    """An instance mask as the engine keeps it: one 2-D boolean grid, `mask > 0`, channels
    collapsed with any() (engine: utils/mathpy/mask_resize._to_2d_bool). Two masks that give
    the same grid are the same output, whatever dtype or float values they were returned in."""
    import numpy as np
    a = np.asarray(mask)
    if a.ndim == 3:
        return np.any(a > 0, axis=int(np.argmin(a.shape)))
    return a > 0


def instance_record(inst):
    """An ElementInstance as the engine reads it, for the equivalence snapshot."""
    if inst is None:
        return None
    return {"name": inst.name,
            "mask": None if getattr(inst, "mask", None) is None else engine_mask(inst.mask),
            "instance_metadata": getattr(inst, "instance_metadata", None),
            "instance_metrics": getattr(inst, "instance_metrics", None),
            "score": getattr(inst, "score", None),
            "matched_gt": getattr(inst, "matched_gt", None)}


def run_false_positives(integ, state, row_ids, preds):
    """The false-positive encoder on one batch, after inference: one list per sample."""
    with working_dir(integ.root), captured_stdout():
        return integ.loader.get_false_positive_instances(integ.states[state], list(row_ids),
                                                         prediction_dict(integ, preds))


def _user_function(fn, root, depth=0):
    """The integration's own function behind a registered handler. code-loader registers
    wrapper closures (numpy_encoder_function, inner_without_validate, ...) that hold the
    user function in a closure cell."""
    fn = inspect.unwrap(fn)
    code = getattr(fn, "__code__", None)
    if code is not None and _is_user_frame(code.co_filename, root):
        return fn
    if depth >= 4:
        return None
    for cell in getattr(fn, "__closure__", None) or ():
        try:
            content = cell.cell_contents
        except ValueError:
            continue
        if callable(content) and hasattr(content, "__code__"):
            found = _user_function(content, root, depth + 1)
            if found is not None:
                return found
    return None


def handler_function_names(root):
    """{"kind:name": the integration function behind it}, to attribute diagnostics to
    handlers. Built-in handlers (not defined in the integration) are omitted."""
    root = os.path.realpath(root)
    names = {}
    for handler, kind, name in iter_registry():
        fn = getattr(handler, "function", None)
        user = _user_function(fn, root) if fn is not None else None
        if user is not None:
            names["%s:%s" % (kind, name)] = user.__name__
    return names


def instrument_registry(recorder):
    for handler, kind, name in iter_registry():
        fn = getattr(handler, "function", None)
        if fn is not None and kind != "preprocess":
            handler.function = recorder.wrap(kind, name, fn)


def handler_stats(recorder, blocks, n_rows, exclude=()):
    """Per-handler stats; calls tagged with a sample in `exclude` (process warm-up) are left out."""
    out = {}
    for block, kind, name, sample, seconds, rows in recorder.calls:
        if block not in blocks or sample in exclude:
            continue
        e = out.setdefault("%s:%s" % (kind, name),
                           {"kind": kind, "name": name, "block": block, "_t": [], "_r": 0})
        e["_t"].append(seconds)
        e["_r"] += rows
    for e in out.values():
        times = e.pop("_t")
        e.pop("_r")
        e["calls"] = len(times)
        e["calls_per_sample"] = len(times) / n_rows if n_rows else None
        e["per_call_seconds"] = percentiles(times)
        e["per_sample_mean_seconds"] = sum(times) / n_rows if n_rows else None
    return out


def rss_now_gb():
    """Current RSS of this process: psutil, /proc (Linux) or ps (macOS); None if none works."""
    try:
        import psutil
        return psutil.Process().memory_info().rss / 2 ** 30
    except ImportError:
        pass
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 2 ** 20
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())],
                                      universal_newlines=True)
        return int(out.strip()) / 2 ** 20
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def current_rss_gb():
    now = rss_now_gb()
    return now if now is not None else peak_rss_gb()


# --------------------------------------------------------------------------- #
# How the integration test wires the model and handlers (= what the platform runs)
# --------------------------------------------------------------------------- #

class Unsupported(Exception):
    def __init__(self, message, gt_missing=False):
        Exception.__init__(self, message)
        self.gt_missing = gt_missing


def _node_type(node):
    t = getattr(node, "type", None)
    return getattr(t, "value", str(t))


def mapping_info():
    """(model_inputs {index: dataset input name}, [(kind, name, {arg: (type, source)})]).

    Only handlers wired in the integration test run on the platform, so only those are
    profiled."""
    from code_loader.inner_leap_binder import global_leap_binder
    kinds = {"Metric": "metric", "CustomLoss": "loss", "Visualizer": "visualizer"}
    model_inputs, handlers = {}, []
    for conn in getattr(global_leap_binder, "mapping_connections", None) or []:
        ntype = _node_type(conn.node)
        if ntype.startswith("Input") and not conn.node_inputs:
            suffix = ntype[len("Input"):]
            # code-loader tags a model-fed input Input0, Input1, ...; a plain "Input" is an
            # encoder the model is not fed (a metric or visualizer reads it): not a model input.
            if suffix.isdigit():
                model_inputs[int(suffix)] = conn.node.name
        elif ntype in kinds:
            args = {arg: (_node_type(nm), nm.name) for arg, nm in (conn.node_inputs or {}).items()}
            handlers.append((kinds[ntype], conn.node.name, args))
    return model_inputs, handlers


def resolve_arg(ntype, source, inputs, gts, preds):
    if ntype.startswith("Input"):
        if source in inputs:
            return inputs[source]
        raise Unsupported("input %r is not produced by an input encoder" % source)
    if ntype == "GroundTruth":
        if not gts or source not in gts:
            raise Unsupported("ground truth %r unavailable" % source, gt_missing=True)
        return gts[source]
    suffix = ntype[len("Prediction"):] if ntype.startswith("Prediction") else ""
    if suffix.isdigit():
        return preds[int(suffix)]
    raise Unsupported("argument type %s is not modeled" % ntype)


def model_feed_names(specs, model_inputs, row_inputs):
    """Dataset input name feeding each model input, from the mapping (else by shape)."""
    import numpy as np
    if model_inputs and len(model_inputs) == len(specs) and \
            all(v in row_inputs for v in model_inputs.values()):
        return [model_inputs[k] for k in sorted(model_inputs)]
    mapping = map_inputs(specs, {k: np.asarray(v).shape for k, v in row_inputs.items()})
    if mapping is None:
        raise RuntimeError("cannot match dataset inputs to model inputs %s" % specs)
    return [mapping[s["name"]] for s in specs]


# --------------------------------------------------------------------------- #
# Sample selection and fetching
# --------------------------------------------------------------------------- #

def _py(value):
    return value.item() if hasattr(value, "item") and not hasattr(value, "__len__") else value


def _sort_key(sid):
    first = sid[0] if isinstance(sid, list) else sid
    return (0, first, "") if isinstance(first, (int, float)) else (1, 0, str(first))


def select_samples(integ, per_state, seed, mode="random", first_state_only=False):
    """[[state, sample_id | [group ids]], ...].

    random:     a random subset in a random order — how the server presents samples to a
                worker by default.
    contiguous: a window of consecutive ids in sorted order — the sorted-order what-if.
    Grouped datasets are selected by whole groups."""
    rng = random.Random(seed)
    selection = []
    for state, ids in integ.sample_ids.items():
        if not ids:
            continue
        units = [[_py(s) for s in g] for g in integ.groups[state]] if state in integ.groups \
            else [_py(s) for s in ids]
        if mode == "contiguous":
            units = sorted(units, key=_sort_key)
            size = _units_for(units, per_state)
            start = rng.randrange(0, max(1, len(units) - size + 1))
            chosen = units[start:start + size]
        else:
            order = list(range(len(units)))
            rng.shuffle(order)
            chosen = [units[i] for i in order[:_units_for([units[i] for i in order], per_state)]]
        selection.extend([state, u] for u in chosen)
        if first_state_only:
            break
    return selection


def _units_for(units, rows):
    """How many leading units (samples or groups) cover `rows` rows."""
    count = total = 0
    for u in units:
        if total >= rows:
            break
        total += len(u) if isinstance(u, list) else 1
        count += 1
    return count


def snapshot_selection(integ, per_state):
    """First rows of each state in sorted id order: stable across code changes."""
    selection = []
    for state, ids in integ.sample_ids.items():
        units = [[_py(s) for s in g] for g in integ.groups[state]] if state in integ.groups \
            else [_py(s) for s in ids]
        units = sorted(units, key=_sort_key)
        selection.extend([state, u] for u in units[:_units_for(units, per_state)])
    return selection


def row_key(state, rid):
    return "%s/%s" % (state, rid)


def entry_rows(sid):
    return len(sid) if isinstance(sid, list) else 1


def fetch(integ, state, sid):
    with working_dir(integ.root), captured_stdout():
        if isinstance(sid, list):
            if hasattr(integ.loader, "get_samples"):
                return integ.loader.get_samples(integ.states[state], sid)
            return [integ.loader.get_sample(integ.states[state], s) for s in sid]
        return integ.loader.get_sample(integ.states[state], sid)


def sample_rows(sample, sid):
    """[(row_id, inputs, gt | None, metadata)] for a fetched sample or group."""
    import numpy as np
    if isinstance(sample, list):
        return [r for s, m in zip(sample, sid) for r in sample_rows(s, m)]

    def as_dict(d, pick):
        return None if d is None else {k: pick(v) for k, v in d.items()}

    if not isinstance(sid, list):
        return [(sid, as_dict(sample.inputs, np.asarray), as_dict(sample.gt, np.asarray),
                 dict(sample.metadata or {}))]
    rows = []
    for j, rid in enumerate(sid):
        def pick(v, j=j):
            return np.asarray(v[j])

        meta = {k: (v[j] if isinstance(v, (list, tuple)) and len(v) == len(sid) else v)
                for k, v in (sample.metadata or {}).items()}
        rows.append((rid, as_dict(sample.inputs, pick), as_dict(sample.gt, pick), meta))
    return rows


def chunks(selection, batch_size):
    """Consecutive entries of one state, batch_size rows at a time (metrics never mix states)."""
    state, chunk, rows = None, [], 0
    for st, sid in selection:
        if chunk and (st != state or rows >= batch_size):
            yield state, chunk
            chunk, rows = [], 0
        state = st
        chunk.append(sid)
        rows += entry_rows(sid)
    if chunk:
        yield state, chunk


def _stack(rows, field):
    import numpy as np
    if rows[0][field] is None:
        return None
    return {k: np.stack([r[field][k] for r in rows]) for k in rows[0][field]}


# --------------------------------------------------------------------------- #
# Diagnostics: file reads and repeated component calls
# --------------------------------------------------------------------------- #

_READERS = (
    ("builtins", "open"), ("numpy", "load"), ("numpy", "fromfile"), ("numpy", "loadtxt"),
    ("PIL.Image", "open"), ("cv2", "imread"), ("pandas", "read_parquet"),
    ("pandas", "read_csv"), ("pandas", "read_pickle"), ("pandas", "read_feather"),
    ("pyarrow.parquet", "read_table"), ("nibabel", "load"), ("imageio", "imread"),
    ("skimage.io", "imread"), ("torch", "load"), ("tensorflow.io", "read_file"),
)


class ReadTracker:
    """Records which files each sample reads, through common readers the integration has
    already imported (nested reader calls count once)."""

    def __init__(self):
        self.events = []          # (sample_key, reader, path)
        self.sample = None
        self._depth = 0
        self._saved = []
        self._skip = tuple(os.path.realpath(p) for p in {sys.prefix, sys.base_prefix})

    def _path(self, args, kwargs):
        target = args[0] if args else (kwargs.get("file") or kwargs.get("path")
                                       or kwargs.get("filename") or kwargs.get("fp"))
        try:
            return os.path.abspath(os.fspath(target))
        except TypeError:
            return None

    def _wrap(self, label, fn):
        tracker = self

        @functools.wraps(fn)
        def reading(*args, **kwargs):
            if tracker.sample is not None and tracker._depth == 0:
                path = tracker._path(args, kwargs)
                if path is None:
                    if label != "builtins.open":
                        tracker.events.append((tracker.sample, label, "<object>"))
                elif not path.startswith(tracker._skip) and not path.endswith((".py", ".pyc", ".so")):
                    tracker.events.append((tracker.sample, label, path))
            tracker._depth += 1
            try:
                return fn(*args, **kwargs)
            finally:
                tracker._depth -= 1
        return reading

    def install(self):
        import builtins
        for modname, attr in _READERS:
            if modname == "builtins":
                owner = builtins
            elif modname == "tensorflow.io":
                tf = sys.modules.get("tensorflow")
                owner = getattr(tf, "io", None) if tf is not None else None
            else:
                owner = sys.modules.get(modname)
            if owner is None or not hasattr(owner, attr):
                continue
            fn = getattr(owner, attr)
            try:
                setattr(owner, attr, self._wrap("%s.%s" % (modname, attr), fn))
                self._saved.append((owner, attr, fn))
            except (AttributeError, TypeError):
                continue

    def uninstall(self):
        for owner, attr, fn in self._saved:
            setattr(owner, attr, fn)
        self._saved = []

    def summary(self, n_rows):
        per_sample = {}
        for sample, label, path in self.events:
            per_sample.setdefault(sample, []).append((label, path))
        repeated, with_repeat = {}, 0
        for events in per_sample.values():
            counts = collections.Counter(p for _, p in events if p != "<object>")
            worst = max(counts.values()) if counts else 0
            if worst > 1:
                with_repeat += 1
            for p, c in counts.items():
                if c > 1:
                    repeated[p] = max(repeated.get(p, 0), c)
        distinct = {p for _, _, p in self.events if p != "<object>"}
        return {
            "samples": n_rows,
            "reads": len(self.events),
            "reads_per_sample": len(self.events) / n_rows if n_rows else None,
            "distinct_files": len(distinct),
            "samples_with_repeated_reads": with_repeat,
            "max_reads_of_one_file_in_one_sample": max(repeated.values()) if repeated else (1 if self.events else 0),
            "repeated_examples": sorted(repeated.items(), key=lambda kv: -kv[1])[:5],
            "by_reader": dict(collections.Counter(label for _, label, _ in self.events)),
        }


def _is_user_frame(filename, root):
    if not filename or filename.startswith("<") or filename == "~":
        return False
    path = os.path.realpath(filename)
    return path.startswith(root + os.sep) and "site-packages" not in path \
        and os.sep + ".venv" + os.sep not in path


def _origins(stats, key, root, depth=0, seen=None):
    """First user-code callers on every call path into `key`; <tensorleap> when a path
    reaches the top without passing through user code (a platform-dispatched call)."""
    seen = seen if seen is not None else set()
    origins = set()
    for caller in stats.get(key, (0, 0, 0, 0, {}))[4]:
        if caller in seen:
            continue
        seen.add(caller)
        if _is_user_frame(caller[0], root):
            origins.add(caller[2])
        elif depth < 8 and stats.get(caller, (0, 0, 0, 0, {}))[4]:
            origins |= _origins(stats, caller, root, depth + 1, seen)
        else:
            origins.add("<tensorleap>")
    return origins or {"<tensorleap>"}


def profile_analysis(prof, root, n_rows, handler_names):
    stats = pstats.Stats(prof).stats
    root = os.path.realpath(root)
    per = float(n_rows or 1)
    handler_fns = set(handler_names.values())

    def label(key):
        f, line, name = key
        if f == "~":
            return name
        rel = os.path.relpath(os.path.realpath(f), root) if _is_user_frame(f, root) else os.path.basename(f)
        return "%s (%s:%d)" % (name, rel, line)

    user = [(k, v) for k, v in stats.items() if _is_user_frame(k[0], root)]
    builtin = [(k, v) for k, v in stats.items() if k[0] == "~" and "lsprof" not in k[2]]
    hot = [{"function": label(k), "calls_per_sample": v[1] / per,
            "cumulative_seconds_per_sample": v[3] / per, "own_seconds_per_sample": v[2] / per}
           for k, v in sorted(user, key=lambda kv: -kv[1][3])[:12]]
    hot_builtin = [{"function": label(k), "calls_per_sample": v[1] / per,
                    "own_seconds_per_sample": v[2] / per}
                   for k, v in sorted(builtin, key=lambda kv: -kv[1][2])[:8]]
    repeated = []
    # Ignore cheap helpers: a repeat matters only if it costs a noticeable slice of a sample.
    top_cost = max([v[3] / per for _, v in user] or [0.0])
    floor_cost = max(5e-5, 0.02 * top_cost)
    for k, v in user:
        calls = v[1] / per
        if calls <= 1.0 + 1e-9 or v[3] / per < floor_cost:
            continue
        origins = _origins(stats, k, root)
        is_component = k[2] in handler_fns
        if is_component or len(origins) > 1:
            repeated.append({"function": k[2], "where": label(k), "calls_per_sample": calls,
                             "cumulative_seconds_per_sample": v[3] / per,
                             "called_from": sorted(origins), "is_component": is_component})
    repeated.sort(key=lambda r: -r["cumulative_seconds_per_sample"])
    return {"samples": n_rows, "hot_functions": hot, "hot_builtins": hot_builtin,
            "repeated_calls": repeated[:10]}


# --------------------------------------------------------------------------- #
# Output snapshots (for equivalence checks)
# --------------------------------------------------------------------------- #

def flatten_output(value, prefix="value", depth=0):
    import numpy as np
    if isinstance(value, enum.Enum):
        yield prefix, str(value.value)
        return
    if depth > 6:
        yield prefix, repr(value)[:2000]
        return
    if hasattr(value, "numpy") and callable(value.numpy):
        try:
            value = value.numpy()
        except Exception:
            pass
    if isinstance(value, dict):
        for k, v in value.items():
            for item in flatten_output(v, "%s.%s" % (prefix, k), depth + 1):
                yield item
    elif isinstance(value, np.ndarray):
        yield prefix, value
    elif isinstance(value, np.generic):
        yield prefix, value.item()
    elif value is None or isinstance(value, (bool, int, float, str)):
        yield prefix, value
    elif isinstance(value, (list, tuple)):
        try:
            arr = np.asarray(value)
            if arr.dtype != object:
                yield prefix, arr
                return
        except Exception:
            pass
        yield prefix, repr(value)[:2000]
    elif hasattr(value, "__dict__") and not isinstance(value, type):   # LeapImage, ...
        for k, v in vars(value).items():
            for item in flatten_output(v, "%s.%s" % (prefix, k), depth + 1):
                yield item
    else:
        yield prefix, repr(value)[:2000]


def split_batch(value, j):
    import numpy as np
    if hasattr(value, "numpy") and callable(value.numpy):
        try:
            value = value.numpy()
        except Exception:
            pass
    if isinstance(value, dict):
        return {k: split_batch(v, j) for k, v in value.items()}
    if isinstance(value, np.ndarray) and value.ndim >= 1:
        return value[j]
    if isinstance(value, (list, tuple)) and len(value) > j:
        return value[j]
    return value


class Snapshot:
    def __init__(self):
        self.samples = []
        self.arrays = {}
        self.meta = {}
        self.reads = None

    def add_sample(self, key):
        self.samples.append(key)
        return len(self.samples) - 1

    def put(self, kind, name, i, value):
        import numpy as np
        for field, v in flatten_output(value):
            k = ("%s|%s|%s" % (kind, name, field)).replace("/", "_")
            if isinstance(v, np.ndarray):
                self.arrays["%s|%d" % (k, i)] = v
            else:
                self.meta.setdefault(k, {})[str(i)] = v

    def save(self, directory):
        import numpy as np
        os.makedirs(directory, exist_ok=True)
        np.savez_compressed(os.path.join(directory, "snapshot.npz"), **self.arrays)
        write_json(os.path.join(directory, "snapshot.json"),
                   {"samples": self.samples, "meta": self.meta, "reads": self.reads})


def snapshot_source(ntype, source):
    """The snapshot field prefix ('input|image', 'gt|mask', 'prediction|0') of a handler argument."""
    if ntype.startswith("Input"):
        return ("input|%s" % source).replace("/", "_")
    if ntype == "GroundTruth":
        return ("gt|%s" % source).replace("/", "_")
    suffix = ntype[len("Prediction"):] if ntype.startswith("Prediction") else ""
    return "prediction|%s" % suffix if suffix.isdigit() else None


def snapshot_reads(handlers, feed):
    """{"handlers": {"metric|name": [source prefixes]}, "model_feed": [input prefixes]}."""
    out = {}
    for kind, name, args in handlers:
        out[("%s|%s" % (kind, name)).replace("/", "_")] = sorted(
            {snapshot_source(t, src) for t, src in args.values()} - {None})
    return {"handlers": out, "model_feed": [("input|%s" % f).replace("/", "_") for f in feed or []]}


def load_snapshot_reads(directory):
    """What each handler of a snapshot reads (None for snapshots taken before it was recorded)."""
    return (_read_json(os.path.join(directory, "snapshot.json")) or {}).get("reads")


def load_snapshot(directory):
    """{(field, sample_key): value}"""
    import numpy as np
    meta = _read_json(os.path.join(directory, "snapshot.json"))
    if meta is None:
        return None
    samples = meta["samples"]
    values = {}
    with np.load(os.path.join(directory, "snapshot.npz"), allow_pickle=False) as z:
        for k in z.files:
            field, i = k.rsplit("|", 1)
            values[(field, samples[int(i)])] = z[k]
    for field, per_sample in meta["meta"].items():
        for i, v in per_sample.items():
            values[(field, samples[int(i)])] = v
    return values


def values_equal(a, b, rtol=0.0, atol=0.0):
    """(equal, detail). Bit-identical unless a tolerance is declared."""
    import numpy as np
    if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
        if not (isinstance(a, np.ndarray) and isinstance(b, np.ndarray)):
            return False, "type differs"
        if a.shape != b.shape:
            return False, "shape %s vs %s" % (a.shape, b.shape)
        if a.dtype != b.dtype:
            return False, "dtype %s vs %s" % (a.dtype, b.dtype)
        if a.dtype.kind in "fc":
            if rtol or atol:
                ok = bool(np.allclose(a, b, rtol=rtol, atol=atol, equal_nan=True))
            else:
                try:
                    ok = bool(np.array_equal(a, b, equal_nan=True))
                except TypeError:  # numpy < 1.19
                    ok = bool(np.array_equal(np.nan_to_num(a), np.nan_to_num(b)))
            if ok:
                return True, ""
            diff = np.abs(a.astype(np.float64) - b.astype(np.float64))
            return False, "max abs diff %.3g" % float(np.nanmax(diff)) if diff.size else "differs"
        return (True, "") if np.array_equal(a, b) else (False, "values differ")
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) and math.isnan(b):
            return True, ""
        if rtol or atol:
            return math.isclose(a, b, rel_tol=rtol, abs_tol=atol), "%r vs %r" % (a, b)
        return a == b, "%r vs %r" % (a, b)
    return a == b, "%r vs %r" % (a, b)


def field_stats(values, field, samples=None):
    """Mean/std over ALL elements of a field across samples. (Per-sample means are
    degenerate for normalized outputs: every softmax row averages 1/classes.)"""
    import numpy as np
    total = sq = 0.0
    n = 0
    for (f, s), v in values.items():
        if f != field or (samples is not None and s not in samples):
            continue
        if isinstance(v, np.ndarray) and v.dtype.kind in "biuf" and v.size:
            a = v.astype(np.float64).ravel()
            a = a[np.isfinite(a)]
            total += float(a.sum())
            sq += float(np.square(a).sum())
            n += a.size
        elif isinstance(v, (bool, int, float)) and math.isfinite(float(v)):
            total += float(v)
            sq += float(v) ** 2
            n += 1
    if not n:
        return None
    mean = total / n
    return {"n": n, "mean": mean, "std": math.sqrt(max(0.0, sq / n - mean ** 2))}


def determinism(run1, run2):
    """Pairs (field, sample) whose value differs between two runs of unchanged code, with
    per-field stats of both runs for the distribution-level check."""
    nondet = {}
    for key, v in run1.items():
        if key in run2 and not values_equal(v, run2[key])[0]:
            nondet.setdefault(key[0], []).append(key[1])
    fields = {}
    for field, samples in nondet.items():
        fields[field] = {"samples": samples,
                         "run1": field_stats(run1, field, set(samples)),
                         "run2": field_stats(run2, field, set(samples)),
                         "diffs": _abs_diffs(run1, run2, field, samples)}
        diffs = fields[field]["diffs"]
        fields[field]["max_abs_diff"] = None if diffs is None else max(diffs + [0.0])
    return fields


def _abs_diffs(run1, run2, field, samples):
    """Each sample's largest element-wise difference between two runs (None if not numeric)."""
    import numpy as np
    out = []
    for s in samples:
        a, b = run1.get((field, s)), run2.get((field, s))
        try:
            a = np.asarray(a, dtype=np.float64)
            b = np.asarray(b, dtype=np.float64)
        except (TypeError, ValueError):
            return None
        if a.shape != b.shape or not a.size:
            return None
        d = np.abs(a - b)
        d = d[np.isfinite(d)]
        out.append(float(d.max()) if d.size else 0.0)
    return out


def recentred(nondet, snap):
    """The baseline's run-to-run spread, centred on another snapshot (the run an output-changing
    correctness fix was accepted on): its outputs are the new reference, its noise is the same."""
    out = {}
    for field, info in nondet.items():
        r1 = field_stats(snap, field, set(info["samples"]))
        o1, o2 = info.get("run1"), info.get("run2")
        r2 = None if r1 is None or o1 is None or o2 is None else \
            dict(r1, mean=r1["mean"] + o2["mean"] - o1["mean"], std=max(0.0, r1["std"] + o2["std"] - o1["std"]))
        out[field] = dict(info, run1=r1, run2=r2)
    return out


def _within_tolerance(a, b, tol):
    """(ok, detail): numeric values may differ element-wise by `tol` (plus one float16 step when
    `tol` > 0); anything else must be equal."""
    import numpy as np
    try:
        x = np.asarray(a)
        y = np.asarray(b)
    except Exception:
        return values_equal(a, b)
    if x.dtype.kind not in "biuf" or y.dtype.kind not in "biuf":
        return values_equal(a, b)
    if x.shape != y.shape:
        return False, "shape %s vs %s" % (x.shape, y.shape)
    x, y = x.astype(np.float64), y.astype(np.float64)
    d = np.abs(x - y)
    # + one float16 step where the value is noisy at all: computed from float16-stored noisy
    # inputs, it can land one step further than the two baseline runs did
    allowed = tol + (2.0 ** -10 * np.abs(x) + 1e-6 if tol > 0 else 0.0)
    bad = ~((d <= allowed) | (np.isnan(x) & np.isnan(y)))
    if not bad.any():
        return True, ""
    return False, "max abs diff %.3g, beyond the baseline's run-to-run difference %.3g" % (
        float(np.nanmax(d)), tol)


def _within_band(cur, r1, r2, stat, rel):
    if cur is None or r1 is None or r2 is None:
        return True
    # 3x the baseline's own run-to-run spread, a relative allowance, and a float32-precision
    # floor (values that differ only by rounding must not count as a shift).
    band = max(3.0 * abs(r1[stat] - r2[stat]), rel * abs(r1[stat]),
               1e-6 * max(1.0, abs(r1["mean"])))
    return abs(cur[stat] - r1[stat]) <= band


def compare_snapshots(base, cur, nondet, rtol, atol, reads=None):
    """Every value of `cur` against `base`, bit for bit, except:
    - a nondeterministic field (it differs between two runs of unchanged code): its mean and
      std must stay within the baseline's band (the distribution check);
    - a metric, loss or visualizer that reads a nondeterministic input, ground truth or
      prediction (a prediction counts when a nondeterministic input feeds the model): also
      compared sample by sample. Each sample may differ by 3x the larger of its own
      difference between the two baseline runs and the field's typical difference (the 90th
      percentile over its samples), plus one float16 step when that is not 0. Beyond that,
      2x the number of baseline outliers (samples above the typical difference) + 3 samples
      may still differ, each within 3x the field's largest baseline difference (where the
      baseline runs agreed everywhere: by at most one float16 step). Non-numeric: exact.
    `reads` (from the snapshot) says which handler reads what; without it every metric, loss
    and visualizer counts as reading every noisy field. A determinism record from an older
    tl_perf (no per-sample differences) keeps the distribution check alone for its fields."""
    import numpy as np
    mismatched, distribution, missing, checked = {}, {}, [], 0
    noisy = {}          # source prefix -> samples where it differed between the baseline runs
    for f, info in nondet.items():
        if f.split("|")[0] in ("input", "gt", "prediction"):
            noisy.setdefault("|".join(f.split("|")[:2]), set()).update(info["samples"])
    feed_noise = set()
    for src in (reads or {}).get("model_feed") or []:
        feed_noise |= noisy.get(src, set())
    all_noise = set().union(*noisy.values()) if noisy else set()

    def handler_samples(prefix):
        """Samples on which a metric/loss/visualizer reads a noisy value."""
        srcs = ((reads or {}).get("handlers") or {}).get(prefix)
        if srcs is None:
            return all_noise
        out = set()
        for src in srcs:
            out |= noisy.get(src, set())
            if src.startswith("prediction|"):
                out |= feed_noise
        return out

    downstream = {}     # handler prefix -> samples compared with a per-sample tolerance
    for field in {f for (f, _s) in base}:
        if field.split("|")[0] in ("metric", "loss", "visualizer"):
            prefix = "|".join(field.split("|")[:2])
            if prefix not in downstream:
                downstream[prefix] = handler_samples(prefix)
    def recorded(info):          # older records have no per-sample differences
        return info.get("diffs") is not None and info.get("max_abs_diff") is not None
    own = {}            # field -> {sample: its difference between the baseline runs}
    for f, info in nondet.items():
        if recorded(info):
            own[f] = dict(zip(info["samples"], info["diffs"]))
    fed_noise = {}      # field -> {"samples", "beyond_own", "allowed_beyond", "field_max"}
    for key, bv in base.items():
        field, sample = key
        if key not in cur:
            missing.append("%s @ %s" % key)
            continue
        prefix = "|".join(field.split("|")[:2])
        legacy = field in nondet and not recorded(nondet[field])
        if sample in downstream.get(prefix, ()) and not legacy:
            if field not in fed_noise:
                # the field's typical noise: the 90th percentile of its per-sample baseline
                # differences, robust to a few large flips (a match that flipped, a box that
                # crossed the threshold); those few are the allowance beyond it
                d = sorted(own.get(field, {}).get(x, 0.0) for x in downstream[prefix])
                typical = float(np.quantile(d, 0.9)) if d else 0.0
                outliers = sum(1 for v in d if v > typical)
                fed_noise[field] = {"samples": 0, "beyond_own": 0, "typical": typical,
                                    "allowed_beyond": 2 * outliers + 3,
                                    "field_max": (nondet.get(field) or {}).get("max_abs_diff") or 0.0}
            info = fed_noise[field]
            info["samples"] += 1
            sample_tol = 3.0 * max(own.get(field, {}).get(sample, 0.0), info["typical"])
            ok, detail = _within_tolerance(bv, cur[key], max(sample_tol, atol))
            if not ok:
                wide, _ = _within_tolerance(bv, cur[key], max(3.0 * info["field_max"], 1e-30))
                if wide:
                    info["beyond_own"] += 1
                    ok = info["beyond_own"] <= info["allowed_beyond"]
                    detail = "%d samples beyond their own baseline difference (the baseline had %d)" % (
                        info["beyond_own"], info["allowed_beyond"]) if not ok else ""
        elif field in nondet and sample in set(nondet[field]["samples"]):
            continue
        else:
            ok, detail = values_equal(bv, cur[key], rtol, atol)
        checked += 1
        if not ok:
            mismatched.setdefault(field, []).append({"sample": sample, "detail": detail})
    for field, info in nondet.items():
        stats = field_stats(cur, field, set(info["samples"]))
        ok = _within_band(stats, info["run1"], info["run2"], "mean", 0.02) and \
            _within_band(stats, info["run1"], info["run2"], "std", 0.05)
        distribution[field] = {"ok": ok, "baseline": info["run1"], "current": stats}
    extra = sorted({f for (f, _s) in cur} - {f for (f, _s) in base})
    equivalent = not mismatched and not missing and all(d["ok"] for d in distribution.values())
    return {"equivalent": equivalent, "checked_values": checked,
            "mismatched_fields": {f: {"samples": len(v), "examples": v[:3]} for f, v in mismatched.items()},
            "nondeterministic_fields": distribution, "fed_a_noisy_input": fed_noise,
            "missing": missing[:20], "new_fields": extra[:20]}


# --------------------------------------------------------------------------- #
# Workers (each runs in a fresh process: no cache survives between them)
# --------------------------------------------------------------------------- #

def _load_worker(plan, result):
    integ = Integration(plan["root"], plan["entry"]).load_light()
    result["pid"] = os.getpid()
    result["startup_seconds"] = integ.startup_seconds
    result["state_lengths"] = {k: len(v) for k, v in integ.sample_ids.items()}
    result["grouped"] = integ.grouped
    return integ



def _metric_caller(loader, kind, name):
    """The loader call for a metric/loss. An element-instance metric (tensorleap_custom_instances_metric) is
    registered apart from the sample metrics and runs through run_instance_metric, as the engine runs it."""
    if kind != "metric":
        return loader.run_custom_loss
    try:
        if name in loader._instance_metric_handler_by_name():
            return loader.run_instance_metric
    except Exception:
        pass
    return loader.run_metric


def engine_downcast():
    """code-loader's simulation of the platform's float16 storage, or None when the installed
    code-loader has none (it arrived in 1.0.202). On the platform the engine stores every float
    tensor that fits float16 as float16 before the metrics and losses read it back, so they run
    on float16 there; the simulation hands them the same dtype locally.
    TL_DISABLE_ENGINE_FLOAT16_SIMULATION=1 turns it off (code-loader honors it)."""
    try:
        from code_loader.utils import simulate_engine_float16_downcast
    except ImportError:
        return None
    return simulate_engine_float16_downcast


def float16_simulation_info():
    """{"active": bool, "reason": str}: whether metrics and losses ran on the platform's float16."""
    if engine_downcast() is None:
        return {"active": False, "reason": "the installed code-loader has no float16 simulation "
                                           "(code-loader 1.0.202 or later has it): metrics and losses "
                                           "ran on float32, but the platform runs them on float16"}
    if os.environ.get("TL_DISABLE_ENGINE_FLOAT16_SIMULATION", "").lower() in ("1", "true", "yes"):
        return {"active": False, "reason": "TL_DISABLE_ENGINE_FLOAT16_SIMULATION is set: metrics and "
                                           "losses ran on float32, but the platform runs them on float16"}
    return {"active": True, "reason": "metrics and losses ran on float16 inputs, as on the platform"}


def _row_slice(value, j):
    """Row j of a batched argument, keeping the batch axis (a batch of 1)."""
    if isinstance(value, (list, tuple)):
        return type(value)(_row_slice(v, j) for v in value)
    return value[j:j + 1]


def _run_scored_handlers(integ, handlers, state, rows, inputs, gts, preds, recorder, unsupported,
                         on_output=None):
    """Metrics and losses on one batch, the way the platform's evaluation calls them: their
    float tensors downcast to float16 per batch (when code-loader can simulate it), each metric on the
    whole batch, each loss one sample at a time (the engine's CustomLoss.call_by_sample).
    on_output(kind, name, out, row): row is None for a batch output, else the row of a
    one-sample call."""
    import numpy as np
    row_ids = np.array([r[0] for r in rows])
    downcast = engine_downcast() or (lambda v: v)
    for kind, name, args in handlers:
        if kind not in ("metric", "loss"):
            continue
        try:
            tensors = {arg: resolve_arg(t, s, inputs, gts, preds) for arg, (t, s) in args.items()}
        except Unsupported as exc:
            if not exc.gt_missing:
                unsupported["%s:%s" % (kind, name)] = str(exc)
            continue
        call = _metric_caller(integ.loader, kind, name)
        if recorder is not None:
            recorder.set(kind, row_key(state, rows[0][0]), rows=len(rows))
        # the engine stores the batch's tensors (cast as a whole), then hands each loss one row
        tensors = {a: downcast(v) for a, v in tensors.items()}
        if kind == "loss":
            calls = [(j, row_ids[j:j + 1], {a: _row_slice(v, j) for a, v in tensors.items()})
                     for j in range(len(rows))]
        else:
            calls = [(None, row_ids, tensors)]
        for row, ids, call_args in calls:
            with working_dir(integ.root), captured_stdout():
                out = call(name, ids, integ.states[state], call_args)
            if on_output is not None:
                on_output(kind, name, out, row)


def _metrics_child_main(conn, plan):
    """Metrics and loss in their own long-lived process, fed each batch's tensors — the way
    the platform computes them: a batch's metrics need not run in the process that
    generated its samples, so caches filled during generation are not warm here."""
    result = {}
    try:
        integ = _load_worker(plan, result)
        recorder = Recorder()
        instrument_registry(recorder)
        _model_inputs, handlers = mapping_info()
        unsupported = {}
        conn.send({"ready": True})
        while True:
            msg = conn.recv()
            if msg[0] == "batch":
                _, state, row_ids, inputs, gts, preds = msg
                _run_scored_handlers(integ, handlers, state, [(r,) for r in row_ids],
                                     inputs, gts, preds, recorder, unsupported)
                conn.send({"ok": True})
            else:
                _, n_rows, exclude = msg
                conn.send({"handlers": handler_stats(recorder, ("metric", "loss"), n_rows, set(exclude)),
                           "unsupported": unsupported, "pid": result["pid"],
                           "startup_seconds": result["startup_seconds"],
                           "peak_rss_gb": peak_rss_gb()})
                return
    except Exception:
        conn.send({"error": traceback.format_exc()[-6000:]})


class MetricsProcess:
    """Parent side of _metrics_child_main: one fresh process per generation worker. Each
    batch is sent and awaited before generation continues, so timings never overlap."""

    def __init__(self, plan):
        import multiprocessing
        ctx = multiprocessing.get_context("spawn")
        self._conn, child = ctx.Pipe()
        self._proc = ctx.Process(target=_metrics_child_main, args=(child, plan), daemon=True)
        self._proc.start()
        self._reply()

    def _reply(self):
        try:
            msg = self._conn.recv()
        except EOFError:
            raise RuntimeError("the metrics process exited unexpectedly")
        if "error" in msg:
            raise RuntimeError("metrics process failed:\n" + msg["error"])
        return msg

    def run(self, state, row_ids, inputs, gts, preds):
        self._conn.send(("batch", state, list(row_ids), inputs, gts, preds))
        self._reply()

    def finish(self, n_rows, exclude):
        self._conn.send(("finish", n_rows, sorted(exclude)))
        return self._reply()

    def close(self):
        if self._proc.is_alive():
            self._proc.terminate()
        self._proc.join(timeout=10)


def worker_generate(plan, result):
    """Generation (+ inference) in one worker process, caches warm across samples — the way
    one Tensorleap worker processes its share of the dataset. Metrics and loss run in a
    separate process fed each batch's tensors (see _metrics_child_main)."""
    metrics = MetricsProcess(plan) if plan.get("metrics", True) else None
    try:
        _generate(plan, result, metrics)
    finally:
        if metrics is not None:
            metrics.close()


def _generate(plan, result, metrics):
    import numpy as np
    integ = _load_worker(plan, result)
    result["handler_functions"] = handler_function_names(integ.root)
    recorder = Recorder()
    instrument_registry(recorder)
    selection = select_samples(integ, plan["samples_per_state"], plan["seed"], plan["mode"])
    result["selection_mode"] = plan["mode"]
    model_inputs, handlers = mapping_info()
    result["mapping"] = {"model_inputs": model_inputs,
                         "handlers": [[k, n, a] for k, n, a in handlers]}
    do_metrics = plan.get("metrics", True)
    lm = specs = feed = None
    if do_metrics:
        lm = load_model(integ)
        specs = model_input_specs(lm)
    all_rows = [row_key(st, rid) for st, sid in selection
                for rid in (sid if isinstance(sid, list) else [sid])]
    step = max(1, len(all_rows) // max(1, plan.get("vis_samples", 0) or 1))
    vis_keys = set(all_rows[::step][:plan.get("vis_samples", 0)]) if do_metrics else set()
    payload, payload_rows, unsupported = {}, [], {}
    has_masks, has_fp = instance_encoders()
    inst_out = InstanceOutputs()
    gen_times, inference = [], []   # (seconds, rows, warm-up?)
    warm_key = None
    rss_start = current_rss_gb()
    t_start = time.perf_counter()
    for state, chunk in chunks(selection, plan["batch_size"]):
        rows = []
        for sid in chunk:
            n = entry_rows(sid)
            key = row_key(state, sid[0] if isinstance(sid, list) else sid)
            # The first unit pays process warm-up (lazy imports, first-call init): it is
            # reported apart, and its chunk's metric calls too, so means reflect steady state.
            warm = warm_key is None and len(selection) > 1
            if warm:
                warm_key = key
            recorder.set("generation", key, rows=n)
            t0 = time.perf_counter()
            sample = fetch(integ, state, sid)
            gen_times.append(((time.perf_counter() - t0), n, warm))
            rows.extend(sample_rows(sample, sid))
            if has_masks:
                recorder.set("instances", key, rows=n)
                for one in (sid if isinstance(sid, list) else [sid]):
                    inst_out.add("instance_masks", run_instance_masks(integ, state, one))
        warm_chunk = row_key(state, rows[0][0]) == warm_key
        if plan.get("max_seconds") and time.perf_counter() - t_start > plan["max_seconds"]:
            result["truncated"] = True
            break
        if not do_metrics:
            continue
        inputs, gts = _stack(rows, 1), _stack(rows, 2)
        if feed is None:
            feed = model_feed_names(specs, model_inputs, rows[0][1])
            result["model_feed"] = feed
        recorder.set("inference", row_key(state, rows[0][0]), rows=len(rows))
        t0 = time.perf_counter()
        preds = run_model(lm, specs, [inputs[name] for name in feed])
        inference.append((time.perf_counter() - t0, len(rows), warm_chunk))
        if has_fp:
            recorder.set("instances", row_key(state, rows[0][0]) if not warm_chunk else warm_key,
                         rows=len(rows))
            for found in run_false_positives(integ, state, [r[0] for r in rows], preds):
                inst_out.add("false_positive", found)
        metrics.run(state, [r[0] for r in rows], inputs, gts, preds)
        for j, r in enumerate(rows):
            if row_key(state, r[0]) not in vis_keys:
                continue
            idx = len(payload_rows)
            payload_rows.append([state, r[0]])
            for name, arr in r[1].items():
                payload["input|%s|%d" % (name, idx)] = arr
            for name, arr in (r[2] or {}).items():
                payload["gt|%s|%d" % (name, idx)] = arr
            for k, p in enumerate(preds):
                payload["pred|%d|%d" % (k, idx)] = p[j]
    exclude = {warm_key} if warm_key else set()
    steady = [(t, n) for t, n, w in gen_times if not w]
    n_rows = sum(n for _, n in steady)
    result["generation"] = {
        "samples": n_rows,
        "warmup_first_sample_seconds": next((t for t, _, w in gen_times if w), None),
        "per_sample_seconds": percentiles([t / n for t, n in steady]),
        "handlers": handler_stats(recorder, ("generation",), n_rows, exclude),
    }
    if has_masks or has_fp:
        # Profiled only when registered. The masks run per instance during generation; the
        # false-positive encoder per sample after inference (it needs the predictions).
        result["instances"] = {"samples": n_rows,
                               "handlers": handler_stats(recorder, ("instances",), n_rows, exclude),
                               "outputs": inst_out.summary(sum(n for _, n, _ in gen_times))}
    if do_metrics:
        steady_inf = [(t, n) for t, n, w in inference if not w] or [(t, n) for t, n, _ in inference]
        m_rows = sum(n for _, n in steady_inf)
        result["inference"] = {
            "batch_size": plan["batch_size"],
            "per_batch_seconds": percentiles([t for t, _ in steady_inf]),
            "per_sample_mean_seconds": sum(t for t, _ in steady_inf) / m_rows if m_rows else None,
        }
        metric_exclude = exclude if len(inference) > 1 else set()
        m = metrics.finish(m_rows, metric_exclude)
        unsupported.update(m["unsupported"])
        result["metrics"] = {"samples": m_rows, "handlers": m["handlers"],
                             "process": {"pid": m["pid"], "startup_seconds": m["startup_seconds"],
                                         "peak_rss_gb": m["peak_rss_gb"]}}
        if payload_rows and plan.get("payload_path"):
            np.savez(plan["payload_path"], **payload)
        result["vis_samples"] = payload_rows
    result["unsupported"] = unsupported
    result["memory"] = {"rss_start_gb": rss_start, "rss_end_gb": current_rss_gb(),
                        "peak_rss_gb": peak_rss_gb()}


def _payload_by_index(path):
    import numpy as np
    by_idx = {}
    with np.load(path, allow_pickle=False) as z:
        for k in z.files:
            kind, name, idx = k.split("|")
            by_idx.setdefault(int(idx), {"input": {}, "gt": {}, "pred": {}})[kind][name] = z[k]
    return by_idx


def worker_visualize(plan, result):
    """Visualizers in a fresh process, fed the sample's tensors the way the platform's
    visualization payload does — no encoder, metadata or metric has run here."""
    import numpy as np
    integ = _load_worker(plan, result)
    recorder = Recorder()
    instrument_registry(recorder)
    _, handlers = mapping_info()
    visualizers = [(n, a) for k, n, a in handlers if k == "visualizer"]
    by_idx = _payload_by_index(plan["payload_path"])
    totals, unsupported = [], {}
    rss_start = current_rss_gb()
    for idx, (state, rid) in enumerate(plan["vis_samples"]):
        p = by_idx.get(idx, {"input": {}, "gt": {}, "pred": {}})
        preds = [p["pred"][str(k)] for k in range(len(p["pred"]))]
        total = 0.0
        for name, args in visualizers:
            try:
                tensors = {arg: np.expand_dims(resolve_arg(t, s, p["input"], p["gt"] or None, preds), 0)
                           for arg, (t, s) in args.items()}
            except Unsupported as exc:
                if not exc.gt_missing:
                    unsupported["visualizer:%s" % name] = str(exc)
                continue
            recorder.set("visualizer", row_key(state, rid))
            t0 = time.perf_counter()
            with working_dir(integ.root), captured_stdout():
                integ.loader.run_visualizer(name, np.array([rid]), integ.states[state], tensors)
            total += time.perf_counter() - t0
        totals.append(total)
    # The first sample pays process warm-up; the others have different data, so their
    # caches are still cold, as on the platform.
    exclude = set()
    if len(totals) > 1:
        state, rid = plan["vis_samples"][0]
        exclude = {row_key(state, rid)}
    steady = totals[1:] if exclude else totals
    n = len(steady)
    result["visualizers"] = {"samples": n,
                             "warmup_first_sample_seconds": totals[0] if exclude else None,
                             "per_sample_seconds": percentiles(steady),
                             "handlers": handler_stats(recorder, ("visualizer",), n, exclude)}
    result["unsupported"] = unsupported
    result["memory"] = {"rss_start_gb": rss_start, "rss_end_gb": current_rss_gb(),
                        "peak_rss_gb": peak_rss_gb()}


def worker_diagnose(plan, result):
    """File reads per sample + repeated component calls (cProfile) — a separate process,
    so the profiler never distorts the timing workers."""
    integ = _load_worker(plan, result)
    names = handler_function_names(integ.root)
    selection = select_samples(integ, plan["samples"], plan["seed"], plan["mode"],
                               first_state_only=True)
    tracker = ReadTracker()
    tracker.install()
    prof = cProfile.Profile()
    n_rows = 0
    try:
        for state, sid in selection:
            tracker.sample = row_key(state, sid[0] if isinstance(sid, list) else sid)
            prof.enable()
            try:
                fetch(integ, state, sid)
            finally:
                prof.disable()
                tracker.sample = None
            n_rows += entry_rows(sid)
    finally:
        tracker.uninstall()
    result["mode"] = plan["mode"]
    result["reads"] = tracker.summary(n_rows)
    result["calls"] = profile_analysis(prof, integ.root, n_rows, names)


def worker_snapshot(plan, result):
    """Every handler's output for a fixed, sorted set of samples (equivalence baseline)."""
    import numpy as np
    integ = _load_worker(plan, result)
    model_inputs, handlers = mapping_info()
    lm = load_model(integ)
    specs = model_input_specs(lm)
    feed = None
    snap = Snapshot()
    unsupported = {}
    has_masks, has_fp = instance_encoders()
    selection = snapshot_selection(integ, plan["samples_per_state"])
    for state, chunk in chunks(selection, plan["batch_size"]):
        rows = []
        for sid in chunk:
            rows.extend(sample_rows(fetch(integ, state, sid), sid))
        idx = [snap.add_sample(row_key(state, r[0])) for r in rows]
        for i, r in zip(idx, rows):
            for name, arr in r[1].items():
                snap.put("input", name, i, arr)
            for name, arr in (r[2] or {}).items():
                snap.put("gt", name, i, arr)
            for name, value in r[3].items():
                snap.put("metadata", name, i, value)
            if has_masks:
                for k, inst in enumerate(run_instance_masks(integ, state, r[0])):
                    snap.put("instance_mask", str(k), i, instance_record(inst))
        inputs, gts = _stack(rows, 1), _stack(rows, 2)
        if feed is None:
            feed = model_feed_names(specs, model_inputs, rows[0][1])
        preds = run_model(lm, specs, [inputs[name] for name in feed])
        for k, p in enumerate(preds):
            for j, i in enumerate(idx):
                snap.put("prediction", str(k), i, p[j])
        if has_fp:
            for i, found in zip(idx, run_false_positives(integ, state, [r[0] for r in rows], preds)):
                snap.put("false_positive", "count", i, None if found is None else len(found))
                for k, inst in enumerate(found or []):
                    snap.put("false_positive", str(k), i, instance_record(inst))

        def keep(kind, name, out, row=None, idx=idx):
            if row is not None:                  # a loss, called on one sample
                snap.put(kind, name, idx[row], split_batch(out, 0))
                return
            for j, i in enumerate(idx):
                snap.put(kind, name, i, split_batch(out, j))

        _run_scored_handlers(integ, handlers, state, rows, inputs, gts, preds, None, unsupported, keep)
        for kind, name, args in handlers:
            if kind != "visualizer":
                continue
            for j, (i, r) in enumerate(zip(idx, rows)):
                try:
                    tensors = {arg: np.expand_dims(resolve_arg(t, s, r[1], r[2], [p[j] for p in preds]), 0)
                               for arg, (t, s) in args.items()}
                except Unsupported:
                    continue
                with working_dir(integ.root), captured_stdout():
                    out = integ.loader.run_visualizer(name, np.array([r[0]]), integ.states[state], tensors)
                snap.put("visualizer", name, i, out)
    snap.reads = snapshot_reads(handlers, feed)
    snap.save(plan["snapshot_dir"])
    result["samples"] = len(snap.samples)
    result["unsupported"] = unsupported


# --------------------------------------------------------------------------- #
# User-code memory: what one worker process of the integration holds
# --------------------------------------------------------------------------- #

MEM_LARGE_BYTES = 8 * 2 ** 20        # objects at least this big are listed individually
MEM_SAMPLE_ITEMS = 2000              # containers larger than this are sampled, then scaled


class MemRecorder:
    """Per-call tracemalloc peaks (Python + numpy allocations) of instrumented handlers.
    Only the outermost handler call is measured; nested calls belong to it. Inactive (a
    plain pass-through) while tracemalloc is not tracing."""

    def __init__(self):
        import tracemalloc
        self._tm = tracemalloc
        self.calls = []          # (phase, kind, name, peak_bytes | None, retained_bytes)
        self.phase = None
        self._depth = 0
        self._has_reset = hasattr(tracemalloc, "reset_peak")   # Python >= 3.9

    def wrap(self, kind, name, fn):
        rec = self

        @functools.wraps(fn)
        def measured(*args, **kwargs):
            if rec._depth or not rec._tm.is_tracing():
                rec._depth += 1
                try:
                    return fn(*args, **kwargs)
                finally:
                    rec._depth -= 1
            before = rec._tm.get_traced_memory()[0]
            if rec._has_reset:
                rec._tm.reset_peak()
            rec._depth += 1
            try:
                return fn(*args, **kwargs)
            finally:
                rec._depth -= 1
                current, peak = rec._tm.get_traced_memory()
                rec.calls.append((rec.phase, kind, name,
                                  max(0, peak - before) if rec._has_reset else None, current - before))

        try:
            measured.__signature__ = inspect.signature(fn, follow_wrapped=False)
        except (TypeError, ValueError):
            pass
        return measured

    def stats(self):
        out = {}
        for phase, kind, name, peak, retained in self.calls:
            e = out.setdefault("%s:%s" % (kind, name), {"phase": phase, "peaks": [], "retained": []})
            if peak is not None:
                e["peaks"].append(peak / 2 ** 20)
            e["retained"].append(retained / 2 ** 20)
        for e in out.values():
            peaks, retained = e.pop("peaks"), e.pop("retained")
            e["calls"] = len(retained)
            e["transient_peak_mb"] = percentiles(peaks) if peaks else None
            e["retained_mb_median"] = sorted(retained)[len(retained) // 2] if retained else None
        return out


class LazyPayload:
    """The generation worker's saved tensors, loaded one row at a time (so the memory pass
    itself holds nothing between rows)."""

    def __init__(self, path):
        import numpy as np
        self._z = np.load(path, allow_pickle=False)
        self._keys = {}
        for k in self._z.files:
            kind, name, idx = k.split("|")
            self._keys.setdefault(int(idx), []).append((kind, name, k))

    def row(self, idx):
        out = {"input": {}, "gt": {}, "pred": {}}
        for kind, name, k in self._keys.get(idx, []):
            out[kind][name] = self._z[k]
        return out

    def close(self):
        self._z.close()


def user_modules(root):
    """The integration's own modules (under root, outside virtual envs / site-packages)."""
    root = os.path.realpath(root)
    out = []
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f and _is_user_frame(f, root):
            out.append((name, mod))
    return out


def user_namespaces(root):
    """(name, globals dict) of the integration's own code: its modules in sys.modules, plus
    the namespaces of its handler functions — code-loader runs the entry file without
    registering it as a module, so its globals are only reachable through its functions."""
    root = os.path.realpath(root)
    spaces, seen = [], set()
    for name, mod in user_modules(root):
        d = vars(mod)
        if id(d) not in seen:
            seen.add(id(d))
            spaces.append((name, d))
    fns = []
    try:
        from code_loader.inner_leap_binder import global_leap_binder
        fns.append(getattr(global_leap_binder, "integration_test_func", None))
    except ImportError:
        pass
    for handler, _kind, _name in iter_registry():
        fns.append(getattr(handler, "function", None))
    for fn in fns:
        user = _user_function(fn, root) if fn is not None else None
        g = getattr(user, "__globals__", None)
        if isinstance(g, dict) and id(g) not in seen:
            seen.add(id(g))
            f = g.get("__file__") or ""
            name = g.get("__name__") or "?"
            if (name in ("__main__", "?") or os.sep in name) and (f or os.sep in name):
                name = os.path.splitext(os.path.basename(f or name))[0]
            spaces.append((name, g))
    return spaces


def _is_container(v):
    return isinstance(v, (list, tuple, set, frozenset, dict, collections.deque))


def _container_lengths(root):
    """len() of every global container in the integration's modules — cheap, allocation-free,
    taken before and after the samples to spot growth (leaks / unbounded caches)."""
    out = {}
    for mname, space in user_namespaces(root):
        for k, v in list(space.items()):
            if _is_container(v) and not k.startswith("__"):
                out["%s.%s" % (mname, k)] = len(v)
    return out


def _cached_methods(space):
    """(attribute path, cache wrapper) of the lru_cache-decorated methods of the classes a
    namespace defines: their cache sits in the class, which the namespace walk does not enter."""
    out = []
    for k, cls in list(space.items()):
        if isinstance(cls, type) and cls.__module__ == space.get("__name__"):
            for a, v in list(vars(cls).items()):
                if callable(getattr(v, "cache_info", None)) and callable(getattr(v, "cache_clear", None)):
                    out.append(("%s.%s" % (k, a), v))
    return out


def _lru_caches(root):
    out = {}
    for mname, space in user_namespaces(root):
        for k, v in list(space.items()) + _cached_methods(space):
            info = getattr(v, "cache_info", None)
            fn = getattr(v, "__wrapped__", None)
            code = getattr(fn, "__code__", None)
            if callable(info) and code is not None and _is_user_frame(code.co_filename, os.path.realpath(root)):
                ci = info()
                out["%s.%s" % (mname, k)] = {"maxsize": ci.maxsize, "currsize": ci.currsize,
                                              "hits": ci.hits, "misses": ci.misses}
    return out


def _object_counts():
    """Live model/session objects by type name (a user-loaded second model, or one created
    per call, shows here). The main model is never loaded in the memory pass."""
    import gc
    gc.collect()       # objects only waiting for the cycle collector are not held
    names = {"InferenceSession": 0, "Functional": 0, "Sequential": 0, "Model": 0, "Figure": 0}
    for o in gc.get_objects():
        t = type(o)
        n = t.__name__
        if n in names and t.__module__.split(".")[0] in ("onnxruntime", "keras", "tensorflow", "tf_keras",
                                                          "matplotlib"):
            names[n] += 1
    return {k: v for k, v in names.items() if v}


class Census:
    """Deep sizes of what the integration holds, with findings: large objects, wide dtypes
    whose narrower form is exact, views keeping big arrays alive, duplicate arrays, string
    and object-heavy containers. Sizes of very large containers are estimated from a sample."""

    def __init__(self):
        self.seen = set()
        self.large = []
        self.findings = []
        self._fingerprints = {}

    def add_finding(self, cls, path, nbytes, detail, exact=None):
        self.findings.append({"class": cls, "path": path, "bytes": int(nbytes), "detail": detail,
                              "lossless_hint": exact})

    def size(self, obj, path, depth=0):
        import types
        oid = id(obj)
        if oid in self.seen or depth > 8:
            return 0
        self.seen.add(oid)
        if callable(getattr(obj, "cache_info", None)) and callable(getattr(obj, "cache_clear", None)):
            return self._lru_cache(obj, path, depth)
        if isinstance(obj, (types.ModuleType, types.FunctionType, types.BuiltinFunctionType,
                            types.MethodType, type)):
            return 0
        np = sys.modules.get("numpy")
        if np is not None and isinstance(obj, np.ndarray):
            return self._ndarray(obj, path, np)
        pd = sys.modules.get("pandas")
        if pd is not None and isinstance(obj, (pd.DataFrame, pd.Series)):
            return self._pandas(obj, path, pd)
        if isinstance(obj, (str, bytes, bytearray)):
            return sys.getsizeof(obj)
        if isinstance(obj, dict):
            return self._container(obj, path, depth, pairs=True)
        if _is_container(obj):
            return self._container(obj, path, depth)
        n = sys.getsizeof(obj)
        d = getattr(obj, "__dict__", None)
        if isinstance(d, dict):
            n += self.size(d, path, depth + 1)
        return n

    def _lru_cache(self, fn, path, depth):
        """What a functools.lru_cache holds: its keys and results are reachable only through the
        garbage collector's view of the wrapper (it lists them as referents)."""
        import gc
        import types
        n = sys.getsizeof(fn)
        own = getattr(fn, "__dict__", None)
        for ref in gc.get_referents(fn):
            # skip the wrapper's own attributes; walk the cache (a dict when unbounded)
            if ref is own or isinstance(ref, (type, types.FunctionType)):
                continue
            n += self.size(ref, "%s<lru_cache>" % path, depth + 1)
        return n

    def _ndarray(self, a, path, np):
        root = a
        while isinstance(getattr(root, "base", None), np.ndarray):
            root = root.base
        file_backed = isinstance(root, np.memmap) or (root.base is not None and not isinstance(root.base, np.ndarray))
        if root is not a:
            if id(root) in self.seen:
                return 0
            self.seen.add(id(root))
            n = 0 if file_backed else root.nbytes
            if n >= MEM_LARGE_BYTES and root.nbytes >= 4 * max(a.nbytes, 1):
                self.add_finding("M9", path, n, "a %s view (%.1f MB) keeps a %.1f MB array alive"
                                 % (a.shape, a.nbytes / 2 ** 20, root.nbytes / 2 ** 20), exact=True)
            return n
        n = 0 if file_backed else a.nbytes
        if n >= MEM_LARGE_BYTES:
            self.large.append({"path": path, "type": "ndarray", "bytes": n, "dtype": str(a.dtype),
                               "shape": list(a.shape)})
            self._dtype_hint(a, path, n, np)
            self._fingerprint(a, path, n)
        return n

    def _dtype_hint(self, a, path, n, np):
        if a.size == 0:
            return
        flat = a.reshape(-1)
        step = max(1, flat.size // 1000000)
        s = flat[::step]
        if a.dtype == np.float64:
            exact = bool(np.array_equal(s.astype(np.float32).astype(np.float64), s, equal_nan=True))
            self.add_finding("M4", path, n // 2, "float64 → float32 halves it (%s on a sample)"
                             % ("values exact" if exact else "values change: lossy"), exact=exact)
        elif a.dtype.kind in "iu" and a.dtype.itemsize > 1:
            lo, hi = int(a.min()), int(a.max())
            for t in (np.uint8, np.int8, np.int16, np.uint16, np.int32):
                info, size = np.iinfo(t), np.dtype(t).itemsize
                if size < a.dtype.itemsize and info.min <= lo and hi <= info.max:
                    saved = n - n * size // a.dtype.itemsize
                    self.add_finding("M4", path, saved, "%s values in [%d, %d] fit %s"
                                     % (a.dtype, lo, hi, np.dtype(t).name), exact=True)
                    break
        elif a.dtype.kind == "U":
            self.add_finding("M5", path, n, "fixed-width unicode %s: %d chars × 4 bytes per element"
                             % (a.dtype, a.dtype.itemsize // 4), exact=None)

    def _fingerprint(self, a, path, n):
        import hashlib
        np = sys.modules["numpy"]
        flat = a.reshape(-1)
        k = max(1, min(flat.size, (1 << 20) // max(a.itemsize, 1)))
        h = hashlib.sha1(np.ascontiguousarray(flat[:k]).tobytes())
        h.update(np.ascontiguousarray(flat[-k:]).tobytes())
        key = (str(a.dtype), tuple(a.shape), h.hexdigest())
        if key in self._fingerprints:
            self.add_finding("M3", path, n, "same dtype/shape/content as %s" % self._fingerprints[key],
                             exact=True)
        else:
            self._fingerprints[key] = path

    def _pandas(self, obj, path, pd):
        usage = obj.memory_usage(deep=True)
        n = int(usage.sum()) if hasattr(usage, "sum") else int(usage)
        if n < MEM_LARGE_BYTES:
            return n
        frame = obj if isinstance(obj, pd.DataFrame) else obj.to_frame()
        cols = []
        np = sys.modules["numpy"]
        for col in frame.columns:
            s = frame[col]
            b = int(s.memory_usage(deep=True, index=False))
            cols.append((b, col, str(s.dtype)))
            cpath = "%s[%r]" % (path, col)
            if b < MEM_LARGE_BYTES:
                continue
            if s.dtype == object:
                sample = s.iloc[::max(1, len(s) // 100000)]
                strs = sample[sample.map(lambda v: isinstance(v, str))]
                if len(strs):
                    lengths = strs.str.len()
                    uniq = strs.nunique() / max(len(strs), 1)
                    self.add_finding("M5", cpath, b, "object column of strings: mean %.0f chars, %.0f%% unique "
                                     "in a sample%s" % (lengths.mean(), 100 * uniq,
                                                        " → categorical" if uniq < 0.5 else ""),
                                     exact=True if uniq < 0.5 else None)
                else:
                    self.add_finding("M10", cpath, b, "object column of Python objects", exact=None)
            elif s.dtype == np.float64:
                v = s.to_numpy()[::max(1, len(s) // 1000000)]
                exact = bool(np.array_equal(v.astype(np.float32).astype(np.float64), v, equal_nan=True))
                self.add_finding("M4", cpath, b // 2, "float64 column → float32 (%s on a sample)"
                                 % ("values exact" if exact else "values change: lossy"), exact=exact)
        cols.sort(reverse=True)
        self.large.append({"path": path, "type": type(obj).__name__, "bytes": n,
                           "shape": list(obj.shape),
                           "columns": [{"name": str(c), "dtype": d, "bytes": b} for b, c, d in cols[:8]]})
        return n

    def _container(self, obj, path, depth, pairs=False):
        import itertools
        total_len = len(obj)
        step = max(1, total_len // MEM_SAMPLE_ITEMS)
        source = obj.items() if pairs else obj
        seq = list(itertools.islice(source, 0, None, step))     # never materializes the whole container
        scale = total_len / max(len(seq), 1)
        n = sys.getsizeof(obj)
        sub, strs, str_bytes, kinds = 0, [], 0, collections.Counter()
        for i, item in enumerate(seq):
            parts = item if pairs else (item,)
            for p in parts:
                kinds[type(p).__name__] += 1
                if isinstance(p, str):
                    strs.append(len(p))
                    str_bytes += sys.getsizeof(p)
            if pairs:
                sub += self.size(item[0], path, depth + 1)
                sub += self.size(item[1], "%s[%r]" % (path, item[0]) if len(path) < 120 else path, depth + 1)
            else:
                sub += self.size(item, "%s[%d]" % (path, i) if len(path) < 120 else path, depth + 1)
        n += int(sub * scale)
        if n >= MEM_LARGE_BYTES:
            self.large.append({"path": path, "type": type(obj).__name__, "bytes": n, "items": total_len,
                               "item_types": dict(kinds.most_common(4)),
                               "estimated": scale > 1})
            small_objects = sum(c for t, c in kinds.items() if t in ("int", "float", "str", "tuple", "dict"))
            if total_len >= 100000 and small_objects >= 0.8 * sum(kinds.values()):
                self.add_finding("M10", path, n, "%d items of small Python objects (%s) — numpy/arrow columns "
                                 "are typically 5–10× smaller" % (total_len, ", ".join(kinds)), exact=None)
            if strs and str_bytes * scale >= MEM_LARGE_BYTES:
                long_ = sum(1 for x in strs if x > 1024)
                self.add_finding("M5", path, int(str_bytes * scale),
                                 "%d strings, mean %.0f chars%s" % (int(len(strs) * scale), sum(strs) / len(strs),
                                                                   ", %d%% longer than 1 KB" % (100 * long_ // len(strs))
                                                                   if long_ else ""), exact=None)
        return n


def _new_packages(before):
    """Top-level third-party packages first imported by the integration."""
    stdlib = getattr(sys, "stdlib_module_names", None)
    pkgs = {}
    for name in set(sys.modules) - before:
        top = name.split(".")[0]
        if top.startswith("_") or top == "code_loader" or (stdlib and top in stdlib):
            continue
        mod = sys.modules.get(top)
        f = getattr(mod, "__file__", None) or ""
        if not f or ("site-packages" not in f and "dist-packages" not in f):
            continue
        pkgs.setdefault(top, {"modules": 0, "dir": os.path.dirname(os.path.realpath(f))})
        pkgs[top]["modules"] += 1
    return pkgs


def _direct_imports(root):
    """Top-level packages the integration's own modules import directly (`import x` or
    `from x import y`) — only these are the integration's to drop."""
    import types
    direct = set()
    for _mname, space in user_namespaces(root):
        for v in list(space.values()):
            if isinstance(v, types.ModuleType):
                direct.add(v.__name__.split(".")[0])
            else:
                m = getattr(v, "__module__", None)
                if isinstance(m, str):
                    direct.add(m.split(".")[0])
    return direct


HEAVY_PACKAGE_MODULES = 20      # a package with this many modules is worth an import finding
LATE_STAGES = ("metrics", "visualizers")


class _StageProfiles(object):
    """One cProfile per stage of the memory pass, so a package's use can be placed in the
    stage that needed it."""

    def __init__(self):
        self.profiles, self._on = {}, None

    def start(self, stage):
        self.stop()
        self._on = self.profiles.setdefault(stage, cProfile.Profile())
        self._on.enable()

    def stop(self):
        if self._on is not None:
            self._on.disable()
            self._on = None


NOQA = re.compile(r"#\s*noqa\b(?::\s*([A-Z0-9, ]+))?", re.IGNORECASE)


def _static_unused_imports(root):
    """Imports in the integration's own files whose bound name is never referenced in that
    file (names listed in `__all__` and `__init__.py` re-exports count as used)."""
    import ast
    root = os.path.realpath(root)
    files = set()
    for _name, space in user_namespaces(root):
        f = space.get("__file__") or ""
        if f.endswith(".py") and os.path.realpath(f).startswith(root + os.sep):
            files.add(os.path.realpath(f))
    out = []
    for f in sorted(files):
        if os.path.basename(f) == "__init__.py":
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                text = fh.read()
            tree = ast.parse(text, filename=f)
        except (OSError, SyntaxError, ValueError):
            continue
        lines = text.splitlines()

        def kept_on_purpose(node):
            # `# noqa` / `# noqa: F401` on the import marks a deliberate re-export or side effect
            for ln in range(node.lineno, (getattr(node, "end_lineno", None) or node.lineno) + 1):
                m = NOQA.search(lines[ln - 1]) if ln <= len(lines) else None
                if m and (not m.group(1) or "F401" in m.group(1).upper()):
                    return True
            return False
        bound = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)) and kept_on_purpose(node):
                continue
            if isinstance(node, ast.Import):
                for a in node.names:
                    bound.append((a.asname or a.name.split(".")[0], a.name, node.lineno))
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for a in node.names:
                    if a.name != "*":
                        bound.append((a.asname or a.name, node.module, node.lineno))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        exported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                exported |= {c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
        for name, module, line in bound:
            if name not in names and name not in exported:
                out.append({"file": os.path.relpath(f, root), "line": line, "name": name, "module": module,
                            "package": module.split(".")[0]})
    return out


def _used_packages(prof, pkgs):
    """Packages whose code ran while profiling (preprocess + every sample phase)."""
    import pstats
    files = set()
    for (filename, _line, fname) in pstats.Stats(prof).stats:
        files.add(filename if filename != "~" else fname)
    # Some extension modules (e.g. OpenCV) label their C functions just "<name>", without the
    # module: resolve those against each package's top-level names (errs toward "used").
    bare = {f[1:-1] for f in files if f.startswith("<") and f.endswith(">") and " " not in f}
    used = set()
    for top, info in pkgs.items():
        d = info["dir"] + os.sep
        mod = sys.modules.get(top)
        if any(f.startswith(d) or ("%s." % top) in f for f in files) or \
                any(hasattr(mod, name) for name in bare):
            used.add(top)
    return used


def worker_memory(plan, result):
    """User-code memory of one worker process. Phase 1 (RSS only): generation, then metrics
    + loss, then visualizers, in one process — a worst case for one worker — fed saved
    tensors, so the model is never loaded and the pass itself holds nothing between rows.
    Phase 2: tracemalloc per-handler peaks on a few samples, after the footprint is
    recorded (tracemalloc's own bookkeeping must not inflate it)."""
    import tracemalloc
    import numpy as np
    import code_loader  # noqa: F401  (part of the baseline, not of the integration)
    rss = {"baseline": rss_now_gb()}
    modules_before = set(sys.modules)
    prof = _StageProfiles()
    lens = {}

    def on_stage(name):
        rss[name] = rss_now_gb()
        rss[name + "_peak"] = peak_rss_gb()        # high-water so far (transients inside the stage)
        if name == "import":
            prof.start("preprocess")   # preprocess and the samples count as "use"; import alone doesn't
        if name == "first_calls":
            lens.update(_container_lengths(plan["root"]))

    integ = Integration(plan["root"], plan["entry"]).load_light(on_stage=on_stage)
    result["pid"] = os.getpid()
    result["startup_seconds"] = integ.startup_seconds
    result["state_lengths"] = {k: len(v) for k, v in integ.sample_ids.items()}
    objects_start = _object_counts()
    rec = MemRecorder()
    instrument_registry(rec)
    _, handlers = mapping_info()
    has_masks, has_fp = instance_encoders()
    selection = select_samples(integ, plan["samples_per_state"], plan["seed"], "random")
    trace, n_rows = [], 0
    step = max(1, len(selection) // 50)
    prof.start("generation")
    lens_mid = {}
    # Object counts halfway through and at the end of each stage: a leak keeps growing in the
    # second half of a stage; a cache that filled up and stopped does not.
    stage_objects = {}

    def counts_paused(stage):
        prof.stop()
        c = _object_counts()
        prof.start(stage)
        return c
    for i, (state, sid) in enumerate(selection):
        if i == len(selection) // 2:
            lens_mid = _container_lengths(plan["root"])
            stage_objects["generation"] = [counts_paused("generation")]
        fetch(integ, state, sid)                  # result dropped: hold nothing
        if has_masks:                             # instance rows: built per instance, also dropped
            for one in (sid if isinstance(sid, list) else [sid]):
                run_instance_masks(integ, state, one)
        n_rows += entry_rows(sid)
        if i % step == 0 or i == len(selection) - 1:
            trace.append((n_rows, rss_now_gb()))
    rss["generation"] = rss_now_gb()
    rss["generation_peak"] = peak_rss_gb()
    if "generation" in stage_objects:
        stage_objects["generation"].append(counts_paused("generation"))

    payload = LazyPayload(plan["payload_path"]) if plan.get("payload_path") and \
        os.path.isfile(plan["payload_path"]) else None
    vis_samples = plan.get("vis_samples") or []
    unsupported = {}

    def run_metrics(rows_idx):
        by_state = collections.OrderedDict()
        for idx in rows_idx:
            state, rid = vis_samples[idx]
            by_state.setdefault(state, []).append((idx, rid))
        for state, items in by_state.items():
            for b in range(0, len(items), max(1, plan.get("batch_size") or 1)):
                batch = items[b:b + max(1, plan.get("batch_size") or 1)]
                rows = [payload.row(idx) for idx, _ in batch]
                inputs = {k: np.stack([r["input"][k] for r in rows]) for k in rows[0]["input"]}
                gts = {k: np.stack([r["gt"][k] for r in rows]) for k in rows[0]["gt"]} or None
                preds = [np.stack([r["pred"][str(k)] for r in rows]) for k in range(len(rows[0]["pred"]))]
                _run_scored_handlers(integ, handlers, state, [(rid,) for _, rid in batch],
                                     inputs, gts, preds, None, unsupported)
                if has_fp:
                    run_false_positives(integ, state, [rid for _, rid in batch], preds)
                del rows, inputs, gts, preds

    def run_visualizers(rows_idx):
        visualizers = [(n, a) for k, n, a in handlers if k == "visualizer"]
        for idx in rows_idx:
            state, rid = vis_samples[idx]
            p = payload.row(idx)
            preds = [p["pred"][str(k)] for k in range(len(p["pred"]))]
            for name, args in visualizers:
                try:
                    tensors = {arg: np.expand_dims(resolve_arg(t, s, p["input"], p["gt"] or None, preds), 0)
                               for arg, (t, s) in args.items()}
                except Unsupported:
                    continue
                with working_dir(integ.root), captured_stdout():
                    integ.loader.run_visualizer(name, np.array([rid]), integ.states[state], tensors)
            del p, preds

    all_idx = list(range(len(vis_samples))) if payload is not None else []
    prof.start("metrics")
    half = len(all_idx) // 2
    if all_idx:
        run_metrics(all_idx[:half])
        stage_objects["metrics"] = [counts_paused("metrics")]
        run_metrics(all_idx[half:])
        stage_objects["metrics"].append(counts_paused("metrics"))
    rss["metrics"] = rss_now_gb()
    rss["metrics_peak"] = peak_rss_gb()
    prof.start("visualizers")
    if all_idx:
        run_visualizers(all_idx[:half])
        stage_objects["visualizers"] = [counts_paused("visualizers")]
        run_visualizers(all_idx[half:])
    rss["visualizers"] = rss_now_gb()
    prof.stop()
    peak = peak_rss_gb()
    rss["peak"] = peak
    lens_end = _container_lengths(plan["root"])
    objects_end = _object_counts()
    if "visualizers" in stage_objects:
        stage_objects["visualizers"].append(objects_end)

    # Phase 2: tracemalloc peaks per handler (the footprint above is already recorded).
    tracemalloc.start(1)
    try:
        rec.phase = "generation"
        for state, sid in selection[:plan.get("trace_samples", 20)]:
            fetch(integ, state, sid)
            if has_masks:
                for one in (sid if isinstance(sid, list) else [sid]):
                    run_instance_masks(integ, state, one)
        trace_idx = all_idx[:min(len(all_idx), max(2 * (plan.get("batch_size") or 1), 8))]
        if trace_idx:
            rec.phase = "metrics"
            run_metrics(trace_idx)
            rec.phase = "visualizers"
            run_visualizers(trace_idx[:8])
    finally:
        tracemalloc.stop()
    if payload is not None:
        payload.close()

    # Census of what the integration holds (after the samples: caches are filled).
    census = Census()
    holders = []
    pre = getattr(integ.loader, "_preprocess_result_cached", None) or {}
    for state, resp in pre.items():
        path = "preprocess[%s]" % _state_name(state)
        holders.append({"path": path, "bytes": census.size(resp, path)})
    for mname, space in user_namespaces(plan["root"]):
        for k, v in list(space.items()):
            if k.startswith("__"):
                continue
            path = "%s.%s" % (mname, k)
            b = census.size(v, path)
            if b >= 2 ** 20:
                holders.append({"path": path, "bytes": b})
        for k, v in _cached_methods(space):
            path = "%s.%s" % (mname, k)
            b = census.size(v, path)
            if b >= 2 ** 20:
                holders.append({"path": path, "bytes": b})
    holders.sort(key=lambda h: -h["bytes"])

    findings = list(census.findings)
    caches = _lru_caches(plan["root"])
    for name, ci in caches.items():
        if (ci["maxsize"] is None and ci["currsize"] > 0) or \
                (ci["currsize"] >= 1000 and ci["hits"] <= ci["misses"]):
            findings.append({"class": "M6", "path": name, "bytes": 0, "lossless_hint": True,
                             "detail": "lru_cache maxsize=%s holds %d entries (hits %d, misses %d)"
                                       % (ci["maxsize"], ci["currsize"], ci["hits"], ci["misses"])})
    for name, before in lens.items():
        after = lens_end.get(name, before)
        # a cache that filled up and stopped (bounded) is not growth: it must still grow in the
        # second half of the samples
        if after - before >= max(10, n_rows // 2) and after > lens_mid.get(name, before):
            findings.append({"class": "M8", "path": name, "bytes": 0, "lossless_hint": None,
                             "detail": "global container grew %d → %d over %d samples" % (before, after, n_rows)})
    for kind, n in objects_end.items():
        late = [st for st, (mid, end) in ((k, v) for k, v in stage_objects.items() if len(v) == 2)
                if end.get(kind, 0) - mid.get(kind, 0) >= 2]
        if n - objects_start.get(kind, 0) >= 3 and (late or not stage_objects):
            findings.append({"class": "M8", "path": kind, "bytes": 0, "lossless_hint": None,
                             "detail": "%d → %d live %s objects across the samples, still growing in the "
                                       "second half of the %s (one per call is never released)" % (
                                           objects_start.get(kind, 0), n, kind, " and ".join(late) or "samples")})
    sessions = sum(v for k, v in objects_start.items() if k != "Figure")
    if sessions:
        findings.append({"class": "M12", "path": "models/sessions", "bytes": 0, "lossless_hint": None,
                         "detail": "%d model/session objects loaded by the integration itself (the main model "
                                   "is not loaded in this pass)" % sessions})
    pkgs = _new_packages(modules_before)
    used_by = {stage: _used_packages(pr, pkgs) for stage, pr in prof.profiles.items()}
    used = set().union(*used_by.values()) if used_by else set()
    direct = _direct_imports(plan["root"])
    unused = {p: i for p, i in pkgs.items() if p not in used and p in direct}
    static_unused = _static_unused_imports(plan["root"])
    where = {}
    for imp in static_unused:
        where.setdefault(imp["package"], []).append("%s:%d" % (imp["file"], imp["line"]))
    for p, info in sorted(unused.items(), key=lambda kv: -kv[1]["modules"]):
        if info["modules"] >= HEAVY_PACKAGE_MODULES:
            findings.append({"class": "M1", "path": p, "bytes": 0, "lossless_hint": True, "variant": "unused",
                             "detail": "imported directly by the integration (%d modules) but none of its code "
                                       "ran in preprocess or any sample%s" % (
                                           info["modules"], "; never referenced at %s" % ", ".join(where[p][:3])
                                           if where.get(p) else "")})
    # used, but only by the metrics or only by the visualizers: imported inside them, it leaves
    # every worker's start-up and the memory of the phases before it
    late = {}
    for p, info in pkgs.items():
        stages = [st for st, us in used_by.items() if p in us]
        if p in direct and len(stages) == 1 and stages[0] in LATE_STAGES and info["modules"] >= HEAVY_PACKAGE_MODULES:
            late[p] = stages[0]
            findings.append({"class": "M1", "path": p, "bytes": 0, "lossless_hint": True, "variant": "lazy",
                             "stage": stages[0],
                             "detail": "imported at start-up (%d modules) but its code ran only in the %s: imported "
                                       "inside them it leaves every worker's start-up and the memory of the phases "
                                       "before them (the %s still pay it once per worker)" % (
                                           info["modules"], stages[0], stages[0])})

    slope, late_slope, late_r2 = None, None, None
    steady = [(n, r) for n, r in (trace[len(trace) // 5:] if len(trace) >= 5 else trace) if r is not None]
    if len(steady) >= 3:
        a, b = _linear_fit([n for n, _ in steady], [r for _, r in steady])
        slope = b * 1000 * 1024                   # MB per 1000 samples
    late = steady[len(steady) // 2:]
    if len(late) >= 4:
        xs, ys = [n for n, _ in late], [r for _, r in late]
        a, b = _linear_fit(xs, ys)
        late_slope = b * 1000 * 1024
        my = sum(ys) / len(ys)
        ss_tot = sum((y - my) ** 2 for y in ys)
        ss_res = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
        late_r2 = 1 - ss_res / ss_tot if ss_tot else None
        rise_gb = ys[-1] - ys[0]
        python_growth = any(f["class"] == "M8" for f in findings)
        if not python_growth and late_r2 is not None and late_r2 >= 0.9 and rise_gb * 1024 >= 32:
            findings.append({"class": "M8", "path": "process RSS", "bytes": int(rise_gb * 2 ** 30),
                             "lossless_hint": None,
                             "detail": "RSS still climbing in the second half of the samples (%.0f MB per 1000 "
                                       "samples, linear) with no Python container growing — possible native "
                                       "growth (a C library's buffers) or allocator retention; confirm on more "
                                       "samples before treating it as a leak" % late_slope})
    base = rss.get("baseline") or 0.0
    held = [r for _, r in trace if r is not None] + [rss.get(k) for k in ("generation", "metrics", "visualizers")
                                                      if rss.get(k) is not None]
    held_samples = (max(held) - rss["first_calls"]) if held and rss.get("first_calls") is not None else None
    # Which stage set the process high-water mark (ru_maxrss only rises).
    stage_peaks = [("import", rss.get("import_peak")), ("preprocess", rss.get("preprocess_peak")),
                   ("first calls", rss.get("first_calls_peak")), ("samples", peak)]
    peak_stage, prev = None, base
    for stage_name, value in stage_peaks:
        if value is not None and value > prev + 0.01:
            peak_stage, prev = stage_name, value
    reachable = sum(h["bytes"] for h in holders) / 2 ** 30
    result["user_memory"] = {
        "rss_gb": rss,
        "footprint_gb": (peak - base) if peak is not None and base else None,
        "peak_stage": peak_stage,
        "breakdown_gb": {
            "import": _delta(rss, "import", "baseline"),
            "preprocess": _delta(rss, "preprocess", "import"),
            "preprocess_transient": _delta(rss, "preprocess_peak", "preprocess"),
            "first_calls": _delta(rss, "first_calls", "preprocess"),
            "samples": held_samples,
        },
        "reachable_gb": reachable,
        "unattributed_gb": (rss["first_calls"] - base - reachable) if rss.get("first_calls") else None,
        "growth_mb_per_1k_samples": slope,
        "growth_late_mb_per_1k_samples": late_slope,
        "growth_late_r2": late_r2,
        "rss_trace": [[n, round(r, 4)] for n, r in trace if r is not None],
        "samples": n_rows,
        "vis_rows": len(all_idx),
        "handlers": rec.stats(),
        "tracemalloc_peaks": rec._has_reset,
        "holders": holders[:20],
        "large_objects": sorted(census.large, key=lambda x: -x["bytes"])[:20],
        "findings": sorted(findings, key=lambda f: -f["bytes"]),
        "caches": caches,
        "objects": {"start": objects_start, "end": objects_end},
        "packages": {"imported": {p: i["modules"] for p, i in pkgs.items()}, "unused": sorted(unused),
                     "used_by_stage": {st: sorted(us) for st, us in used_by.items()}, "late_only": late,
                     "static_unused_imports": static_unused[:50]},
        "unsupported": unsupported,
    }


def _delta(d, a, b):
    return d[a] - d[b] if d.get(a) is not None and d.get(b) is not None else None


_IMPORT_PROBE = """import json, os, subprocess, sys, time
def m():   # current RSS in MB (not the peak: an import's temporaries are freed again)
    try:
        import psutil
        return psutil.Process().memory_info().rss / 2 ** 20
    except ImportError:
        pass
    try:
        with open("/proc/self/statm") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2 ** 20
    except (OSError, ValueError):
        return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) / 1024
m()
for k in %r:
    try:
        __import__(k)
    except Exception:
        pass
tops = lambda: {n.split(".")[0] for n in sys.modules}
before, a, t = tops(), m(), time.perf_counter()
for p in %r:
    __import__(p)
print(json.dumps([m() - a, time.perf_counter() - t, sorted(tops() - before)]))
"""


def _import_probe(python, packages, keep):
    """(MB, seconds, top-level packages newly loaded) of importing `packages` in a fresh
    interpreter that has already imported `keep`: the memory that would really be freed."""
    try:
        v = subprocess.check_output([python, "-c", _IMPORT_PROBE % (list(keep), list(packages))],
                                    stderr=subprocess.DEVNULL, universal_newlines=True, timeout=180)
        mb, sec, loads = json.loads(v.strip().splitlines()[-1])
        return round(float(mb), 1), round(float(sec), 2), loads
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None, None, []


def import_costs(python, packages, keep=(), limit=6):
    """What dropping (or deferring) each candidate import would really save, measured in a fresh
    interpreter that first imports `keep` — the packages the integration's code runs anyway — so
    a dependency other code keeps loaded (torch under torchvision) is not counted.

    Candidates that load each other (ultralytics loads pandas and matplotlib), or load the same
    third-party library that nothing kept loads, only pay off when changed together: they are grouped, and each group of two or more is measured as one.
    Returns {"packages": {name: {"mb", "seconds", "loads"}}, "groups": [{"packages", "mb", "seconds"}]}."""
    packages = list(packages)[:limit]
    keep = [k for k in keep if k not in packages]
    per = {}
    for p in packages:
        mb, sec, loads = _import_probe(python, [p], keep)
        per[p] = {"mb": mb, "seconds": sec, "loads": [x for x in loads if x != p]}
    parent = {p: p for p in packages}

    def find(p):
        while parent[p] != p:
            p = parent[p]
        return p
    for p in packages:
        for q in per[p]["loads"]:
            if q in parent:
                parent[find(q)] = find(p)
    # candidates that load the same third-party library (one nothing kept loads anyway) free it
    # only together; shared standard-library modules are small and don't count
    stdlib = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names)

    def third_party(names):
        return {n for n in names if not n.startswith("_") and n not in stdlib and n not in keep}
    for i, p in enumerate(packages):
        for q in packages[i + 1:]:
            if third_party(per[p]["loads"]) & third_party(per[q]["loads"]):
                parent[find(q)] = find(p)
    members = {}
    for p in packages:
        members.setdefault(find(p), []).append(p)
    groups = []
    for ms in members.values():
        if len(ms) > 1:
            mb, sec, _ = _import_probe(python, sorted(ms), keep)
            groups.append({"packages": sorted(ms), "mb": mb, "seconds": sec})
    return {"packages": per, "groups": groups, "kept": keep}


WORKERS = {"generate": worker_generate, "visualize": worker_visualize, "memory": worker_memory,
           "diagnose": worker_diagnose, "snapshot": worker_snapshot}


def cmd_worker(args):
    plan = _read_json(args.plan)
    result = {"task": args.task}
    try:
        WORKERS[args.task](plan, result)
        code = EXIT_OK
    except Exception:
        result["error"] = traceback.format_exc()[-6000:]
        code = EXIT_RUN_FAILED
    write_json(args.result, result)
    return code


def run_worker(task, plan, run_dir, label, timeout):
    plan_path = os.path.join(run_dir, "plan-%s.json" % label)
    result_path = os.path.join(run_dir, "worker-%s.json" % label)
    write_json(plan_path, plan)
    t0 = time.perf_counter()
    cmd = [sys.executable, os.path.abspath(__file__), "_worker", task,
           "--plan", plan_path, "--result", result_path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        code, log = proc.returncode, proc.stdout + proc.stderr
    except subprocess.TimeoutExpired as exc:
        code, log = EXIT_RUN_FAILED, "worker timed out after %ss\n%s" % (timeout, exc)
    with open(os.path.join(run_dir, "worker-%s.log" % label), "w", encoding="utf-8") as fh:
        fh.write(log or "")
    result = _read_json(result_path) or {}
    if code != 0 and not result.get("error"):
        result["error"] = (log or "")[-4000:] or "worker exited %d" % code
    result["exit_code"] = code
    result["wall_seconds"] = time.perf_counter() - t0
    return result


def _read_json(path):
    if not path or not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- #
# profile
# --------------------------------------------------------------------------- #

def _next_run_dir(out):
    runs = os.path.join(out, "runs")
    os.makedirs(runs, exist_ok=True)
    existing = [int(d) for d in os.listdir(runs) if d.isdigit()]
    path = os.path.join(runs, "%03d" % (max(existing) + 1 if existing else 1))
    os.makedirs(path)
    return path


def cmd_profile(args):
    out = out_dir(args)
    run_dir = _next_run_dir(out)
    _perf_code().save(run_dir, args.root, out)
    entry = args.entry or read_entry_file(args.root)
    floor = _read_json(os.path.join(out, "floor.json"))
    batch_size = args.batch_size or (floor or {}).get("recommended_batch_size") or 8
    base = {"root": args.root, "entry": entry, "seed": args.seed, "batch_size": batch_size}
    timeout = args.worker_timeout
    workers = {}
    args.load_start = load_info()

    print("tl_perf profile -> %s" % run_dir)
    if args.load_start and args.load_start["busy"]:
        print("  warning: machine busy (load %.1f on %d cores) — timings will be noisy" % (
            args.load_start["load1"], args.load_start["cores"]))
    print("  [1/6] generation + inference + metrics (server-default order)...", flush=True)
    gen = workers["generate"] = run_worker("generate", dict(
        base, mode="random", samples_per_state=args.samples, metrics=True,
        vis_samples=args.vis_samples, max_seconds=args.max_seconds,
        payload_path=os.path.join(run_dir, "vis_payload.npz")), run_dir, "generate", timeout)
    if gen.get("error"):
        print("tl_perf profile: generation worker failed:\n%s" % gen["error"], file=sys.stderr)
        return EXIT_RUN_FAILED

    if not args.no_what_if:
        print("  [2/6] generation, sorted-order what-if...", flush=True)
        workers["generate_sorted"] = run_worker("generate", dict(
            base, mode="contiguous", samples_per_state=args.samples, metrics=False,
            max_seconds=args.max_seconds), run_dir, "generate_sorted", timeout)
    if gen.get("vis_samples"):
        print("  [3/6] visualizers (fresh process, payload tensors)...", flush=True)
        workers["visualize"] = run_worker("visualize", dict(
            base, payload_path=os.path.join(run_dir, "vis_payload.npz"),
            vis_samples=gen["vis_samples"]), run_dir, "visualize", timeout)
    print("  [4/6] diagnostics (file reads, repeated calls)...", flush=True)
    workers["diagnose"] = run_worker("diagnose", dict(
        base, mode="random", samples=args.diagnose_samples), run_dir, "diagnose", timeout)
    workers["diagnose_sorted"] = run_worker("diagnose", dict(
        base, mode="contiguous", samples=args.diagnose_samples), run_dir, "diagnose_sorted", timeout)

    baseline_dir = os.path.join(out, "baseline")
    set_baseline = args.set_baseline or not os.path.isdir(baseline_dir)
    print("  [5/6] output snapshot%s..." % (" x2 (baseline + determinism)" if set_baseline else ""),
          flush=True)
    snap_plan = dict(base, samples_per_state=args.snapshot_samples,
                     snapshot_dir=os.path.join(run_dir, "snapshot"))
    workers["snapshot"] = run_worker("snapshot", snap_plan, run_dir, "snapshot", timeout)
    nondet = None
    if set_baseline and not workers["snapshot"].get("error"):
        workers["snapshot_repeat"] = run_worker("snapshot", dict(
            snap_plan, snapshot_dir=os.path.join(run_dir, "snapshot_repeat")),
            run_dir, "snapshot_repeat", timeout)
        if not workers["snapshot_repeat"].get("error"):
            nondet = determinism(load_snapshot(os.path.join(run_dir, "snapshot")),
                                 load_snapshot(os.path.join(run_dir, "snapshot_repeat")))
            write_json(os.path.join(run_dir, "determinism.json"), nondet)

    if not args.no_memory:
        print("  [6/6] user-code memory%s (model-free, one process)..." % (
            " x2 (baseline + noise)" if set_baseline else ""), flush=True)
        mem_plan = dict(base, samples_per_state=args.memory_samples, trace_samples=20,
                        payload_path=os.path.join(run_dir, "vis_payload.npz"),
                        vis_samples=gen.get("vis_samples") or [])
        workers["memory"] = run_worker("memory", mem_plan, run_dir, "memory", timeout)
        if set_baseline and not workers["memory"].get("error"):
            workers["memory_repeat"] = run_worker("memory", mem_plan, run_dir, "memory_repeat", timeout)
        um = workers["memory"].get("user_memory")
        heavy = [f["path"] for f in (um or {}).get("findings") or [] if f["class"] == "M1"]
        if um and heavy and not args.no_import_costs:
            used = set().union(*[set(v) for v in ((um.get("packages") or {}).get("used_by_stage") or {}).values()])
            ic = import_costs(sys.executable, heavy, keep=sorted(used - set(heavy)))
            um["import_costs_mb"] = {k: v["mb"] for k, v in ic["packages"].items()}
            um["import_costs_seconds"] = {k: v["seconds"] for k, v in ic["packages"].items()}
            um["import_loads"] = {k: v["loads"] for k, v in ic["packages"].items()}
            um["import_groups"] = ic["groups"]
            um["import_kept"] = ic["kept"]
        if um:
            write_json(os.path.join(run_dir, "memory.json"), um)

    profile = _assemble_profile(args, run_dir, entry, batch_size, floor, workers, nondet)
    write_json(os.path.join(run_dir, "profile.json"), profile)
    write_json(os.path.join(out, "profile.json"), profile)
    early_patch = None
    if set_baseline and nondet is not None:
        first_baseline = not os.path.isdir(baseline_dir)
        if os.path.isdir(baseline_dir):
            shutil.rmtree(baseline_dir)
        if os.path.exists(os.path.join(out, "accepted.json")):
            os.remove(os.path.join(out, "accepted.json"))   # gains restart from the new baseline
        if os.path.exists(os.path.join(out, "correctness.json")):
            # fixes before this baseline are part of it now; kept apart for the report
            os.replace(os.path.join(out, "correctness.json"),
                       os.path.join(out, "correctness-before-run%s.json" % os.path.basename(run_dir)))
        shutil.copytree(run_dir, baseline_dir,
                        ignore=shutil.ignore_patterns("vis_payload.npz", "snapshot_repeat"))
        if first_baseline:
            early_patch = _perf_code().record_baseline(out, baseline_dir)
    _print_profile(profile, set_baseline and nondet is not None, baseline_dir)
    if early_patch:
        print("  changes made before the baseline saved: %s" % early_patch)
    for k in ("memory", "memory_repeat"):
        if workers.get(k, {}).get("error"):
            print("  warning: the memory pass failed (runtime results are unaffected):\n%s"
                  % workers[k]["error"][-1500:], file=sys.stderr)
    failed = [k for k, w in workers.items() if w.get("error") and not k.startswith("memory")]
    return EXIT_RUN_FAILED if failed else EXIT_OK


def _assemble_profile(args, run_dir, entry, batch_size, floor, workers, nondet):
    gen = workers["generate"]
    vis = workers.get("visualize") or {}
    unsupported = dict(gen.get("unsupported") or {})
    unsupported.update(vis.get("unsupported") or {})

    def diag(name):
        w = workers.get(name) or {}
        return None if w.get("error") or not w else {"reads": w.get("reads"), "calls": w.get("calls")}

    # the memory pass profiles preprocess (slower by design): keep it out of the startup timing
    startups = [w["startup_seconds"] for k, w in workers.items()
                if w.get("startup_seconds") is not None and not k.startswith("memory")]
    user_memory = (workers.get("memory") or {}).get("user_memory")
    if user_memory:
        rep = ((workers.get("memory_repeat") or {}).get("user_memory") or {}).get("footprint_gb")
        fp = user_memory.get("footprint_gb")
        user_memory["noise"] = abs(rep - fp) / fp if rep and fp else None
    return {
        "run": os.path.basename(run_dir),
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "root": args.root, "entry": entry,
        "config": {"samples_per_state": args.samples, "seed": args.seed, "batch_size": batch_size,
                   "vis_samples": args.vis_samples, "diagnose_samples": args.diagnose_samples,
                   "snapshot_samples_per_state": args.snapshot_samples,
                   "order": "server-default (random order)"},
        "format": PROFILE_FORMAT,
        "code_loader": (code_loader_info() or {}).get("version"),
        "float16_simulation": float16_simulation_info(),
        "load": {"start": getattr(args, "load_start", None), "end": load_info()},
        "floor": None if not floor else {
            k: floor.get(k) for k in ("t_inf_per_sample_mean_seconds", "recommended_batch_size",
                                      "framework", "device", "knee_reached")},
        "dataset": {"state_lengths": gen.get("state_lengths"), "grouped": gen.get("grouped")},
        "mapping": gen.get("mapping"),
        "handler_functions": gen.get("handler_functions"),
        "startup": {"per_worker_seconds": startups, "stats": percentiles(startups)},
        "generation": gen.get("generation"),
        "generation_sorted_what_if": (workers.get("generate_sorted") or {}).get("generation"),
        "inference": gen.get("inference"),
        "instances": gen.get("instances"),
        "metrics": gen.get("metrics"),
        "visualizers": vis.get("visualizers"),
        "diagnostics": {"server_order": diag("diagnose"), "sorted_what_if": diag("diagnose_sorted")},
        "determinism": None if nondet is None else {f: len(v["samples"]) for f, v in nondet.items()},
        "memory": {k: w.get("memory") for k, w in workers.items() if w.get("memory")},
        "user_memory": user_memory,
        "unsupported": unsupported,
        "truncated": bool(gen.get("truncated")),
        "workers": {k: {"exit_code": w.get("exit_code"), "wall_seconds": w.get("wall_seconds"),
                        "error": (w.get("error") or "")[-600:] or None} for k, w in workers.items()},
    }


def _print_handler_table(handlers, per_label):
    rows = sorted(handlers.values(), key=lambda h: -(h.get("per_sample_mean_seconds") or 0))
    for h in rows:
        print("    %-12s %-34s %8.2f %12s %12s" % (
            h["kind"], h["name"][:34], h["calls_per_sample"] or 0,
            fmt_ms(h["per_sample_mean_seconds"] or 0), fmt_ms(h["per_call_seconds"].get("p95", 0))))


def _print_profile(p, baseline_set, baseline_dir):
    gen = p["generation"] or {}
    print("  dataset %s; profiled %s samples; batch %s" % (
        p["dataset"]["state_lengths"], gen.get("samples"), p["config"]["batch_size"]))
    st = p["startup"]["stats"]
    if st.get("n"):
        print("  startup (import + preprocess) per worker: mean %.2f s (n=%d)" % (st["mean"], st["n"]))
    g = gen.get("per_sample_seconds") or {}
    w = (p.get("generation_sorted_what_if") or {}).get("per_sample_seconds") or {}
    print("  generation per sample: mean %s  p95 %s%s" % (
        fmt_ms(g.get("mean", 0)), fmt_ms(g.get("p95", 0)),
        ("   (sorted what-if: mean %s)" % fmt_ms(w["mean"])) if w.get("n") else ""))
    print("    %-12s %-34s %8s %12s %12s" % ("kind", "handler", "calls/s", "mean/sample", "p95/call"))
    _print_handler_table(gen.get("handlers") or {}, "sample")
    inf = p.get("inference") or {}
    if inf.get("per_sample_mean_seconds") is not None:
        print("  inference per sample (batch %s): %s" % (inf["batch_size"], fmt_ms(inf["per_sample_mean_seconds"])))
    if (p.get("metrics") or {}).get("handlers"):
        f16 = p.get("float16_simulation") or {}
        print("  metrics + loss (each loss one sample at a time, as the evaluation calls it; %s):" % (
            "float16 inputs, as on the platform" if f16.get("active") else "float32 inputs"))
        if f16 and not f16.get("active"):
            print("  warning: %s" % f16.get("reason"))
        _print_handler_table(p["metrics"]["handlers"], "sample")
    if (p.get("instances") or {}).get("handlers"):
        print("  element instances (masks per instance, false positives after inference):")
        _print_handler_table(p["instances"]["handlers"], "sample")
        for kind, o in sorted(((p["instances"].get("outputs")) or {}).items()):
            print("    %s: %.1f instances and %.2f MB of masks per sample; mask shape, dtype: %s" % (
                kind, o.get("instances_per_sample") or 0, (o.get("mask_bytes_per_sample") or 0) / 2 ** 20,
                ", ".join("%s x%d" % kv for kv in sorted(o.get("shapes", {}).items()))))
    if p.get("visualizers"):
        v = p["visualizers"]
        print("  visualizers per visualized sample: mean %s (n=%d, fresh process)" % (
            fmt_ms(v["per_sample_seconds"].get("mean", 0)), v["samples"]))
        _print_handler_table(v["handlers"], "sample")
    for label, key in (("server order", "server_order"), ("sorted what-if", "sorted_what_if")):
        d = (p["diagnostics"] or {}).get(key)
        if d and d.get("reads"):
            r = d["reads"]
            print("  reads (%s): %.2f file reads/sample, max %d reads of one file in one sample" % (
                label, r["reads_per_sample"] or 0, r["max_reads_of_one_file_in_one_sample"]))
    d = (p["diagnostics"] or {}).get("server_order") or {}
    for rc in (d.get("calls") or {}).get("repeated_calls", [])[:5]:
        print("  repeated: %s x%.1f/sample from %s (%s/sample)" % (
            rc["function"], rc["calls_per_sample"], ", ".join(rc["called_from"]),
            fmt_ms(rc["cumulative_seconds_per_sample"])))
    if p.get("determinism"):
        print("  nondeterministic outputs (differ between two runs of unchanged code): %s" %
              ", ".join("%s (%d samples)" % kv for kv in sorted(p["determinism"].items())))
    for k, reason in (p.get("unsupported") or {}).items():
        print("  not profiled: %s — %s" % (k, reason))
    _print_user_memory(p.get("user_memory"))
    for k, wk in p["workers"].items():
        if wk.get("error"):
            print("  WORKER FAILED %s: %s" % (k, wk["error"].strip().splitlines()[-1]))
    if baseline_set:
        print("  baseline set -> %s" % baseline_dir)


def _gb(x):
    return "%.2f GB" % x if x is not None else "?"


def _print_user_memory(um):
    if not um:
        return
    b = um["breakdown_gb"]
    print("  user-code memory (one worker, model not loaded): footprint %s, peak during %s%s" % (
        _gb(um.get("footprint_gb")), um.get("peak_stage") or "?",
        "  (noise %.1f%%)" % (100 * um["noise"]) if um.get("noise") is not None else ""))
    print("    held: import %s | preprocess result %s | first calls %s | samples (caches, growth) %s" % (
        _gb(b.get("import")), _gb(b.get("preprocess")), _gb(b.get("first_calls")), _gb(b.get("samples"))))
    if b.get("preprocess_transient"):
        print("    preprocess needs %s more at its peak than it keeps (temporaries)" % _gb(b["preprocess_transient"]))
    if um.get("unattributed_gb") is not None:
        print("    reachable from preprocess results + module globals: %s; unattributed: %s "
              "(freed but kept by the allocator, native libraries, or unreachable holders)" % (
                  _gb(um.get("reachable_gb")), _gb(um["unattributed_gb"])))
    tr = um.get("rss_trace") or []
    if len(tr) >= 2:
        print("    over the samples: RSS %s → %s; late slope %s MB per 1000 samples%s" % (
            _gb(tr[0][1]), _gb(tr[-1][1]),
            "%.0f" % um["growth_late_mb_per_1k_samples"] if um.get("growth_late_mb_per_1k_samples") is not None else "?",
            " (r² %.2f)" % um["growth_late_r2"] if um.get("growth_late_r2") is not None else ""))
    for h in (um.get("holders") or [])[:5]:
        print("    holds %-48s %10s" % (h["path"][:48], _gb(h["bytes"] / 2 ** 30)))
    for f in (um.get("findings") or [])[:8]:
        print("    [%s] %s — %s" % (f["class"], f["path"][:60], f["detail"]))
    if um.get("import_costs_mb"):
        secs = um.get("import_costs_seconds") or {}
        print("    memory an import change would free (on top of the packages the code keeps loaded): %s" % ", ".join(
            "%s %s MB, %s s" % (k, v, secs.get(k, "?")) for k, v in um["import_costs_mb"].items()))
        for g in um.get("import_groups") or []:
            print("    load each other — change together: %s (%s MB, %s s together)" % (
                " + ".join(g["packages"]), g["mb"], g["seconds"]))
    st_unused = (um.get("packages") or {}).get("static_unused_imports") or []
    if st_unused:
        print("    imported but never referenced: %s" % ", ".join(
            "%s (%s:%d)" % (i["name"], i["file"], i["line"]) for i in st_unused[:8]))


# --------------------------------------------------------------------------- #
# compare
# --------------------------------------------------------------------------- #

def _latest_run(out):
    runs = os.path.join(out, "runs")
    names = sorted(d for d in os.listdir(runs) if d.isdigit()) if os.path.isdir(runs) else []
    return os.path.join(runs, names[-1]) if names else None


def pipeline_costs(p):
    def total(block):
        return sum((h.get("per_sample_mean_seconds") or 0)
                   for h in ((p.get(block) or {}).get("handlers") or {}).values())
    return {
        "generation": ((p.get("generation") or {}).get("per_sample_seconds") or {}).get("mean", 0.0),
        "inference": (p.get("inference") or {}).get("per_sample_mean_seconds") or 0.0,
        "metrics": total("metrics"),
        "instances": total("instances"),
        "visualizers": ((p.get("visualizers") or {}).get("per_sample_seconds") or {}).get("mean", 0.0),
    }


def startup_seconds(p):
    """Mean per-worker startup (import + preprocess). Every worker process pays it before its
    first sample; expected totals multiply it by the worker count (see startup_workers)."""
    return (((p.get("startup") or {}).get("stats") or {}).get("mean")) or 0.0


def positive_int(text):
    """argparse type: an integer of at least 1."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more, got %s" % text)
    return value


def startup_workers(out, given=None):
    """How many worker processes pay startup: --startup-workers when given, else the count the
    latest `score` or `compare` run used (score.json / compare.json, newest first), else
    DEFAULT_STARTUP_WORKERS. score, compare and report all resolve it here, so a count given
    once holds for the rest of the loop."""
    if given:
        return given
    paths = [os.path.join(out, name) for name in ("score.json", "compare.json")]
    for path in sorted((q for q in paths if os.path.isfile(q)), key=os.path.getmtime, reverse=True):
        recorded = (_read_json(path) or {}).get("startup_workers")
        if recorded:
            return recorded
    return DEFAULT_STARTUP_WORKERS


def expected_total(p, costs, visualized, workers=DEFAULT_STARTUP_WORKERS):
    n = sum((p.get("dataset") or {}).get("state_lengths", {}).values())
    nv = visualized or n
    return workers * startup_seconds(p) + n * (costs["generation"] + costs["inference"] + costs["metrics"] +
                                     costs.get("instances", 0.0)) + nv * costs["visualizers"]


def model_total(p, costs):
    """Expected model-inference seconds over the dataset, on this machine."""
    return sum((p.get("dataset") or {}).get("state_lengths", {}).values()) * costs["inference"]


def code_total(p, costs, visualized, workers=DEFAULT_STARTUP_WORKERS):
    """Expected seconds of the integration's own code: start-up (import + preprocess), encoders,
    metadata, element instances, metrics, losses and visualizers — everything but the model.
    This is what the runtime gate judges: on the platform the model runs in the evaluation pod
    (usually on a GPU) and the dataset code in the generic pods, so the model's local time —
    often CPU inference — says nothing about the server, while code time carries over."""
    return expected_total(p, costs, visualized, workers) - model_total(p, costs)


def _field_handler(field):
    """'metadata|scan_position|value' -> 'scan_position' (the handler a snapshot field belongs to)."""
    parts = field.split(" ")[0].split("|")
    return parts[1] if len(parts) > 1 else parts[0]


# A correctness fix may not also be a speed or memory change. Fixed limits, above the timing
# noise of two runs of unchanged code (up to ~9% seen), so --min-gain cannot move them.
CORRECTNESS_MAX_CODE_GAIN = 0.15
MODEL_TIME_NOISE = 0.10                   # on top of the runtime tolerance, before warning
CORRECTNESS_MAX_MEMORY_DROP = 0.10        # of the footprint, and at least 128 MB


def _correctness_refusal(eq, changed, gain, mem_drop, mem_ref, fields, regression=None,
                         accept_regression=False, setup_warning=None, min_gain=None):
    """Why `--correctness-fix` may not accept this run, or None. It keeps a bug fix, never a
    speed or memory change: not one that changes outputs and also gets faster or smaller (that
    must land alone), not one with unchanged outputs and a real gain (plain `compare` takes
    it), and not a memory regression (or, under the memory objective, a slowdown) unless the
    agent states it as the fix's accepted cost. A slowdown under the runtime objective is
    recorded with the fix, not refused."""
    declared = {f.strip() for f in (fields or "").split(",") if f.strip()}

    def is_declared(f):
        return f in declared or _field_handler(f) in declared
    missing = [m.split(" @ ")[0] for m in eq.get("missing") or []]
    if eq.get("error") or (missing and not all(is_declared(f) for f in missing)):
        return "the equivalence check is incomplete (%s): re-run `tl_perf profile`" % (
            eq.get("error") or "missing: %s" % ", ".join(sorted(set(missing))[:3]))
    changed = list(changed) + sorted(set(missing) - set(changed))     # a declared output that vanished
    if setup_warning:
        return setup_warning
    if regression and not accept_regression:
        return ("%s: if that is the fix's unavoidable cost, re-run with --accept-regression and say so "
                "in the reason" % regression)
    if eq.get("equivalent"):
        if min_gain is not None and gain >= min_gain:
            return ("the outputs are unchanged and the run is %.0f%% faster: that is a performance change; "
                    "run plain `tl_perf compare`" % (100 * gain))
        return None
    if gain >= CORRECTNESS_MAX_CODE_GAIN or \
            mem_drop >= max(0.125, CORRECTNESS_MAX_MEMORY_DROP * (mem_ref or 0.0)):
        return ("the outputs changed AND the run got faster or smaller: land the fix alone first, "
                "then measure the speed or memory change separately")
    if not fields:
        return ("the outputs changed (%s): declare the outputs the fix is meant to change with "
                "--fields <handler>[,<handler>...]" % ", ".join(changed[:6]))
    extra = [f for f in changed if not is_declared(f)]
    if extra:
        return "outputs changed beyond the declared --fields: %s" % ", ".join(extra[:6])
    return None


def _measure_determinism(run_dir, code_changed):
    """A second output snapshot of `run_dir`, with the code as profiled, and its determinism.json:
    the noise record later changes are judged by once this run is the equivalence baseline."""
    plan = _read_json(os.path.join(run_dir, "plan-snapshot.json"))
    if plan is None or code_changed:
        print("  warning: the fix's own noise was not measured (%s); later comparisons use the "
              "baseline's, re-centred" % ("the code changed after the profile" if code_changed
                                          else "no snapshot plan in the run"), file=sys.stderr)
        return
    print("  measuring the fixed outputs' noise (second snapshot)...", flush=True)
    plan = dict(plan, snapshot_dir=os.path.join(run_dir, "snapshot_repeat"))
    w = run_worker("snapshot", plan, run_dir, "snapshot_repeat", 3600)
    if w.get("error"):
        print("  warning: the second snapshot failed; later comparisons use the baseline's noise, "
              "re-centred:\n%s" % w["error"][-800:], file=sys.stderr)
        return
    write_json(os.path.join(run_dir, "determinism.json"),
               determinism(load_snapshot(os.path.join(run_dir, "snapshot")),
                           load_snapshot(os.path.join(run_dir, "snapshot_repeat"))))


def cmd_compare(args):
    """Equivalence against the ORIGINAL baseline, or the last output-changing correctness fix
    (every step stays lossless relative to it); gain and memory against the last ACCEPTED run (so each change must earn its own
    gain — after one big win, a useless or slower change must not ride on it). An exit 0
    makes the current run the new accepted reference."""
    out = out_dir(args)
    code_mod = _perf_code()
    if _cap_left(code_mod, args.root, out, "compare"):
        return EXIT_BLOCKER
    base_dir = args.baseline or os.path.join(out, "baseline")
    cur_dir = args.run or _latest_run(out)
    accepted = _read_json(os.path.join(out, "accepted.json")) or {}
    ref_dir = args.reference or accepted.get("run") or base_dir
    already_accepted = bool(cur_dir and accepted.get("run")) and \
        os.path.realpath(accepted["run"]) == os.path.realpath(cur_dir)
    if cur_dir and ref_dir and os.path.realpath(ref_dir) == os.path.realpath(cur_dir):
        ref_dir = base_dir
    base_p = _read_json(os.path.join(base_dir, "profile.json"))
    ref_p = _read_json(os.path.join(ref_dir, "profile.json")) or base_p
    cur_p = _read_json(os.path.join(cur_dir, "profile.json")) if cur_dir else None
    if base_p is None or cur_p is None:
        print("tl_perf compare: need a baseline (%s) and a profiled run (%s)" % (base_dir, cur_dir),
              file=sys.stderr)
        return EXIT_BLOCKER
    if args.correctness_fix is not None and (not args.correctness_fix.strip() or args.no_accept):
        print("tl_perf compare: --correctness-fix needs a reason (what was wrong, and on the platform how) "
              "and can't be combined with --no-accept", file=sys.stderr)
        return EXIT_BLOCKER
    # Equivalence is judged against the original baseline — or, after a correctness fix that
    # changed outputs on purpose, against the run that fix was accepted on.
    eq_dir = accepted.get("equivalence_baseline") or base_dir
    if not os.path.isdir(os.path.join(eq_dir, "snapshot")):
        eq_dir = base_dir
    base_snap = load_snapshot(os.path.join(eq_dir, "snapshot"))
    cur_snap = load_snapshot(os.path.join(cur_dir, "snapshot"))
    # The noise record of the equivalence baseline: an output-changing correctness fix measures
    # its own (its outputs can be noisy where the original's were not); else the original's,
    # re-centred on the fixed outputs.
    nondet = _read_json(os.path.join(eq_dir, "determinism.json"))
    if nondet is None:
        nondet = _read_json(os.path.join(base_dir, "determinism.json")) or {}
        if os.path.realpath(eq_dir) != os.path.realpath(base_dir) and nondet and base_snap is not None:
            nondet = recentred(nondet, base_snap)
    reads = load_snapshot_reads(os.path.join(eq_dir, "snapshot")) or \
        load_snapshot_reads(os.path.join(cur_dir, "snapshot"))
    eq = compare_snapshots(base_snap, cur_snap, nondet, args.rtol, args.atol, reads) \
        if base_snap is not None and cur_snap is not None else \
        {"equivalent": False, "error": "snapshot missing"}
    eq_p = _read_json(os.path.join(eq_dir, "profile.json")) or base_p
    f16 = [((p.get("float16_simulation") or {}).get("active")) for p in (eq_p, cur_p)]
    f16_warning = None
    formats = [p.get("format", 1) for p in (eq_p, cur_p)]
    if formats[0] != formats[1]:
        f16_warning = ("the baseline was profiled by an older tl_perf (profile format %d, this run %d: "
                       "metrics and losses are now run as the platform runs them); outputs can differ for "
                       "that reason alone: re-take the baseline (`tl_perf profile --set-baseline` on the "
                       "original code)" % tuple(formats))
    elif f16[0] != f16[1]:
        f16_warning = ("the baseline's metrics and losses ran on %s, this run's on %s: their outputs can "
                       "differ for that reason alone; re-take the baseline (`tl_perf profile --set-baseline` "
                       "on the original code)" % tuple("float16" if a else "float32" for a in f16))

    bc, rc, cc = pipeline_costs(base_p), pipeline_costs(ref_p), pipeline_costs(cur_p)
    workers = startup_workers(out, args.startup_workers)
    bt = expected_total(base_p, bc, args.visualized_samples, workers)
    rt = expected_total(ref_p, rc, args.visualized_samples, workers)
    ct = expected_total(cur_p, cc, args.visualized_samples, workers)
    # The gate judges the integration's own code only; the model's time is reported apart.
    b_code = code_total(base_p, bc, args.visualized_samples, workers)
    r_code = code_total(ref_p, rc, args.visualized_samples, workers)
    c_code = code_total(cur_p, cc, args.visualized_samples, workers)
    gain = (r_code - c_code) / r_code if r_code else 0.0            # this step
    cumulative = (b_code - c_code) / b_code if b_code else 0.0      # since the baseline
    rw = (ref_p.get("generation_sorted_what_if") or {}).get("per_sample_seconds") or {}
    cw = (cur_p.get("generation_sorted_what_if") or {}).get("per_sample_seconds") or {}
    # Memory = the user-code footprint of one worker (memory pass, model not loaded); older
    # profiles without a memory pass fall back to the generation worker's peak.
    r_fp = (ref_p.get("user_memory") or {}).get("footprint_gb")
    c_fp = (cur_p.get("user_memory") or {}).get("footprint_gb")
    if r_fp and c_fp:
        r_mem, c_mem, mem_source = r_fp, c_fp, "user-code footprint (memory pass)"
    else:
        r_mem = ((ref_p.get("memory") or {}).get("generate") or {}).get("peak_rss_gb")
        c_mem = ((cur_p.get("memory") or {}).get("generate") or {}).get("peak_rss_gb")
        mem_source = "generation worker peak RSS"
    mem_increase = (c_mem - r_mem) / r_mem if r_mem and c_mem else 0.0
    triage = (_read_json(os.path.join(out, "score.json")) or {}).get("memory") or {}
    status = triage.get("status", "GREEN")
    max_mem_increase = args.max_mem_increase if args.max_mem_increase is not None else \
        triage.get("runtime_fix_memory_growth", 0.05 if status in ("AMBER", "RED") else 0.10)
    tolerance = args.runtime_tolerance if args.runtime_tolerance is not None else \
        triage.get("runtime_tolerance", RUNTIME_TOLERANCE.get(status, 0.03))
    runtime_change = (c_code - r_code) / r_code if r_code else 0.0   # > 0 = slower than the reference
    mem_drop = (r_mem - c_mem) if r_mem and c_mem else 0.0
    mem_needed = max(args.min_memory_gain * (r_mem or 0.0), 0.0625)
    loads = [((p.get("load") or {}).get("start") or {}).get("load1") for p in (ref_p, cur_p)]
    load_warning = None
    if all(x is not None for x in loads) and max(loads) > 2.0 * max(min(loads), 1.0):
        load_warning = ("the two runs were taken under different machine load (%.1f vs %.1f); "
                        "re-measure before trusting the gain" % tuple(loads))

    regression = None
    if args.objective == "memory" and runtime_change > tolerance:
        regression = "integration code got %.1f%% slower (tolerance %.0f%%)" % (100 * runtime_change, 100 * tolerance)
    elif args.objective != "memory" and mem_increase > max_mem_increase and (c_mem - r_mem) > 0.0625:
        regression = "memory grew %.1f%% (allowed %.0f%%)" % (100 * mem_increase, 100 * max_mem_increase)
    # The model is not gated (lossless fixes don't change it), but a model that got clearly
    # slower means something around it changed: say so.
    r_model, c_model = model_total(ref_p, rc), model_total(cur_p, cc)
    model_warning = None
    if r_model and (c_model - r_model) / r_model > tolerance + MODEL_TIME_NOISE:
        model_warning = ("model inference got %.0f%% slower (%.1f s -> %.1f s): not gated, but check what "
                         "changed around the model (input dtype or shape, session options, threads)" % (
                             100 * (c_model - r_model) / r_model, r_model, c_model))

    if not eq.get("equivalent"):
        code = EXIT_NOT_EQUIVALENT
    elif args.objective == "memory":
        if runtime_change > tolerance:
            code = EXIT_RUNTIME_REGRESSION
        elif mem_drop < mem_needed:
            code = EXIT_NO_GAIN
        else:
            code = EXIT_OK
    elif mem_increase > max_mem_increase and (c_mem - r_mem) > 0.0625:
        code = EXIT_MEMORY_REGRESSION
    elif gain < args.min_gain:
        code = EXIT_NO_GAIN
    else:
        code = EXIT_OK
    correctness = None
    if args.correctness_fix is not None:
        # A correctness fix is kept for what it fixes, not for a gain: whatever the verdict
        # would have been, it is accepted with its reason, so `restore` keeps it. One that
        # changes outputs is listed apart in the report for a person to check.
        changed = sorted((eq.get("mismatched_fields") or {}).keys()) + \
            sorted(f for f, d in (eq.get("nondeterministic_fields") or {}).items() if not d.get("ok"))
        refuse = _correctness_refusal(eq, changed, gain, mem_drop, r_mem, args.fields, regression,
                                      args.accept_regression, f16_warning, args.min_gain)
        if refuse:
            print("tl_perf compare --correctness-fix: not accepted: %s" % refuse, file=sys.stderr)
            return EXIT_BLOCKER
        correctness = {"run": cur_dir, "reason": args.correctness_fix.strip(),
                       "verdict_without_it": code, "accepted_regression": regression,
                       "outputs_changed": not eq.get("equivalent"),
                       "changed_fields": changed + sorted({m.split(" @ ")[0] for m in eq.get("missing") or []}
                                                          - set(changed)), "declared_fields": args.fields,
                       "code_change": -gain, "memory_change": mem_increase,
                       "date": time.strftime("%Y-%m-%d %H:%M")}
        code = EXIT_OK
    report = {
        "baseline": base_dir, "reference": ref_dir, "run": cur_dir, "exit_code": code,
        "equivalence": eq,
        "per_sample_seconds": {"baseline": bc, "reference": rc, "current": cc},
        "startup_seconds_per_worker": {"baseline": startup_seconds(base_p), "reference": startup_seconds(ref_p),
                                       "current": startup_seconds(cur_p)},
        "startup_workers": workers,
        "sorted_what_if_generation_mean": {"reference": rw.get("mean"), "current": cw.get("mean")},
        "equivalence_baseline": eq_dir,
        "expected_total_seconds": {"baseline": bt, "reference": rt, "current": ct},
        "integration_code_seconds": {"baseline": b_code, "reference": r_code, "current": c_code,
                                     "gain": gain, "cumulative_gain": cumulative},
        "model_seconds": {"baseline": model_total(base_p, bc), "reference": model_total(ref_p, rc),
                          "current": model_total(cur_p, cc),
                          "note": "model inference on this machine; not part of the runtime gate"},
        "float16_simulation": cur_p.get("float16_simulation"),
        "float16_warning": f16_warning,
        "model_warning": model_warning,
        "correctness_fix": correctness,
        "objective": args.objective,
        "memory_status": status,
        "peak_rss_gb": {"reference": r_mem, "current": c_mem, "increase": mem_increase, "source": mem_source},
        "memory_gate": {"drop_gb": mem_drop, "needed_gb": mem_needed, "max_increase": max_mem_increase},
        "runtime_change": runtime_change, "runtime_tolerance": tolerance,
        "load_warning": load_warning,
        "thresholds": {"min_gain": args.min_gain, "max_mem_increase": max_mem_increase,
                       "rtol": args.rtol, "atol": args.atol},
        "code_changed_since_profile": code_mod.changed_since(cur_dir, args.root, out),
    }
    path = os.path.join(cur_dir, "compare.json")
    write_json(path, report)
    write_json(os.path.join(out, "compare.json"), report)
    patch = None
    if code == EXIT_OK and not args.no_accept:
        acc = {"run": cur_dir}
        if correctness and correctness["outputs_changed"]:
            acc["equivalence_baseline"] = cur_dir        # later changes must keep the fixed outputs
            _measure_determinism(cur_dir, report["code_changed_since_profile"])
        elif accepted.get("equivalence_baseline"):
            acc["equivalence_baseline"] = accepted["equivalence_baseline"]
        write_json(os.path.join(out, "accepted.json"), acc)
        if correctness:
            log = _read_json(os.path.join(out, "correctness.json")) or []
            log = [c for c in log if os.path.realpath(c.get("run", "")) != os.path.realpath(cur_dir)]
            write_json(os.path.join(out, "correctness.json"), log + [correctness])
        if not already_accepted:
            patch = code_mod.promote(out, ref_dir, cur_dir)
    bw = rw  # printed as the reference column below

    print("tl_perf compare: equivalence vs %s; gain vs %s" % (base_dir, ref_dir))
    verdict = "EQUIVALENT" if eq.get("equivalent") else "NOT EQUIVALENT"
    print("  outputs: %s (%s values compared bit-for-bit%s)" % (
        verdict, eq.get("checked_values"),
        ", tolerance rtol=%g atol=%g" % (args.rtol, args.atol) if args.rtol or args.atol else ""))
    for field, info in (eq.get("mismatched_fields") or {}).items():
        print("    differs: %s in %d samples, e.g. %s" % (field, info["samples"], info["examples"][0]))
    for field, info in (eq.get("nondeterministic_fields") or {}).items():
        b, c = info["baseline"] or {}, info["current"] or {}
        print("    %s: %s (nondeterministic; distribution check mean %.4g->%.4g, std %.4g->%.4g)" % (
            "ok" if info["ok"] else "SHIFTED", field, b.get("mean", 0), c.get("mean", 0),
            b.get("std", 0), c.get("std", 0)))
    for field, info in (eq.get("fed_a_noisy_input") or {}).items():
        print("    %s: reads a nondeterministic input: %d samples compared within 3x their own or the "
              "field's typical baseline difference (%d beyond it, %d allowed)" % (
                  field, info["samples"], info["beyond_own"], info["allowed_beyond"]))
    for m in eq.get("missing") or []:
        print("    missing: %s" % m)
    print("  %-12s %12s %12s %12s" % ("per sample", "baseline", "reference", "current"))
    for block in ("generation", "inference", "metrics", "visualizers"):
        print("  %-12s %12s %12s %12s" % (block, fmt_ms(bc[block]), fmt_ms(rc[block]), fmt_ms(cc[block])))
    print("  %-12s %12s %12s %12s" % ("startup/wkr", "%.2f s" % startup_seconds(base_p),
                                      "%.2f s" % startup_seconds(ref_p), "%.2f s" % startup_seconds(cur_p)))
    if bw.get("mean") and cw.get("mean"):
        print("  %-12s %12s %12s %12s" % ("gen (sorted)", "", fmt_ms(bw["mean"]), fmt_ms(cw["mean"])))
    print("  integration code: %.1f s -> %.1f s (this change %+.1f%%; since baseline %+.1f%%) — the gate" % (
        r_code, c_code, -100.0 * gain, -100.0 * cumulative))
    print("  model inference: %.1f s -> %.1f s on this machine (not gated: the model is not what "
          "lossless fixes change); expected total %.1f s -> %.1f s" % (
              model_total(ref_p, rc), model_total(cur_p, cc), rt, ct))
    if r_mem and c_mem:
        print("  memory (%s): %.2f GB -> %.2f GB (%+.1f%%)" % (mem_source, r_mem, c_mem, 100 * mem_increase))
    if args.objective == "memory":
        print("  memory objective (status %s): needs -%.2f GB; runtime %+.1f%% (tolerance +%.0f%%)" % (
            status, mem_needed, 100 * runtime_change, 100 * tolerance))
    if load_warning:
        print("  warning: %s" % load_warning)
    if f16_warning:
        print("  warning: %s" % f16_warning)
    if model_warning:
        print("  warning: %s" % model_warning)
    if report["code_changed_since_profile"]:
        print("  warning: the code changed after this profile (%s); the saved code is the profiled one"
              % ", ".join(report["code_changed_since_profile"]))
    if correctness:
        print("  accepted as a CORRECTNESS FIX (without it: exit %d): %s" % (
            correctness["verdict_without_it"], correctness["reason"]))
        if correctness["outputs_changed"]:
            print("  outputs changed (%s): listed for a person to check in the report; later changes are "
                  "compared with this run's outputs" % ", ".join(correctness["changed_fields"][:6]))
    if code == EXIT_OK and not args.no_accept:
        print("  accepted: this run is now the reference for the next change")
        if patch:
            print("  fix saved: %s" % patch)
    elif code != EXIT_OK:
        print("  not accepted: `tl_perf restore` puts the code back to the reference")
    print("  -> %s (exit %d)" % (path, code))
    return code


# --------------------------------------------------------------------------- #
# score
# --------------------------------------------------------------------------- #

def _evidence(p):
    """{"kind:name": [evidence, ...]} plus block-level notes, from the diagnostics."""
    names = p.get("handler_functions") or {}
    by_fn = {}
    for key, fn in names.items():
        by_fn.setdefault(fn, []).append(key)
    per_handler, notes = {}, []
    diag = (p.get("diagnostics") or {})
    server = (diag.get("server_order") or {})
    for rc in ((server.get("calls") or {}).get("repeated_calls") or []):
        text = "%s runs %.1fx per sample, called from %s" % (
            rc["function"], rc["calls_per_sample"], ", ".join(rc["called_from"]))
        for key in by_fn.get(rc["function"], []):
            per_handler.setdefault(key, []).append(text)
        for caller in rc["called_from"]:
            for key in by_fn.get(caller, []):
                per_handler.setdefault(key, []).append(
                    "re-invokes %s (%s per sample)" % (rc["function"], fmt_ms(rc["cumulative_seconds_per_sample"])))
    implicated = set(per_handler)
    reads = server.get("reads") or {}
    sorted_reads = ((diag.get("sorted_what_if") or {}).get("reads") or {})
    inputs = [k for k in ((p.get("generation") or {}).get("handlers") or {}) if k.startswith("input:")]
    if reads.get("max_reads_of_one_file_in_one_sample", 0) > 1:
        text = "the same file is read up to %dx within one sample (%d of %d samples)" % (
            reads["max_reads_of_one_file_in_one_sample"], reads["samples_with_repeated_reads"], reads["samples"])
        notes.append(text)
        for key in implicated:          # attributed only where the call analysis points
            per_handler[key].append(text)
    rs, rw = reads.get("reads_per_sample"), sorted_reads.get("reads_per_sample")
    if rs and rw is not None and rs >= 0.5 and rw < 0.5 * rs:
        text = ("%.2f file reads per sample in server order vs %.2f in sorted order: the storage "
                "layout does not match the order samples are processed in" % (rs, rw))
        notes.append(text)
        for key in inputs:
            per_handler.setdefault(key, []).append(text)
    return per_handler, notes


RUNTIME_TOLERANCE = {"RED": 0.15, "AMBER": 0.03, "GREEN": 0.03}   # runtime a memory fix may cost
MIN_CODE_SHARE = 0.10                # a candidate this share of integration-code time is worth a look
PRIORITIES = ("runtime", "memory")
PRIORITY_MEMORY_TOLERANCE = 0.15     # runtime a memory fix may cost with memory first


def _leap_cluster_memory_gb():
    try:
        out = subprocess.check_output(["leap", "server", "info"], stderr=subprocess.STDOUT,
                                      universal_newlines=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"clustermemorygb:\s*([0-9.]+)", out)
    v = float(m.group(1)) if m else 0.0
    return v or None


def memory_budget(memory_gb=None):
    """(GB, source): what one integration's workers share — the user's figure, else the local
    Tensorleap server's configured memory, else this machine's RAM."""
    if memory_gb:
        return memory_gb, "--memory-gb"
    gb = _leap_cluster_memory_gb()
    if gb:
        return gb, "leap server info (clustermemorygb)"
    return (memory_info() or {}).get("total_gb"), "this machine's RAM"


def memory_triage(p, budget_gb, budget_source, symptom="none", red_share=0.5, amber_share=0.25,
                  holder_gb=1.0, priority="memory"):
    """GREEN / AMBER / RED for the user-code footprint, with the reasons, the loop order and
    the runtime a memory fix may cost. With priority 'memory' (the default: memory wins
    conflicts with runtime) the memory loop runs first whatever the status, a memory fix may cost up to
    PRIORITY_MEMORY_TOLERANCE of runtime, and a runtime fix may not grow memory."""
    um = p.get("user_memory") or {}
    fp = um.get("footprint_gb")
    levels = ("GREEN", "AMBER", "RED")
    state = {"status": "GREEN"}
    reasons = []

    def raise_to(level, why):
        if levels.index(level) > levels.index(state["status"]):
            state["status"] = level
        reasons.append("%s: %s" % (level, why))

    errors = " ".join((w.get("error") or "") for w in (p.get("workers") or {}).values())
    if symptom == "oom":
        raise_to("RED", "the user reports out-of-memory failures")
    if "MemoryError" in errors or "Killed" in errors:
        raise_to("RED", "a local profiling pass ran out of memory")
    if fp and budget_gb and fp > red_share * budget_gb:
        raise_to("RED", "one worker's user code holds %.1f GB, over %.0f%% of the %.0f GB budget - fewer than %d "
                 "workers fit" % (fp, 100 * red_share, budget_gb, int(round(1 / red_share))))
    if symptom == "high":
        raise_to("AMBER", "the user reports high memory use")
    if fp and budget_gb and fp > amber_share * budget_gb:
        raise_to("AMBER", "one worker's user code holds %.1f GB, over %.0f%% of the %.0f GB budget"
                 % (fp, 100 * amber_share, budget_gb))
    big = [h for h in um.get("holders") or [] if h["bytes"] >= holder_gb * 2 ** 30]
    if big:
        raise_to("AMBER", "%s alone holds %.1f GB in every worker" % (big[0]["path"], big[0]["bytes"] / 2 ** 30))
    leaks = [f for f in um.get("findings") or [] if f["class"] == "M8"]
    if leaks:
        raise_to("AMBER", "memory grows with the samples (%s)" % leaks[0]["path"])
    if not um:
        reasons.append("no memory pass in this profile (run `tl_perf profile` without --no-memory)")
    status = state["status"]
    memory_first = status == "RED" or priority == "memory"
    if priority == "memory":
        reasons.append("priority: memory first (memory wins conflicts with runtime)")
    return {"status": status, "reasons": reasons, "footprint_gb": fp, "budget_gb": budget_gb,
            "budget_source": budget_source, "priority": priority,
            "workers_that_fit": (budget_gb / fp) if fp and budget_gb else None,
            "order": "memory loop first, then runtime" if memory_first else "runtime loop first, then memory",
            "memory_loop": "all lossless memory candidates" if priority == "memory" else
                           {"RED": "all lossless memory candidates", "AMBER": "all lossless memory candidates",
                            "GREEN": "free wins only (no runtime cost beyond noise)"}[status],
            "runtime_tolerance": max(RUNTIME_TOLERANCE[status], PRIORITY_MEMORY_TOLERANCE)
                                 if priority == "memory" else RUNTIME_TOLERANCE[status],
            "runtime_fix_memory_growth": 0.0 if priority == "memory" else (0.05 if status in ("AMBER", "RED") else 0.10)}


def memory_candidates(p):
    """Ranked user-code memory candidates: census findings, the largest holders, and the
    handlers with the largest per-call peaks. Bytes are what one worker would hold less."""
    um = p.get("user_memory") or {}
    fp_bytes = (um.get("footprint_gb") or 0) * 2 ** 30
    floor = max(0.05 * fp_bytes, 64 * 2 ** 20)
    costs = um.get("import_costs_mb") or {}
    cands, covered = [], set()

    def add(cls, target, nbytes, confidence, evidence, hint=None, sized=True):
        cands.append({"class": cls, "target": target, "bytes": int(nbytes),
                      "share_of_footprint": nbytes / fp_bytes if fp_bytes else None,
                      "confidence": confidence, "priority": nbytes * confidence,
                      "evidence": evidence, "lossless_hint": hint, "size_known": sized})

    secs = um.get("import_costs_seconds") or {}
    grouped = {}
    for g in um.get("import_groups") or []:
        for name in g["packages"]:
            grouped[name] = g
    for g in um.get("import_groups") or []:
        add("M1", " + ".join(g["packages"]), (g.get("mb") or 0) * 2 ** 20, 0.8,
            ["these packages load each other: making one lazy or removing it frees nothing while another "
             "still loads it — change them together, as one candidate",
             "together they would free %s MB and %s s per worker" % (g.get("mb"), g.get("seconds"))],
            True, sized=bool(g.get("mb")))
        covered.update(g["packages"])
    for f in um.get("findings") or []:
        if f["class"] == "M1" and f["path"] in grouped:
            continue
        nbytes = f["bytes"]
        ev = [f["detail"]]
        if f["class"] == "M1" and costs.get(f["path"]) is not None:
            nbytes = costs[f["path"]] * 2 ** 20
            ev.append("would free %s MB and %s s per worker (measured on top of the packages the code keeps "
                      "loaded)" % (costs[f["path"]], secs.get(f["path"], "?")))
        conf = {True: 0.8, None: 0.5, False: 0.3}.get(f.get("lossless_hint"), 0.5)
        add(f["class"], f["path"], nbytes, conf, ev, f.get("lossless_hint"), sized=nbytes > 0)
        covered.add(f["path"])
    leaves = [o for o in um.get("large_objects") or [] if o.get("type") in ("ndarray", "DataFrame", "Series")]
    for o in leaves:
        if o["path"] not in covered and o["bytes"] >= floor:
            add("holder", o["path"], o["bytes"], 0.5,
                ["held by every worker process: %.2f GB (%s%s)" % (
                    o["bytes"] / 2 ** 30, o.get("dtype") or o["type"],
                    " %s" % o["shape"] if o.get("shape") else "")])
            covered.add(o["path"])
    for h in um.get("holders") or []:
        inner = any(c.startswith(h["path"]) for c in covered)
        if h["path"] not in covered and h["bytes"] >= floor and not inner:
            add("holder", h["path"], h["bytes"], 0.5,
                ["held by every worker process: %.2f GB" % (h["bytes"] / 2 ** 30)])
    b = um.get("breakdown_gb") or {}
    if (b.get("preprocess_transient") or 0) * 2 ** 30 >= floor and um.get("peak_stage") == "preprocess":
        add("M3/M7", "preprocess (temporaries)", b["preprocess_transient"] * 2 ** 30, 0.5,
            ["the worker's peak is set inside preprocess: %.1f GB above what preprocess keeps — copies, "
             "full-width reads or intermediates alive at the same time" % b["preprocess_transient"]])
    for key, h in (um.get("handlers") or {}).items():
        peak = ((h.get("transient_peak_mb") or {}).get("max") or 0) * 2 ** 20
        if peak >= floor:
            add("M7", key, peak, 0.5, ["per-call peak %.0f MB (tracemalloc: Python + numpy allocations)"
                                       % (peak / 2 ** 20)])
    cands.sort(key=lambda c: (-c["priority"], -int(not c["size_known"])))
    for i, c in enumerate(cands, 1):
        c["rank"] = i
        c["minor"] = c["size_known"] and c["bytes"] < floor
    return cands


def cmd_score(args):
    out = out_dir(args)
    p = _read_json(args.profile) if args.profile else accepted_profile(out)
    if p is None:
        print("tl_perf score: no profile.json; run `tl_perf profile` first", file=sys.stderr)
        return EXIT_BLOCKER
    floor = p.get("floor") or _read_json(os.path.join(out, "floor.json")) or {}
    t_inf = floor.get("t_inf_per_sample_mean_seconds")
    t_inf_source = "floor"
    if not t_inf:
        t_inf = (p.get("inference") or {}).get("per_sample_mean_seconds")
        t_inf_source = "profile inference"
    n = sum((p.get("dataset") or {}).get("state_lengths", {}).values())
    nv = args.visualized_samples or n
    workers = startup_workers(out, args.startup_workers)
    static = _read_json(args.static) if args.static else []
    evidence, notes = _evidence(p)
    costs = pipeline_costs(p)

    candidates = []

    def add(block, key, h, count):
        per = h.get("per_sample_mean_seconds") or 0.0
        ev = list(evidence.get(key, []))
        st = [s for s in static or [] if s.get("handler") in (key, h.get("name"))]
        confidence = min(1.0, 0.5 + (0.3 if ev else 0.0) + (0.2 if st else 0.0))
        expected = per * count
        candidates.append({
            "handler": key, "block": block, "kind": h.get("kind"),
            "per_sample_mean_seconds": per,
            "p95_per_call_seconds": (h.get("per_call_seconds") or {}).get("p95"),
            "ratio_to_inference": per / t_inf if t_inf else None,
            "samples_affected": count, "expected_seconds": expected,
            "confidence": confidence, "priority": expected * confidence,
            "evidence": ev, "static_signals": [s.get("code") or s.get("message") for s in st],
        })

    for key, h in ((p.get("generation") or {}).get("handlers") or {}).items():
        add("generation", key, h, n)
    for key, h in ((p.get("metrics") or {}).get("handlers") or {}).items():
        add("metrics" if h.get("kind") == "metric" else "loss", key, h, n)
    for key, h in ((p.get("instances") or {}).get("handlers") or {}).items():
        add("instances", key, h, n)
    for key, h in ((p.get("visualizers") or {}).get("handlers") or {}).items():
        add("visualizers", key, h, nv)
    startup = (p.get("startup") or {}).get("stats") or {}
    if startup.get("n"):
        add("startup", "startup:preprocess", {"kind": "startup", "name": "import + preprocess",
                                              "per_sample_mean_seconds": startup["mean"]}, workers)
    # an import no sample needs is start-up every worker pays for nothing (a lazy import of a
    # package the metrics or visualizers need only moves that cost: a memory candidate, not this)
    um = p.get("user_memory") or {}
    for f in um.get("findings") or []:
        sec = (um.get("import_costs_seconds") or {}).get(f["path"])
        if f["class"] == "M1" and f.get("variant", "unused") == "unused" and sec and \
                f["path"] not in {n for g in um.get("import_groups") or [] for n in g["packages"]}:
            add("startup", "startup:import:%s" % f["path"], {"kind": "startup", "name": "import %s" % f["path"],
                                                             "per_sample_mean_seconds": sec}, workers)
            c = candidates[-1]
            c["evidence"] = [f["detail"], "importing it alone takes %s s per worker process" % sec]
            c["confidence"], c["priority"] = 0.8, c["expected_seconds"] * 0.8
    unused_names = {f["path"] for f in um.get("findings") or []
                    if f["class"] == "M1" and f.get("variant", "unused") == "unused"}
    for g in um.get("import_groups") or []:
        unused_here = sorted(set(g["packages"]) & unused_names)
        if g.get("seconds") and unused_here:
            name = " + ".join(g["packages"])
            lazy = sorted(set(g["packages"]) - unused_names)
            add("startup", "startup:import:%s" % name, {"kind": "startup", "name": "import %s" % name,
                                                         "per_sample_mean_seconds": g["seconds"]}, workers)
            c = candidates[-1]
            c["evidence"] = ["packages that load each other: remove %s%s, in one change" % (
                                 ", ".join(unused_here), "; make lazy %s" % ", ".join(lazy) if lazy else ""),
                             "importing them takes %s s per worker process" % g["seconds"]]
            c["confidence"], c["priority"] = 0.8, c["expected_seconds"] * 0.8
    candidates.sort(key=lambda c: -c["priority"])
    for i, c in enumerate(candidates, 1):
        c["rank"] = i
        c["minor"] = c["ratio_to_inference"] is not None and c["ratio_to_inference"] < args.min_ratio \
            and c["block"] != "startup"

    totals = {"generation": costs["generation"] * n, "inference": costs["inference"] * n
              if costs["inference"] else (t_inf or 0) * n,
              "metrics": costs["metrics"] * n, "instances": costs["instances"] * n,
              "visualizers": costs["visualizers"] * nv,
              "startup": startup.get("mean", 0.0) * workers}
    grand = sum(totals.values()) or 1.0
    code_seconds = (grand - totals["inference"]) or 1.0
    for c in candidates:       # the PICK rule reads this share: the gate judges integration code only
        c["share_of_code"] = c["expected_seconds"] / code_seconds
        # cheap next to a (CPU) inference, but a real share of the code: on a GPU server it counts
        c["minor"] = c["minor"] and c["share_of_code"] < MIN_CODE_SHARE
    budget_gb, budget_source = memory_budget(args.memory_gb)
    triage = memory_triage(p, budget_gb, budget_source, args.memory_symptom, args.red_share,
                           args.amber_share, args.amber_holder_gb, priority=args.priority)
    report = {
        "t_inf_per_sample_mean_seconds": t_inf, "t_inf_source": t_inf_source,
        "samples_total": n, "visualized_samples_assumed": nv, "startup_workers": workers,
        "producer_to_inference_ratio": costs["generation"] / t_inf if t_inf else None,
        "shares": {k: v / grand for k, v in totals.items()},
        "integration_code_seconds": code_seconds,
        "code_shares": {k: v / code_seconds for k, v in totals.items() if k != "inference"},
        "model_seconds": totals["inference"],
        "expected_seconds": totals,
        "notes": notes,
        "candidates": candidates,
        "memory": dict(triage, candidates=memory_candidates(p)),
        "priority": args.priority,
    }
    path = os.path.join(out, "score.json")
    write_json(path, report)
    if args.objective == "memory":
        _print_memory_score(report["memory"], args.top)
        print("  -> %s" % path)
        return EXIT_OK
    if args.priority == "memory":                 # memory first: its candidates lead the listing
        print("tl_perf score: priority memory — the memory loop runs first")
        _print_memory_score(report["memory"], args.top)

    print("tl_perf score (unit: model inference = %s per sample, from %s)" % (
        fmt_ms(t_inf or 0), t_inf_source))
    if report["producer_to_inference_ratio"] is not None:
        print("  sample generation costs %.1fx the model's inference per sample" %
              report["producer_to_inference_ratio"])
    print("  share of expected runtime: %s" % ", ".join(
        "%s %.0f%%" % (k, 100 * v) for k, v in sorted(report["shares"].items(), key=lambda kv: -kv[1])))
    print("  integration code %.1f s (what the runtime gate judges); model inference %.1f s on this "
          "machine (reported apart, not gated)" % (code_seconds, totals["inference"]))
    for note in notes:
        print("  evidence: %s" % note)
    print("  %4s %-11s %-34s %11s %8s %10s %6s %5s" % ("rank", "block", "handler", "mean/sample", "x inf",
                                                       "expected", "% code", "conf"))
    for c in candidates[:args.top]:
        print("  %4d %-11s %-34s %11s %8s %9.1fs %5.0f%% %5.2f%s" % (
            c["rank"], c["block"], c["handler"][:34], fmt_ms(c["per_sample_mean_seconds"]),
            "%.2f" % c["ratio_to_inference"] if c["ratio_to_inference"] is not None else "-",
            c["expected_seconds"], 100 * c["share_of_code"], c["confidence"], "  (minor)" if c["minor"] else ""))
        for e in c["evidence"][:3]:
            print("       - %s" % e)
    _print_memory_score(report["memory"], 5)
    print("  -> %s" % path)
    return EXIT_OK


def _print_memory_score(m, top):
    print("  user-code memory: %s - footprint %s per worker, budget %s (%s)%s" % (
        m["status"], _gb(m["footprint_gb"]), _gb(m["budget_gb"]), m["budget_source"],
        "; ~%.0f workers fit" % m["workers_that_fit"] if m.get("workers_that_fit") else ""))
    for r in m["reasons"]:
        print("    - %s" % r)
    print("    order: %s; memory loop: %s; a memory fix may cost up to +%.0f%% runtime" % (
        m["order"], m["memory_loop"], 100 * m["runtime_tolerance"]))
    if m["candidates"]:
        print("  %4s %-7s %-44s %10s %7s %5s" % ("rank", "class", "target", "size", "share", "conf"))
    for c in m["candidates"][:top]:
        print("  %4d %-7s %-44s %10s %7s %5.2f%s" % (
            c["rank"], c["class"], c["target"][:44],
            _gb(c["bytes"] / 2 ** 30) if c["size_known"] else "?",
            "%.0f%%" % (100 * c["share_of_footprint"]) if c["size_known"] and c["share_of_footprint"] else "-",
            c["confidence"], "  (minor)" if c["minor"] else ""))
        for e in c["evidence"][:2]:
            print("       - %s" % e)


# --------------------------------------------------------------------------- #
# fit
# --------------------------------------------------------------------------- #

def _linear_fit(xs, ys):
    """Least-squares intercept and slope."""
    n = float(len(xs))
    if n < 2:
        return (ys[0] if ys else 0.0), 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var if var else 0.0
    return my - slope * mx, slope


def _instance_rows(integ):
    """Instance-level rows per state (0 when the integration has none)."""
    get = getattr(integ.loader, "get_instances_data", None)
    rows = {}
    for state, enum_state in integ.states.items():
        try:
            with working_dir(integ.root), captured_stdout():
                _sample_to_instances, instance_to_sample = get(enum_state) if get else ({}, {})
            rows[state] = len(instance_to_sample or {})
        except Exception:
            rows[state] = 0
    return rows


def cmd_fit(args):
    """Measured, not modeled: model memory is read from the process while running each
    batch size (ascending, so every step sets a new peak)."""
    import numpy as np
    out = out_dir(args)
    integ = Integration(args.root, args.entry or read_entry_file(args.root))
    try:
        integ.load()
    except Exception as exc:
        print("tl_perf fit: integration failed to load: %r" % (exc,), file=sys.stderr)
        return EXIT_INVALID_INTEGRATION
    if not integ.valid:
        print("tl_perf fit: check_dataset() failed; run preflight", file=sys.stderr)
        return EXIT_INVALID_INTEGRATION
    setup = integ.setup_summary()

    per_sample_bytes = _tensor_bytes(setup["inputs"]) + _tensor_bytes(setup["ground_truths"])
    instances = _instance_rows(integ)
    rows = {s: n + instances.get(s, 0) for s, n in setup["state_lengths"].items()}
    n_total = sum(rows.values())

    rss_before = current_rss_gb()
    try:
        lm = load_model(integ)
    except Exception as exc:
        print("tl_perf fit: model could not be loaded: %r" % (exc,), file=sys.stderr)
        return EXIT_MODEL_LOAD
    specs = model_input_specs(lm)
    pool, _mapping = real_input_pool(integ, specs, 4)
    rng = np.random.default_rng(0)
    run_model(lm, specs, make_batch(specs, 1, pool, rng))   # warm the runtime first
    rss_loaded = max(current_rss_gb() or 0.0, peak_rss_gb() or 0.0)

    floor = _read_json(os.path.join(out, "floor.json")) or {}
    sizes = [lm.fixed_batch_size] if lm.fixed_batch_size else \
        [int(x) for x in args.batch_sizes.split(",") if x.strip()]
    measured = []
    for bs in sorted(sizes):
        try:
            run_model(lm, specs, make_batch(specs, bs, pool, rng))
        except Exception as exc:
            measured.append({"batch_size": bs, "error": repr(exc)[:300]})
            break
        peak = max(current_rss_gb() or 0.0, peak_rss_gb() or 0.0)
        measured.append({"batch_size": bs, "peak_rss_gb": peak,
                         "activation_gb": max(0.0, peak - rss_loaded)})
    ok = [m for m in measured if "error" not in m]
    base, per_sample_act = _linear_fit([m["batch_size"] for m in ok],
                                       [m["activation_gb"] for m in ok])
    per_sample_act = max(per_sample_act, 0.0)

    memory_gb = args.memory_gb or memory_info().get("total_gb") or 0.0
    budget = memory_gb * args.usable_fraction
    candidates = sorted(set(sizes) | {floor.get("recommended_batch_size") or 1})

    def predicted(bs):
        return rss_loaded + max(base, 0.0) + per_sample_act * bs + bs * per_sample_bytes / 2 ** 30

    table = [{"batch_size": bs, "predicted_peak_gb": predicted(bs),
              "fits": predicted(bs) <= budget} for bs in candidates]
    fitting = [t["batch_size"] for t in table if t["fits"]]
    knee = floor.get("recommended_batch_size")
    if not fitting:
        recommended = None
    elif knee:
        recommended = max([b for b in fitting if b <= knee] or [min(fitting)])
    else:
        recommended = max(fitting)

    batch_support = _batch_support(integ, lm, specs, pool)
    # a metric/loss that can't take a batch makes every batch above 1 fail on the platform
    blocked = sorted(k for k, v in batch_support.items()
                     if k != "model" and not v.startswith(("ok", "skipped")))
    after_fix = recommended
    if blocked and recommended:
        recommended = 1
    report = {
        "method": "measured: process memory while running each batch size (not a formula)",
        "per_sample_tensor_bytes": per_sample_bytes,
        "rows_per_state": rows, "instance_rows": instances, "rows_total": n_total,
        "dataset_tensor_gb": n_total * per_sample_bytes / 2 ** 30,
        "grouped": setup["grouped"],
        "model": {"framework": lm.framework, "fixed_batch_size": lm.fixed_batch_size,
                  "process_rss_before_model_gb": rss_before,
                  "process_rss_loaded_gb": rss_loaded,
                  "activation_per_sample_gb": per_sample_act, "activation_base_gb": base},
        "measured": measured,
        "memory_budget_gb": budget, "memory_total_gb": memory_gb,
        "usable_fraction": args.usable_fraction,
        "table": table,
        "floor_recommended_batch_size": knee,
        "recommended_batch_size": recommended,
        "batch_support": batch_support,
        "batch_blocked_by": blocked,
        "recommended_after_batch_fix": after_fix if blocked else None,
    }
    path = os.path.join(out, "fit.json")
    write_json(path, report)

    print("tl_perf fit (%s)" % report["method"])
    print("  rows %s (instances %s) = %d; %.1f KB of input+GT tensors per sample; %.2f GB total" % (
        rows, instances, n_total, per_sample_bytes / 1024.0, report["dataset_tensor_gb"]))
    print("  model resident %.2f GB; +%.1f MB activation per sample in a batch" % (
        rss_loaded, per_sample_act * 1024))
    print("  budget %.1f GB (%.0f%% of %.1f GB)" % (budget, 100 * args.usable_fraction, memory_gb))
    for t in table:
        print("    batch %4d  predicted peak %6.2f GB  %s" % (
            t["batch_size"], t["predicted_peak_gb"], "fits" if t["fits"] else "DOES NOT FIT"))
    for name, status in batch_support.items():
        if status != "ok":
            print("  batch support: %s -> %s" % (name, status))
    if recommended is None:
        print("  NOT PREDICTED TO FIT even at the smallest batch size")
        print("  -> %s (exit %d)" % (path, EXIT_NOT_FIT))
        return EXIT_NOT_FIT
    if blocked:
        print("  recommended batch size 1 until %s accept%s a batch: fix %s (catalog D), then "
              "re-run fit (recommended after the fix: %d%s)" % (
                  ", ".join(blocked), "s" if len(blocked) == 1 else "", "it" if len(blocked) == 1 else "them",
                  after_fix, ", floor knee %d" % knee if knee else ""))
        print("  -> %s (exit %d)" % (path, EXIT_BATCH_UNSUPPORTED))
        return EXIT_BATCH_UNSUPPORTED
    print("  recommended batch size %d%s" % (
        recommended, " (floor knee %d)" % knee if knee else ""))
    print("  -> %s" % path)
    return EXIT_OK


def _has_batch_dim(out, batch):
    """A per-sample result: every array (or the list itself) has `batch` rows."""
    import numpy as np
    if isinstance(out, (list, tuple)) and len(out) == batch:
        return True          # e.g. confusion-matrix elements, one list per sample
    arrays = [v for _f, v in flatten_output(out) if isinstance(v, np.ndarray) and v.ndim >= 1]
    return bool(arrays) and all(a.shape[0] == batch for a in arrays)


def _instance_metric_has_batch_dim(out, batch):
    """An instance metric returns {instance index: 1-D array with one value per sample}. Samples
    without objects give {}, which is still a valid batched result."""
    import numpy as np
    if not isinstance(out, dict):
        return False
    return all(np.asarray(v).ndim >= 1 and len(v) == batch for v in out.values())


def _batch_support(integ, lm, specs, pool):
    """Run every wired metric/loss on a batch of 2 real samples: they must accept a batch."""
    import numpy as np
    model_inputs, handlers = mapping_info()
    downcast = engine_downcast() or (lambda v: v)      # the platform's float16, as in profile
    status = {}
    for state, ids in integ.sample_ids.items():
        if len(ids) < 2:
            continue
        rows = []
        for sid in ids[:2]:
            rows.extend(sample_rows(integ.get_sample(state, sid), sid))
        inputs, gts = _stack(rows, 1), _stack(rows, 2)
        try:
            feed = model_feed_names(specs, model_inputs, rows[0][1])
            preds = run_model(lm, specs, [inputs[n] for n in feed])
        except Exception as exc:
            return {"model": "error: %r" % (exc,)}
        for kind, name, args in handlers:
            if kind not in ("metric", "loss"):
                continue
            key = "%s:%s" % (kind, name)
            try:
                tensors = {arg: downcast(resolve_arg(t, s, inputs, gts, preds)) for arg, (t, s) in args.items()}
                call = _metric_caller(integ.loader, kind, name)
                with working_dir(integ.root), captured_stdout():
                    out = call(name, np.array([r[0] for r in rows]), integ.states[state], tensors)
                check = _instance_metric_has_batch_dim if call == getattr(integ.loader, "run_instance_metric", None) \
                    else _has_batch_dim
                status[key] = "ok" if check(out, 2) else "returns no per-sample batch dimension"
            except Unsupported as exc:
                status[key] = "skipped: %s" % exc
            except Exception as exc:
                status[key] = "error on a batch of 2: %r" % (exc,)
        break
    return status


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

REPORT_REQUIRED = {
    "title": str,
    "optimizations": list,
    "remaining_bottleneck": dict,
    "tensorleap_actions": list,
}
OPTIMIZATION_REQUIRED = ("problem", "change", "evidence", "equivalence")
OPTIMIZATION_KINDS = ("performance", "correctness", "prerequisite", "memory")
CATALOG_CLASSES = tuple("ABCDEFGHIJKLMNOPQRSTUVW") + tuple("M%d" % i for i in range(1, 13)) + ("new",)
MEMORY_STATUSES = ("GREEN", "AMBER", "RED")


def validate_report(doc):
    errors = []
    if not isinstance(doc, dict):
        return ["report.json must be a JSON object"]
    for key, typ in REPORT_REQUIRED.items():
        if key not in doc:
            errors.append("missing required field %r" % key)
        elif not isinstance(doc[key], typ):
            errors.append("%r must be a %s" % (key, typ.__name__))
    for i, opt in enumerate(doc.get("optimizations") or []):
        if not isinstance(opt, dict):
            errors.append("optimizations[%d] must be an object" % i)
            continue
        for key in OPTIMIZATION_REQUIRED:
            if not opt.get(key):
                errors.append("optimizations[%d] missing %r" % (i, key))
        if opt.get("kind") is not None and opt["kind"] not in OPTIMIZATION_KINDS:
            errors.append("optimizations[%d] 'kind' must be one of %s" % (i, ", ".join(OPTIMIZATION_KINDS)))
        if opt.get("catalog") is not None and \
                not all(part in CATALOG_CLASSES for part in str(opt["catalog"]).split("/")):
            errors.append("optimizations[%d] 'catalog' must be a class (A-W, M1-M12, combined "
                          "with '/') or 'new'" % i)
    if doc.get("priority") is not None and doc.get("priority") not in PRIORITIES:
        errors.append("priority must be one of %s" % ", ".join(PRIORITIES))
    mem = doc.get("memory")
    if mem is not None:
        if not isinstance(mem, dict):
            errors.append("'memory' must be an object")
        elif mem.get("status") not in MEMORY_STATUSES:
            errors.append("memory.status must be one of %s" % ", ".join(MEMORY_STATUSES))
    rb = doc.get("remaining_bottleneck")
    if isinstance(rb, dict):
        for key in ("component", "evidence"):
            if not rb.get(key):
                errors.append("remaining_bottleneck missing %r" % key)
    holder = (mem or {}).get("remaining_holder") if isinstance(mem, dict) else None
    for where, d in (("remaining_bottleneck", rb), ("memory.remaining_holder", holder)):
        if isinstance(d, dict) and d.get("owner") is not None and d["owner"] not in OWNERS:
            errors.append("%s.owner must be one of %s" % (where, ", ".join(OWNERS)))
    tr = doc.get("tradeoffs")
    if tr is not None and not isinstance(tr, list):
        errors.append("'tradeoffs' must be a list")
    for i, t in enumerate(tr if isinstance(tr, list) else []):
        if not isinstance(t, dict) or not t.get("change"):
            errors.append("tradeoffs[%d] needs a 'change'" % i)
    for i, act in enumerate(doc.get("tensorleap_actions") or []):
        if not isinstance(act, dict) or not act.get("need"):
            errors.append("tensorleap_actions[%d] needs a 'need'" % i)
    errors += _perf_online().validate_server_validation(doc.get("server_validation"))
    return errors


OWNERS = {"integration": "your integration", "tensorleap": "Tensorleap", "irreducible": "irreducible"}
MIN_COMPONENT_SHARE = 0.01


def _md_table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for r in rows:
        lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |")
    return "\n".join(lines)


def _first_sentence(text, n=110):
    s = re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0].rstrip(".")
    if len(s) <= n:
        return s
    s = s[:n].rsplit(" ", 1)[0]
    if s.count("`") % 2:
        s = s[:s.rindex("`")].rstrip()
    return s + " …"


def _correctness_log(out):
    """Every correctness fix accepted: the current log and those archived by --set-baseline."""
    import glob
    log = []
    for path in sorted(glob.glob(os.path.join(out, "correctness-before-run*.json"))) + \
            [os.path.join(out, "correctness.json")]:
        log += _read_json(path) or []
    return log


def accepted_profile(out):
    """The profile of the last accepted run (compare exit 0), else the baseline's, else the
    latest — never a run compare rejected and `restore` undid."""
    run = (_read_json(os.path.join(out, "accepted.json")) or {}).get("run")
    for d in ([run] if run else []) + [os.path.join(out, "baseline")]:
        p = _read_json(os.path.join(d, "profile.json"))
        if p:
            return p
    return _read_json(os.path.join(out, "profile.json"))


def _report_context(doc, out):
    before = _read_json(os.path.join(out, "baseline", "profile.json"))
    after = accepted_profile(out)
    if after and before and after.get("run") == before.get("run") and after.get("created") == before.get("created"):
        after = None
    return {"preflight": _read_json(os.path.join(out, "preflight.json")) or {},
            "floor": _read_json(os.path.join(out, "floor.json")) or {},
            "fit": _read_json(os.path.join(out, "fit.json")) or {},
            "before": before, "after": after, "visualized": doc.get("visualized_samples"),
            "startup_workers": startup_workers(out),
            "correctness": _correctness_log(out),
            "memory_status": (doc.get("memory") or {}).get("status") or
            (((_read_json(os.path.join(out, "score.json")) or {}).get("memory") or {}).get("status"))}


def _n_samples(p):
    return sum((p.get("dataset") or {}).get("state_lengths", {}).values())


def _ratio(x, unit):
    if not unit or x is None:
        return "-"
    r = x / unit
    return "%.1f×" % r if r < 10 else "{:,.0f}×".format(r)


def _report_header(doc, ctx, priority):
    sv = doc.get("server_validation") or {}
    mode = {"diagnostics": "offline + online diagnostics", "smoke": "offline + server smoke check"}.get(
        sv.get("mode"), "offline only")
    facts = [time.strftime("%Y-%m-%d"), mode]
    cl = (ctx["preflight"].get("code_loader") or {}).get("version")
    if cl:
        facts.append("code-loader %s" % cl)
    if priority == "memory":
        why = doc.get("priority_reason") or "the default: memory wins conflicts with runtime, because a smaller " \
            "footprint usually also makes the run faster"
        rule = "a memory fix could cost up to %.0f%% runtime; a runtime fix was kept only if it did not grow " \
               "memory. Each part leads with memory only when there is memory pressure" % (100 * PRIORITY_MEMORY_TOLERANCE)
    else:
        why = doc.get("priority_reason") or "requested"
        rule = "the memory status decided how much runtime a memory fix could cost"
    return ["_%s_" % " · ".join(facts), "", "**Priority: %s first** — %s. In conflicts, %s." % (priority, why, rule), ""]


def _offline_facts(doc, ctx, priority, lead):
    before, after, vis = ctx["before"], ctx["after"], ctx["visualized"]
    w = ctx.get("startup_workers") or DEFAULT_STARTUP_WORKERS
    runtime = memory = None
    if before:
        bt = expected_total(before, pipeline_costs(before), vis, w)
        n = _n_samples(before)
        scope = "for %s samples%s, on this machine" % ("{:,}".format(n), ", %s visualized" % "{:,}".format(vis) if vis else "")
        bcode = code_total(before, pipeline_costs(before), vis, w)
        if after:
            at = expected_total(after, pipeline_costs(after), vis, w)
            acode = code_total(after, pipeline_costs(after), vis, w)
            runtime = ("**Integration code time:** %.0f s → %.0f s (%+.0f%%) %s; with the model's inference, "
                       "%.0f s → %.0f s." % (bcode, acode, 100 * (acode - bcode) / bcode if bcode else 0, scope, bt, at))
        else:
            runtime = ("**Integration code time:** %.0f s %s (no accepted change after the baseline); with the "
                       "model's inference, %.0f s." % (bcode, scope, bt))
    ub = (before or {}).get("user_memory") or {}
    ua = (after or {}).get("user_memory") or {}
    status = ctx["memory_status"]
    if ub.get("footprint_gb") is not None:
        memory = "**Memory per worker process:** %s%s%s." % (
            _gb(ub["footprint_gb"]), " → %s" % _gb(ua["footprint_gb"]) if ua.get("footprint_gb") is not None else "",
            " (status %s)" % status if status else "")
    elif status:
        memory = "**Memory status:** %s." % status
    facts = [memory, runtime] if lead else [runtime, memory]
    if lead:
        why = [r.split(": ", 1)[-1] for r in (doc.get("memory") or {}).get("reasons") or [] if r.startswith(status)]
        facts.insert(0, "**Memory leads this part:** memory status %s%s." % (status, " — %s" % why[0] if why else ""))
    elif priority == "memory" and status == "GREEN":
        facts.insert(0, "**No memory pressure** (memory status GREEN), so time leads this part.")
    floor = ctx["floor"].get("t_inf_per_sample_mean_seconds")
    if floor:
        facts.append("**Model inference floor:** %s per sample." % fmt_ms(floor))
    opts = doc["optimizations"]
    kinds = {}
    for o in opts:
        kinds[o.get("kind") or "performance"] = kinds.get(o.get("kind") or "performance", 0) + 1
    facts.append("**Changes kept:** %d%s." % (len(opts), " (%s)" % ", ".join("%d %s" % (v, k) for k, v in sorted(kinds.items()))
                                               if kinds else ""))
    return ["- %s" % f for f in facts if f]


def _time_section(doc, ctx):
    before, after, vis = ctx["before"], ctx["after"], ctx["visualized"]
    cur = after or before
    if not cur:
        return []
    bc = pipeline_costs(before) if before else None
    ac = pipeline_costs(after) if after else None
    cc = ac or bc
    n = _n_samples(cur)
    nv = vis or n
    counts = {"generation": n, "inference": n, "metrics": n, "visualizers": nv}
    w = ctx.get("startup_workers") or DEFAULT_STARTUP_WORKERS
    total = expected_total(cur, cc, vis, w)
    unit = ctx["floor"].get("t_inf_per_sample_mean_seconds") or cc["inference"]
    rows = []
    for block in ("generation", "inference", "metrics", "visualizers"):
        rows.append([block, fmt_ms(bc[block]) if bc else "-", fmt_ms(ac[block]) if ac else "-",
                     _pct_share(cc[block] * counts[block], total), _ratio(cc[block], unit)])
    su = startup_seconds(cur)
    rows.append(["start-up (per worker, × %d workers)" % w, "%.1f s" % startup_seconds(before) if before else "-",
                 "%.1f s" % startup_seconds(after) if after else "-", _pct_share(su * w, total), "-"])
    rows.append(["**integration code** (all but inference: what the runtime gate judges)",
                 "%.0f s" % code_total(before, bc, vis, w) if before else "-",
                 "%.0f s" % code_total(after, ac, vis, w) if after else "-",
                 _pct_share(code_total(cur, cc, vis, w), total), ""])
    rows.append(["**expected total**", "%.0f s" % expected_total(before, bc, vis, w) if before else "-",
                 "%.0f s" % expected_total(after, ac, vis, w) if after else "-", "100%", ""])
    return ["### Where the time goes", "",
            _md_table(["block", "before (per sample)", "after (per sample)", "share of the total%s" % (" (after)" if after else ""),
                       "× model floor"], rows), "",
            "Expected total = %s samples × (generation + inference + metrics) + %s visualized samples × visualizers "
            "+ start-up × %d workers, from mean costs on this machine; P50–P99 per component are in Appendix 1." % (
                "{:,}".format(n), "{:,}".format(nv), w), ""]


def _pct_share(x, total):
    return "%.0f%%" % (100 * x / total) if total and x is not None else "-"


def _memory_section(mem, before, after):
    """The user-code memory section: triage from report.json, the footprint table from the
    baseline and latest profiles (never typed by hand)."""
    ub = (before or {}).get("user_memory") or {}
    ua = (after or {}).get("user_memory") or {}
    if not mem and not ub:
        return []
    lines = ["### Where the memory goes (user code, one worker process)", ""]
    if mem:
        lines.append("- Status: **%s**" % mem["status"])
        for r in mem.get("reasons") or []:
            lines.append("  - %s" % r)
    if ub:
        def row(label, get):
            b, a = get(ub), get(ua) if ua else None
            return [label, _gb(b) if b is not None else "-", _gb(a) if a is not None else "-"]
        bd = lambda u, k: (u.get("breakdown_gb") or {}).get(k)
        rows = [row("footprint (peak)", lambda u: u.get("footprint_gb")),
                row("held: imports", lambda u: bd(u, "import")),
                row("held: preprocess result", lambda u: bd(u, "preprocess")),
                row("preprocess peak above what it keeps", lambda u: bd(u, "preprocess_transient")),
                row("held: caches and growth over the samples", lambda u: bd(u, "samples")),
                row("unattributed (allocator / native)", lambda u: u.get("unattributed_gb"))]
        lines += ["", _md_table(["", "before", "after"], rows), ""]
        stage_b, stage_a = ub.get("peak_stage"), (ua or {}).get("peak_stage")
        if stage_b:
            lines.append("- The peak is set during: %s%s." % (
                stage_b, " → %s" % stage_a if stage_a and stage_a != stage_b else ""))
    if (mem or {}).get("notes"):
        lines.append("- %s" % mem["notes"])
    lines.append("")
    return lines


def report_priority(doc, out):
    """runtime or memory: report.json's `priority`, else the one `score` ran with."""
    return doc.get("priority") or (_read_json(os.path.join(out, "score.json")) or {}).get("priority") or "memory"


def _opt_title(o):
    return o.get("title") or _first_sentence(o["problem"])


def _opt_type(o):
    return " · ".join(t for t in (o.get("kind"), ("catalog %s" % o["catalog"]) if o.get("catalog") else None) if t) or "-"


def _opt_runtime(o):
    if o.get("gain"):
        return o["gain"]
    if o.get("before") or o.get("after"):
        return "%s → %s" % (o.get("before", "?"), o.get("after", "?"))
    return "-"


def _opt_outputs(o):
    e = o["equivalence"].strip()
    return "bit-identical" if e.lower().startswith("bit-identical") else _first_sentence(e.split(":")[0], 60)


def _changes_section(doc):
    opts = doc["optimizations"]
    L = ["### What we changed", ""]
    if not opts:
        return L + ["_No change was kept._", ""]
    rows = [[i, _opt_title(o), _opt_type(o), _opt_runtime(o), o.get("memory") or "-", _opt_outputs(o),
             "`%s`" % o["commit"] if o.get("commit") else "-"] for i, o in enumerate(opts, 1)]
    return L + [_md_table(["#", "change", "type", "runtime", "memory", "outputs", "commit"], rows), "",
                "The problem, evidence, equivalence check and trade-offs of each change are in Appendix 1.", ""]


def _tradeoffs_section(doc, priority):
    tr = doc.get("tradeoffs") or []
    if not tr and priority != "memory":
        return []
    L = ["### Trade-offs taken", ""]
    if not tr:
        return L + ["_None recorded: no kept change cost runtime to save memory, and no runtime change was rejected "
                    "for growing memory._", ""]
    return L + ["Where memory and runtime pulled in different directions, and what was decided.", "",
                _md_table(["change", "memory", "runtime", "decision"],
                          [[t.get("change", ""), t.get("memory", "-"), t.get("runtime", "-"), t.get("decision", "-")]
                           for t in tr]), ""]


def _remaining_section(doc, lead):
    rb = doc["remaining_bottleneck"]
    rh = (doc.get("memory") or {}).get("remaining_holder")
    runtime = {"title": rb["component"], "share": rb.get("share"), "owner": rb.get("owner"),
               "evidence": rb["evidence"], "why": rb.get("explanation")}
    memory = {"title": "memory: %s" % rh.get("target", "?"), "share": rh.get("share"), "owner": rh.get("owner"),
              "evidence": rh.get("evidence"), "why": rh.get("explanation")} if rh else None
    cards = [c for c in ([memory, runtime] if lead else [runtime, memory]) if c]
    L = ["### Remaining bottlenecks, ranked", ""]
    for i, c in enumerate(cards, 1):
        L += ["**%d. %s**%s%s" % (i, c["title"], " — %s" % c["share"] if c.get("share") else "",
                                  " · owner: %s" % OWNERS[c["owner"]] if c.get("owner") in OWNERS else ""), ""]
        if c.get("evidence"):
            L.append("- Evidence: %s" % c["evidence"])
        if c.get("why"):
            L.append("- Why: %s" % c["why"])
        L.append("")
    issues = doc.get("remaining_integration_issues") or []
    if issues:
        L += ["Also in your integration:", ""] + ["- %s" % x for x in issues] + [""]
    acts = doc["tensorleap_actions"]
    if acts:
        L += ["For Tensorleap:", ""]
        L += ["- **%s**%s%s" % (a["need"], " — evidence: %s" % a["evidence"] if a.get("evidence") else "",
                                " — impact: %s" % a["impact"] if a.get("impact") else "") for a in acts] + [""]
    return L


def _server_check(sv):
    if not sv:
        return []
    if sv.get("mode") == "diagnostics":
        return ["### Server check", "", "The approved online diagnostics run is reported in Part 2.", ""]
    facts = [x for x in ("job `%s`" % sv["job"] if sv.get("job") else None, sv.get("duration")) if x]
    return ["### Server check", "",
            "A small smoke run on the Tensorleap server, to confirm the changed integration runs there: **%s**%s.%s" % (
                sv.get("status", "unknown"), " (%s)" % ", ".join(facts) if facts else "",
                " %s" % sv["notes"] if sv.get("notes") else ""), ""]


def _component_rows(src):
    blocks = []
    for block in ("generation", "metrics", "visualizers"):
        rows = []
        hs = list(((src.get(block) or {}).get("handlers") or {}).values())
        total = sum(h.get("per_sample_mean_seconds") or 0 for h in hs)
        small = []
        for h in sorted(hs, key=lambda h: -(h.get("per_sample_mean_seconds") or 0)):
            mean = h.get("per_sample_mean_seconds") or 0
            if total and mean < MIN_COMPONENT_SHARE * total:
                small.append(mean)
                continue
            pc = h.get("per_call_seconds") or {}
            rows.append((mean, [block, "`%s`" % h["name"], fmt_ms(mean), fmt_ms(pc.get("p50", 0)),
                                fmt_ms(pc["p90"]) if "p90" in pc else "-",
                                fmt_ms(pc.get("p95", 0)), fmt_ms(pc.get("p99", 0))]))
        rows.sort(key=lambda r: -r[0])
        if small:
            rows.append((sum(small), [block, "other (%d, each under %.0f%% of the block)" % (len(small), 100 * MIN_COMPONENT_SHARE),
                                      fmt_ms(sum(small)), "-", "-", "-", "-"]))
        blocks.append((total, [r for _, r in rows]))
    return [r for _, rows in sorted(blocks, key=lambda b: -b[0]) for r in rows]


def _environment_rows(doc, ctx):
    env = dict(doc.get("environment") or {})
    pre = ctx["preflight"]
    if pre:
        env.setdefault("platform", pre.get("platform"))
        env.setdefault("cpu cores", (pre.get("cpu") or {}).get("logical_cores"))
        env.setdefault("RAM (GB)", "%.1f" % ((pre.get("memory") or {}).get("total_gb") or 0))
        env.setdefault("code-loader", (pre.get("code_loader") or {}).get("version"))
        if pre.get("model"):
            env.setdefault("model", "%s on %s" % (pre["model"]["framework"], pre["model"]["device"]["label"]))
    floor, fit = ctx["floor"], ctx["fit"]
    if floor:
        env.setdefault("model inference floor", "%s per sample (mean, batch %s, %s on %s)" % (
            fmt_ms(floor["t_inf_per_sample_mean_seconds"]), floor["recommended_batch_size"], floor["framework"],
            floor["device"]["label"]))
    if fit:
        env.setdefault("recommended batch size", "%s (model resident %.2f GB, +%.1f MB per sample in a batch)" % (
            fit.get("recommended_batch_size"), fit["model"]["process_rss_loaded_gb"],
            1024 * fit["model"]["activation_per_sample_gb"]))
        for k, v in (fit.get("batch_support") or {}).items():
            if v != "ok":
                env.setdefault("batch support: %s" % k, v)
    return sorted(env.items())


def _appendix1(doc, ctx):
    L = ["### Appendix 1 — offline details", ""]
    env = _environment_rows(doc, ctx)
    L += ["**Environment**", "", _md_table(["", ""], env) if env else "_not recorded_", ""]
    src = ctx["after"] or ctx["before"]
    if src:
        L += ["**Component timings** (%s; per sample, and per call for the percentiles)" % ("after the changes" if ctx["after"] else "baseline"), "",
              _md_table(["block", "component", "mean/sample", "P50/call", "P90/call", "P95/call", "P99/call"],
                        _component_rows(src)), ""]
    opts = doc["optimizations"]
    if opts:
        L += ["**Each change in detail**", ""]
    for i, o in enumerate(opts, 1):
        L += ["%d. **%s**" % (i, _opt_title(o)), "",
              "- **Problem:** %s" % o["problem"],
              "- **Type:** %s" % _opt_type(o),
              "- **Change:** %s" % o["change"],
              "- **Evidence:** %s" % o["evidence"],
              "- **Equivalence:** %s" % o["equivalence"]]
        if o.get("before") or o.get("after") or o.get("gain"):
            L.append("- **Runtime:** %s" % _opt_runtime(o) if not (o.get("before") or o.get("after")) else
                     "- **Runtime:** %s → %s%s" % (o.get("before", "?"), o.get("after", "?"),
                                                   " (%s)" % o["gain"] if o.get("gain") else ""))
        if o.get("memory"):
            L.append("- **Memory:** %s" % o["memory"])
        if o.get("side_effects"):
            L.append("- **Trade-offs:** %s" % o["side_effects"])
        if o.get("commit"):
            L.append("- **Commit:** `%s`" % o["commit"])
        L.append("")
    return L


def _model_time_line(ctx):
    """The model's own time, apart from the integration code the lossless loop judged."""
    cur = ctx["after"] or ctx["before"]
    if not cur:
        return None
    costs = pipeline_costs(cur)
    if not costs["inference"]:
        return None
    total = expected_total(cur, costs, ctx["visualized"], ctx.get("startup_workers") or DEFAULT_STARTUP_WORKERS)
    dev = ((ctx["floor"].get("device") or {}).get("label")) or "this machine"
    return ("**Model inference:** %s per sample on %s, %.0f s of the expected %.0f s. Lossless fixes don't change "
            "the model, so this time is not in the runtime gate; on the server the model runs in its own "
            "evaluation pod (usually a GPU). Reducing it means a change to the model or how it runs — batch "
            "size, precision, export, hardware — listed below when any were found." % (
                fmt_ms(costs["inference"]), dev, model_total(cur, costs), total))


_VERDICT_WORDS = {0: "accepted", 8: "outputs changed", 9: "no gain", 10: "memory grew", 12: "slower"}


def _correctness_section(ctx):
    """Every change accepted with `compare --correctness-fix`, with what compare would have said
    without it. A person checks those that changed outputs — compare could not prove them right."""
    fixes = ctx.get("correctness") or []
    if not fixes:
        return []
    changed = any(c.get("outputs_changed") for c in fixes)
    rows = []
    for c in fixes:
        v = c.get("verdict_without_it")
        verdict = "%s (exit %s)" % (_VERDICT_WORDS.get(v, "exit"), v) if v is not None else "-"
        if c.get("accepted_regression"):
            verdict += "; accepted cost: %s" % c["accepted_regression"]
        rows.append(["`%s`" % os.path.basename(os.path.normpath(c["run"])), c.get("reason", ""), verdict,
                     ", ".join(c.get("changed_fields") or []) or "none"])
    title = "### Correctness fixes" + (" — please check those that changed outputs" if changed else "")
    return [title, "",
            "Kept because they fix a bug, not because they are faster. Those that changed outputs differ "
            "from the original code's: check them before you merge.", "",
            _md_table(["run", "why", "verdict without it", "outputs that changed"], rows), ""]


def _part1(doc, ctx, priority):
    L = ["## Part 1 — Offline: your integration's code", "", "### Summary", ""]
    if doc.get("summary"):
        L += [doc["summary"], ""]
    lead = priority == "memory" and ctx["memory_status"] in ("AMBER", "RED")
    L += _offline_facts(doc, ctx, priority, lead) + [""]
    mem = _memory_section(doc.get("memory"), ctx["before"], ctx["after"])
    tim = _time_section(doc, ctx)
    L += (mem + tim) if lead else (tim + mem)
    L += _changes_section(doc) + _tradeoffs_section(doc, priority) + _remaining_section(doc, lead)
    L += _correctness_section(ctx)
    model = _model_time_line(ctx)
    if doc.get("lossy_options") or model:
        L += ["### Decisions for you", ""]
        if model:
            L += [model, ""]
        if doc.get("lossy_options"):
            L += ["Options that would change outputs; none is applied without your consent.", "",
                  _md_table(["option", "expected gain", "what changes", "decision"],
                            [[o.get("option", ""), o.get("gain", ""), o.get("cost", ""), o.get("decision", "pending")]
                             for o in doc["lossy_options"]]), ""]
    L += _server_check(doc.get("server_validation"))
    if doc.get("coverage_caveats"):
        L += ["### Not verified", ""] + ["- %s" % x for x in doc["coverage_caveats"]] + [""]
    return L + _appendix1(doc, ctx)


def render_report(doc, out):
    priority = report_priority(doc, out)
    ctx = _report_context(doc, out)
    lines = ["# %s" % doc["title"], ""] + _report_header(doc, ctx, priority)
    lines += _part1(doc, ctx, priority)
    lines += _perf_online().render_online_part(doc, out, priority)
    lines += [_report_html().run_files_line(out), ""]
    return "\n".join(lines).rstrip() + "\n"


def cmd_report(args):
    out = out_dir(args)
    if _cap_left(_perf_code(), args.root, out, "report"):
        return EXIT_BLOCKER
    src = args.input or os.path.join(out, "report.json")
    try:
        doc = _read_json(src)
    except ValueError as exc:
        print("tl_perf report: %s is not valid JSON: %s" % (src, exc), file=sys.stderr)
        return EXIT_BAD_REPORT
    if doc is None:
        print("tl_perf report: %s not found" % src, file=sys.stderr)
        return EXIT_BAD_REPORT
    if args.visualized_samples:
        doc["visualized_samples"] = args.visualized_samples
    errors = validate_report(doc) + _perf_online().validate_online(doc, out)
    if errors:
        print("tl_perf report: invalid report.json:", file=sys.stderr)
        for e in errors:
            print("  - %s" % e, file=sys.stderr)
        return EXIT_BAD_REPORT
    if args.visualized_samples:
        write_json(src, doc)          # the assumption travels with the report
    md = render_report(doc, out)
    html_mod = _report_html()
    path = os.path.join(out, "report.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(md)
    # the published form: one self-contained page, ready to mail or post
    title = next((l[2:].strip() for l in md.splitlines() if l.startswith("# ")), "Runtime optimization")
    page = html_mod.write_html(md, out, title, "Tensorleap runtime-optimization report, %s" % time.strftime("%Y-%m-%d"))
    print("tl_perf report -> %s\ntl_perf report -> %s" % (path, page))
    return EXIT_OK


def _report_html():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import report_html
    return report_html


# --------------------------------------------------------------------------- #
# online diagnostics (perf_online.py)
# --------------------------------------------------------------------------- #

def _perf_online():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import perf_online
    return perf_online


def cmd_online(args):
    return _perf_online().run(args, out_dir(args), sys.modules[__name__])


# --------------------------------------------------------------------------- #
# code history (perf_code.py)
# --------------------------------------------------------------------------- #

def _perf_code():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import perf_code
    return perf_code


def _cap_left(code_mod, root, out, command):
    caps = code_mod.cap_markers(root, out)
    if caps:
        print("tl_perf %s: a validation cap is still in the code (%s); run `tl_perf restore` first"
              % (command, ", ".join(caps)), file=sys.stderr)
    return bool(caps)


def cmd_stopped(args):
    """Record that the run stopped before Phase 7 (one skill_run analytics event)."""
    if not _ANALYTICS_OFF:
        os.environ.pop("TL_DISABLE_ANALYTICS", None)
        skill_run("tensorleap-runtime-optimization", "failed", outcome=args.outcome)
    print("tl_perf stopped: recorded (%s)" % args.outcome)
    return EXIT_OK


def cmd_restore(args):
    res = _perf_code().restore(args.root, out_dir(args))
    if res is None:
        print("tl_perf restore: no saved code to return to; run `tl_perf profile` first", file=sys.stderr)
        return EXIT_BLOCKER
    print("tl_perf restore: code back to %s (%d file(s) restored, %d new file(s) moved aside)"
          % (res["run"], len(res["restored"]), len(res["moved_aside"])))
    for rel in res["restored"]:
        print("  restored: %s" % rel)
    for rel in res["moved_aside"]:
        print("  moved aside: %s -> %s" % (rel, res["aside_dir"]))
    return EXIT_OK


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser():
    parser = argparse.ArgumentParser(prog="tl_perf", description=__doc__.splitlines()[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=".", help="integration root (default: .)")
    common.add_argument("--entry", default=None, help="entry file (default: leap.yaml entryFile)")
    common.add_argument("--out", default=DEFAULT_OUT, help="output dir, relative to --root")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("preflight", parents=[common],
                       help="environment, devices, code-loader features, integration + model load")
    p.add_argument("--no-model", action="store_true", help="skip loading the model")
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("floor", parents=[common],
                       help="standalone model inference time (percentiles, batch-size sweep)")
    p.add_argument("--batch-sizes", default=DEFAULT_BATCH_SIZES)
    p.add_argument("--warmup", type=int, default=3)
    p.add_argument("--min-iters", type=int, default=20)
    p.add_argument("--max-iters", type=int, default=500)
    p.add_argument("--min-seconds", type=float, default=3.0)
    p.add_argument("--pool", type=int, default=8, help="real samples to cycle through")
    p.add_argument("--knee-gain", type=float, default=0.10,
                   help="recommend the smallest batch from which no larger one adds this "
                        "fraction of P50 throughput or more per doubling")
    p.set_defaults(func=cmd_floor)

    p = sub.add_parser("profile", parents=[common],
                       help="every integration component, run the way Tensorleap runs it")
    p.add_argument("--samples", type=int, default=200, help="samples per state")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--batch-size", type=int, default=None,
                   help="metric/loss batch (default: floor's recommendation, else 8)")
    p.add_argument("--vis-samples", type=int, default=50, help="samples to run visualizers on")
    p.add_argument("--diagnose-samples", type=int, default=30)
    p.add_argument("--snapshot-samples", type=int, default=16, help="snapshot samples per state")
    p.add_argument("--max-seconds", type=float, default=None,
                   help="stop generating after this long (per worker)")
    p.add_argument("--worker-timeout", type=float, default=3600)
    p.add_argument("--no-what-if", action="store_true", help="skip the sorted-order what-if")
    p.add_argument("--memory-samples", type=int, default=100,
                   help="samples per state for the user-code memory pass")
    p.add_argument("--no-memory", action="store_true", help="skip the user-code memory pass")
    p.add_argument("--no-import-costs", action="store_true",
                   help="don't measure the RSS cost of unused imports (one fresh interpreter each)")
    p.add_argument("--set-baseline", action="store_true",
                   help="make this run the equivalence baseline (automatic for the first run)")
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser("score", parents=[common], help="rank optimization candidates from a profile")
    p.add_argument("--profile", default=None,
                   help="profile.json (default: the last accepted run, else the baseline)")
    p.add_argument("--static", default=None,
                   help="JSON list of static-read findings: [{handler, code, message}]")
    p.add_argument("--visualized-samples", type=int, default=None,
                   help="how many samples get visualized (default: all)")
    p.add_argument("--startup-workers", type=positive_int, default=None,
                   help="worker processes that each pay startup (import + preprocess) in the expected total "
                        "(default: the count the latest score or compare used, else 4)")
    p.add_argument("--min-ratio", type=float, default=0.05,
                   help="below this cost ratio to inference a candidate is marked minor")
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--objective", choices=("runtime", "memory"), default="runtime",
                   help="which candidate list to rank first (memory triage is always computed)")
    p.add_argument("--memory-gb", type=float, default=None,
                   help="memory the integration's workers share (default: local server's, else this machine's RAM)")
    p.add_argument("--priority", choices=PRIORITIES, default="memory",
                   help="what wins a conflict: memory (default: memory loop first, a memory fix may cost up to "
                        "15%% runtime, a runtime fix may not grow memory) or runtime (the memory triage decides)")
    p.add_argument("--memory-symptom", choices=("none", "high", "oom"), default="none",
                   help="what the user reports: high memory use (AMBER) or out-of-memory failures (RED)")
    p.add_argument("--red-share", type=float, default=0.5, help="footprint share of the budget that is RED")
    p.add_argument("--amber-share", type=float, default=0.25, help="footprint share of the budget that is AMBER")
    p.add_argument("--amber-holder-gb", type=float, default=1.0,
                   help="one structure held per worker at least this big is AMBER")
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("compare", parents=[common],
                       help="equivalence + timing/memory delta against the baseline")
    p.add_argument("--baseline", default=None, help="baseline dir (default: <out>/baseline)")
    p.add_argument("--run", default=None, help="run dir (default: latest run)")
    p.add_argument("--reference", default=None,
                   help="run to measure the gain against (default: last accepted run, else baseline)")
    p.add_argument("--no-accept", action="store_true",
                   help="don't make this run the new reference on exit 0")
    p.add_argument("--rtol", type=float, default=0.0, help="declared relative tolerance")
    p.add_argument("--atol", type=float, default=0.0, help="declared absolute tolerance")
    p.add_argument("--min-gain", type=float, default=0.05,
                   help="minimum expected-runtime gain to count (run-to-run noise is ~3%%)")
    p.add_argument("--objective", choices=("runtime", "memory"), default="runtime",
                   help="runtime: faster, memory not worse; memory: smaller user-code footprint, runtime "
                        "within the triage tolerance")
    p.add_argument("--max-mem-increase", type=float, default=None,
                   help="runtime objective: allowed footprint growth (default 10%%; 5%% when memory is AMBER/RED)")
    p.add_argument("--min-memory-gain", type=float, default=0.05,
                   help="memory objective: minimum footprint drop (and at least 64 MB)")
    p.add_argument("--runtime-tolerance", type=float, default=None,
                   help="memory objective: allowed runtime increase (default from score's triage)")
    p.add_argument("--visualized-samples", type=int, default=None)
    p.add_argument("--startup-workers", type=positive_int, default=None,
                   help="worker processes that each pay startup (import + preprocess) in the expected total "
                        "(default: the count the latest score or compare used, else 4)")
    p.add_argument("--correctness-fix", default=None, metavar="REASON",
                   help="keep this change as a correctness fix whatever the verdict (no gain, changed "
                        "outputs): records the reason; output changes are listed in the report")
    p.add_argument("--fields", default=None, metavar="HANDLERS",
                   help="with --correctness-fix: the outputs the fix is meant to change (handler names or "
                        "snapshot fields, comma-separated); required when outputs change")
    p.add_argument("--accept-regression", action="store_true",
                   help="with --correctness-fix: accept the fix although the code got slower or its memory "
                        "grew beyond the gate (its unavoidable cost; say so in the reason)")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("restore", parents=[common],
                       help="put the code back to the last accepted run (the baseline before any)")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("fit", parents=[common],
                       help="per-sample size and measured memory headroom per batch size")
    p.add_argument("--batch-sizes", default=DEFAULT_BATCH_SIZES)
    p.add_argument("--memory-gb", type=float, default=None,
                   help="memory of the machine that will run the model (default: this one's)")
    p.add_argument("--usable-fraction", type=float, default=0.8)
    p.set_defaults(func=cmd_fit)

    p = sub.add_parser("report", parents=[common], help="render report.json into report.md")
    p.add_argument("--input", default=None, help="report.json (default: <out>/report.json)")
    p.add_argument("--visualized-samples", type=int, default=None,
                   help="samples the evaluation visualizes (default: report.json's visualized_samples, "
                        "else all); use the value given to score and compare")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("stopped", parents=[common],
                       help="record that the run stopped before the report (analytics)")
    p.add_argument("--outcome", required=True, help="short snake_case reason, e.g. integration_invalid")
    p.set_defaults(func=cmd_stopped)

    _perf_online().add_parser(sub, common, DEFAULT_OUT).set_defaults(func=cmd_online)

    p = sub.add_parser("_worker")  # internal: one measurement pass in a fresh process
    p.add_argument("task", choices=sorted(WORKERS))
    p.add_argument("--plan", required=True)
    p.add_argument("--result", required=True)
    p.set_defaults(func=cmd_worker, root=".")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_BLOCKER
    args.root = os.path.abspath(args.root)
    if args.func is not cmd_worker:
        ensure_out(out_dir(args))
    code = args.func(args)
    stage = {cmd_preflight: "started", cmd_report: "finished"}.get(args.func)
    if stage and not _ANALYTICS_OFF and args.out == DEFAULT_OUT:
        os.environ.pop("TL_DISABLE_ANALYTICS", None)  # measurement is over; the user did not opt out
        skill_run("tensorleap-runtime-optimization", stage, exit_code=code)
    return code


if __name__ == "__main__":
    exit_code = main()
    # code-loader prints its integration-test status/warning table from an atexit hook;
    # it is about authoring, not runtime, so keep it out of our output.
    sys.stdout.flush()
    sys.stdout = open(os.devnull, "w")
    sys.exit(exit_code)
