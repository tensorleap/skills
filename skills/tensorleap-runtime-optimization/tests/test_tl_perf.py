"""Tests for scripts/tl_perf.py.

Run from the skill directory, in a Python environment that has code-loader, onnxruntime,
onnx and numpy:

    python -m unittest discover -s tests -v

CLI tests run tl_perf in a subprocess: code-loader keeps process-global state.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
TL_PERF = os.path.join(SCRIPTS, "tl_perf.py")
SYNTH = os.path.join(HERE, "synthetic_integration")

sys.path.insert(0, SCRIPTS)
import tl_perf  # noqa: E402


def build_model(path):
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    rng = np.random.default_rng(0)
    weights = numpy_helper.from_array(rng.standard_normal((8, 4)).astype(np.float32), "W")
    graph = helper.make_graph(
        [helper.make_node("MatMul", ["x", "W"], ["logits"]),
         helper.make_node("Softmax", ["logits"], ["y"], axis=1)],
        "synthetic",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, ["batch", 8])],
        [helper.make_tensor_value_info("y", TensorProto.FLOAT, ["batch", 4])],
        initializer=[weights])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    onnx.save(model, path)


class SyntheticEnv:
    """Temp data + model for the synthetic integration, and a tl_perf runner."""

    def __init__(self, n=16):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.tmp.name, "data")
        self.out = os.path.join(self.tmp.name, "out")
        os.makedirs(self.data)
        rng = np.random.default_rng(1)
        for split in ("train", "val"):
            for i in range(n):
                np.save(os.path.join(self.data, "%s_%d.npy" % (split, i)),
                        rng.random(8).astype(np.float32))
        self.model = os.path.join(self.tmp.name, "model.onnx")
        build_model(self.model)
        self.env = dict(os.environ, SYNTH_DATA_DIR=self.data, SYNTH_MODEL_PATH=self.model,
                        SYNTH_N=str(n))

    def run(self, *args, **env):
        full_env = dict(self.env, **env)
        proc = subprocess.run([sys.executable, TL_PERF] + list(args) + ["--root", SYNTH, "--out", self.out],
                              env=full_env, capture_output=True, text=True, timeout=300)
        return proc

    def result(self, name):
        with open(os.path.join(self.out, name)) as fh:
            return json.load(fh)

    def close(self):
        self.tmp.cleanup()


class PreflightCliTest(unittest.TestCase):
    def setUp(self):
        self.synth = SyntheticEnv()

    def tearDown(self):
        self.synth.close()

    def test_valid_integration_exits_0(self):
        proc = self.synth.run("preflight")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = self.synth.result("preflight.json")
        self.assertTrue(report["integration"]["valid"])
        self.assertEqual(report["integration"]["setup"]["state_lengths"],
                         {"training": 16, "validation": 16})
        self.assertEqual(report["model"]["framework"], "onnxruntime")
        self.assertEqual(report["model"]["device"]["label"], "CPU")
        self.assertIn("grouped_preprocess", report["code_loader"]["features"])

    def test_broken_integration_exits_3(self):
        proc = self.synth.run("preflight", SYNTH_BREAK="1")
        self.assertEqual(proc.returncode, tl_perf.EXIT_INVALID_INTEGRATION, proc.stdout + proc.stderr)
        self.assertFalse(self.synth.result("preflight.json")["integration"]["valid"])


class FloorCliTest(unittest.TestCase):
    def setUp(self):
        self.synth = SyntheticEnv()

    def tearDown(self):
        self.synth.close()

    def test_floor_measures_and_recommends(self):
        proc = self.synth.run("floor", "--batch-sizes", "1,2,4", "--warmup", "1",
                              "--min-iters", "5", "--min-seconds", "0")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        floor = self.synth.result("floor.json")
        self.assertEqual(floor["input_source"], "dataset")
        self.assertEqual(floor["input_mapping"], {"x": "x"})
        self.assertIn(floor["recommended_batch_size"], (1, 2, 4))
        self.assertGreater(floor["t_inf_per_sample_mean_seconds"], 0)
        for entry in floor["sweep"]:
            self.assertGreaterEqual(entry["batch_seconds"]["n"], 5)
            self.assertLessEqual(entry["batch_seconds"]["p50"], entry["batch_seconds"]["p99"])

    def test_missing_model_exits_6(self):
        proc = self.synth.run("floor", SYNTH_MODEL_PATH="/nonexistent/model.onnx")
        self.assertEqual(proc.returncode, tl_perf.EXIT_MODEL_LOAD, proc.stdout + proc.stderr)


class PreflightExitCodeTest(unittest.TestCase):
    """Every preflight exit code, from the finding levels that produce it."""

    def exit_for(self, levels, tmp):
        report = {"python": "3", "platform": "x", "cpu": {"logical_cores": 1},
                  "memory": {"total_gb": 1.0}, "findings": [
                      tl_perf.finding(level, "c", "m") for level in levels]}
        args = type("A", (), {"out": tmp, "root": tmp})()
        return tl_perf._finish_preflight(args, report)

    def test_levels_map_to_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.exit_for([], tmp), tl_perf.EXIT_OK)
            self.assertEqual(self.exit_for(["info", "warn"], tmp), tl_perf.EXIT_OK)
            self.assertEqual(self.exit_for(["mismatch"], tmp), tl_perf.EXIT_ENV_MISMATCH)
            self.assertEqual(self.exit_for(["invalid", "mismatch"], tmp), tl_perf.EXIT_INVALID_INTEGRATION)
            self.assertEqual(self.exit_for(["blocker", "invalid"], tmp), tl_perf.EXIT_BLOCKER)

    def test_gpu_present_but_model_on_cpu_is_a_mismatch(self):
        findings = []
        tl_perf._device_findings({"nvidia_gpus": ["A100, 40 GB"],
                                  "model": {"framework": "onnxruntime", "device": {"label": "CPU"}}},
                                 findings)
        self.assertEqual([f["code"] for f in findings], ["gpu-unused"])
        self.assertEqual(findings[0]["level"], "mismatch")

    def test_cpu_only_host_is_informational(self):
        findings = []
        tl_perf._device_findings({"nvidia_gpus": None,
                                  "model": {"framework": "keras", "device": {"label": "CPU"}}},
                                 findings)
        self.assertEqual([(f["level"], f["code"]) for f in findings], [("info", "cpu-floor")])


class HelperTest(unittest.TestCase):
    def test_percentiles(self):
        p = tl_perf.percentiles([float(x) for x in range(1, 101)])
        self.assertEqual(p["n"], 100)
        self.assertAlmostEqual(p["mean"], 50.5)
        self.assertAlmostEqual(p["p50"], 50.5)
        self.assertAlmostEqual(p["p99"], 99.01)
        self.assertEqual(tl_perf.percentiles([]), {"n": 0})

    def test_knee_on_flat_curve_is_stable(self):
        def e(bs, tp):
            return {"batch_size": bs, "throughput_p50_samples_per_second": tp}
        # Throughput flattens after 4: both noisy variants must pick 4.
        run1 = [e(1, 259), e(2, 413), e(4, 692), e(8, 711), e(16, 747), e(32, 781), e(64, 820)]
        run2 = [e(1, 255), e(2, 407), e(4, 692), e(8, 730), e(16, 755), e(32, 811), e(64, 858)]
        self.assertEqual(tl_perf.knee(run1, 0.10), (run1[2], True))
        self.assertEqual(tl_perf.knee(run2, 0.10), (run2[2], True))

    def test_knee_not_reached_when_still_rising(self):
        entries = [{"batch_size": b, "throughput_p50_samples_per_second": 100.0 * b} for b in (1, 2, 4)]
        self.assertEqual(tl_perf.knee(entries, 0.10), (entries[-1], False))

    def test_knee_looks_past_a_plateau_at_small_batches(self):
        def e(bs, tp):
            return {"batch_size": bs, "throughput_p50_samples_per_second": tp}
        # VisDrone YOLOv5s on CPU: flat from 1 to 4, then +87% by 16. Batch 1 is not the knee.
        cpu = [e(1, 2.81), e(2, 2.72), e(4, 3.06), e(8, 3.75), e(16, 5.79)]
        self.assertEqual(tl_perf.knee(cpu, 0.10), (cpu[-1], False))
        cpu.append(e(32, 6.0))
        self.assertEqual(tl_perf.knee(cpu, 0.10), (cpu[4], True))
        # flat everywhere (+3% per doubling): batch 1 stays the knee
        flat = [e(b, 3.1 * 1.03 ** i) for i, b in enumerate((1, 2, 4, 8, 16))]
        self.assertEqual(tl_perf.knee(flat, 0.10), (flat[0], True))

    def test_map_inputs_prefers_name_then_shape(self):
        specs = [{"name": "input_1", "shape": [None, 350, 250, 1]}]
        dataset = {"image": (350, 250, 1), "image_noise": (350, 250, 1)}
        self.assertEqual(tl_perf.map_inputs(specs, dataset), {"input_1": "image"})
        specs = [{"name": "image_noise", "shape": [None, 350, 250, 1]}]
        self.assertEqual(tl_perf.map_inputs(specs, dataset), {"image_noise": "image_noise"})
        specs = [{"name": "x", "shape": [None, 10]}]
        self.assertIsNone(tl_perf.map_inputs(specs, dataset))

    def test_run_model_feeds_the_declared_input_dtype(self):
        import numpy as np
        seen = {}

        class Session:
            def run(self, _outputs, feed):
                seen.update({k: v.dtype for k, v in feed.items()})
                return [np.zeros((1, 2), np.float32)]

        lm = tl_perf.LoadedModel(Session(), "onnxruntime", None)
        specs = [{"name": "x", "dtype": "float32"}, {"name": "lengths", "dtype": "int64"}]
        tl_perf.run_model(lm, specs, [np.ones((1, 3), np.float64), np.array([7.0], np.float32)])
        self.assertEqual(seen, {"x": np.dtype("float32"), "lengths": np.dtype("int64")})

    def test_expected_total_counts_startup_once_per_worker(self):
        p = {"dataset": {"state_lengths": {"training": 6, "validation": 4}},
             "startup": {"stats": {"mean": 2.0}}}
        costs = {"generation": 0.1, "inference": 0.02, "metrics": 0.01, "visualizers": 0.5}
        w = tl_perf.DEFAULT_STARTUP_WORKERS
        self.assertAlmostEqual(tl_perf.expected_total(p, costs, 3), w * 2.0 + 10 * 0.13 + 3 * 0.5)
        self.assertAlmostEqual(tl_perf.expected_total(p, costs, 3, 10), 10 * 2.0 + 10 * 0.13 + 3 * 0.5)
        del p["startup"]
        self.assertAlmostEqual(tl_perf.expected_total(p, costs, None), 10 * 0.13 + 10 * 0.5)

    def test_static_batch_dim_reads_the_model_inputs(self):
        class Inp:
            def __init__(self, shape):
                self.shape = shape

        class Session:
            def __init__(self, *shapes):
                self._inputs = [Inp(s) for s in shapes]

            def get_inputs(self):
                return self._inputs

        self.assertEqual(tl_perf.static_batch_dim(Session([1, 3, 640, 640]), "onnxruntime"), 1)
        self.assertIsNone(tl_perf.static_batch_dim(Session(["batch", 3, 640, 640]), "onnxruntime"))
        self.assertIsNone(tl_perf.static_batch_dim(Session([None, 10]), "onnxruntime"))
        self.assertIsNone(tl_perf.static_batch_dim(Session([1, 3], [2, 3]), "onnxruntime"))



class MetricCallerTest(unittest.TestCase):
    """Instance metrics are not in the sample-metric registry: run_metric would raise KeyError."""

    class Loader:
        def run_metric(self, *a): return "metric"
        def run_instance_metric(self, *a): return "instance"
        def run_custom_loss(self, *a): return "loss"
        def _instance_metric_handler_by_name(self): return {"instance_iou": object()}

    def test_routes_by_registry(self):
        loader = self.Loader()
        self.assertEqual(tl_perf._metric_caller(loader, "metric", "instance_iou")(), "instance")
        self.assertEqual(tl_perf._metric_caller(loader, "metric", "accuracy")(), "metric")
        self.assertEqual(tl_perf._metric_caller(loader, "loss", "ce")(), "loss")

    def test_older_code_loader_without_instance_registry(self):
        class OldLoader:
            def run_metric(self, *a): return "metric"
            def run_custom_loss(self, *a): return "loss"
        self.assertEqual(tl_perf._metric_caller(OldLoader(), "metric", "accuracy")(), "metric")


class InstanceMetricBatchTest(unittest.TestCase):
    """An instance metric returns {instance index: one value per sample}; {} means no objects."""

    def test_empty_dict_is_ok(self):
        self.assertTrue(tl_perf._instance_metric_has_batch_dim({}, 2))

    def test_values_must_have_batch_length(self):
        import numpy as np
        self.assertTrue(tl_perf._instance_metric_has_batch_dim({0: np.zeros(2), 1: np.ones(2)}, 2))
        self.assertFalse(tl_perf._instance_metric_has_batch_dim({0: np.zeros(1)}, 2))
        self.assertFalse(tl_perf._instance_metric_has_batch_dim(np.zeros(2), 2))


class InstanceMetricRegistryTest(unittest.TestCase):
    """Instance metrics must be in iter_registry so they are timed and attributed."""

    def test_instance_metrics_are_yielded(self):
        from types import SimpleNamespace as NS
        from unittest import mock
        h = NS(metric_handler_data=NS(name="instance_iou"), function=lambda: None)
        sc = NS(preprocess=None, inputs=[], ground_truths=[], metadata=[], metrics=[],
                instance_metrics=[h], custom_loss_handlers=[], visualizers=[], custom_latent_space=None)
        binder = NS(global_leap_binder=NS(setup_container=sc))
        with mock.patch.dict(sys.modules, {"code_loader": NS(), "code_loader.inner_leap_binder": binder}):
            self.assertIn((h, "metric", "instance_iou"), list(tl_perf.iter_registry()))


class PushUploadCheckTest(unittest.TestCase):
    """`leap push` ignores the output dir's .gitignore: preflight must see when leap.yaml reaches it."""

    def write(self, root, text):
        with open(os.path.join(root, "leap.yaml"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_include_glob_reaches_the_output_dir(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "entryFile: leap_integration.py\ninclude:\n    - leap_integration.py\n"
                             "    - tensorleap/**\nexclude:\n    - tensorleap/__pycache__/**\n")
            self.assertTrue(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/runs/001/a.npz"))
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/__pycache__/x.pyc"))
            self.assertFalse(tl_perf.push_would_upload(root, "train.py"))

    def test_no_include_list_uploads_everything(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "entryFile: leap_integration.py\n")
            self.assertTrue(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/x.npz"))
            self.assertFalse(tl_perf.push_would_upload(root, ".tensorleap/state.json"))

    def test_exclude_line_from_the_finding_clears_it(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include:\n    - '**'\nexclude:\n    - tensorleap/runtime-optimization/**\n")
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/runs/001/a.npz"))
            self.assertTrue(tl_perf.push_would_upload(root, "leap_integration.py"))

    def test_flow_lists_comments_and_braces(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include: [leap_integration.py, 'tensorleap/*.py']  # code only\n")
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))
            self.assertTrue(tl_perf.push_would_upload(root, "tensorleap/preprocess.py"))
            self.write(root, "include:\n    - tensorleap/**   # everything\n"
                             "exclude: [tensorleap/runtime-optimization/**]\n")
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))
            self.write(root, "include:\n  - '{src,tensorleap}/**'\nexclude:\n  - tensorleap/runtime-optimization/**  # x\n")
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))
            self.assertTrue(tl_perf.push_would_upload(root, "src/model.py"))
            self.assertFalse(tl_perf.push_would_upload(root, "other/model.py"))

    def test_braces_in_a_flow_list_stay_one_item(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include: ['{leap_integration,utils}.py', \"a,b.py\", '{src,lib}/**']\n")
            self.assertEqual(tl_perf.read_leap_yaml_patterns(root)[0],
                             ["{leap_integration,utils}.py", "a,b.py", "{src,lib}/**"])
            self.assertTrue(tl_perf.push_would_upload(root, "utils.py"))
            self.assertTrue(tl_perf.push_would_upload(root, "lib/x.py"))
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))

    def test_flow_list_ends_at_its_own_bracket(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include: [a.py, '**']  # keep [runs] out\n")
            self.assertEqual(tl_perf.read_leap_yaml_patterns(root)[0], ["a.py", "**"])
            self.assertTrue(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))

    def test_flow_list_over_several_lines(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include: [leap_integration.py,  # entry\n"
                             "  # the package\n  'tensorleap/**']\nexclude:\n  - '**/*.pyc'\n")
            self.assertEqual(tl_perf.read_leap_yaml_patterns(root),
                             (["leap_integration.py", "tensorleap/**"], ["**/*.pyc"]))
            self.assertTrue(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))

    def test_unclosed_brace_is_a_plain_character(self):
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include:\n  - 'odd{name/**'\n  - '{a,b'\n")
            self.assertTrue(tl_perf.push_would_upload(root, "odd{name/x.py"))
            self.assertTrue(tl_perf.push_would_upload(root, "{a,b"))
            self.assertFalse(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))

    def test_dot_slash_exclude_does_not_exclude(self):
        """leap push joins include patterns to the project dir but matches excludes as written."""
        with tempfile.TemporaryDirectory() as root:
            self.write(root, "include:\n  - ./tensorleap/**\nexclude:\n  - ./tensorleap/runtime-optimization/**\n")
            self.assertTrue(tl_perf.push_would_upload(root, "tensorleap/runtime-optimization/a.npz"))

    def test_preflight_finding(self):
        class Args:
            out = tl_perf.DEFAULT_OUT
        with tempfile.TemporaryDirectory() as root:
            Args.root = root
            self.write(root, "include:\n    - tensorleap/**\n")
            findings = []
            tl_perf._upload_findings(Args, findings)
            self.assertEqual([f["code"] for f in findings], ["push-uploads-artifacts"])
            self.assertEqual(findings[0]["exclude_pattern"], "tensorleap/runtime-optimization/**")
            self.write(root, "include:\n    - leap_integration.py\n")
            findings = []
            tl_perf._upload_findings(Args, findings)
            self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
