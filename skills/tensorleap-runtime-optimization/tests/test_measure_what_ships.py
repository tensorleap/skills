"""tl_perf measures what the platform runs: float16 metric/loss inputs, losses one sample at a
time, model inputs only from Input<N> nodes, the integration code's time as the runtime gate,
the accepted run in score/report, correctness fixes, and import/lru_cache memory.

    python -m unittest discover -s tests -v
"""
import argparse
import functools
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_tl_perf import SyntheticEnv, tl_perf  # noqa: E402
from test_profile import FAST  # noqa: E402


class PlatformCallsTest(unittest.TestCase):
    def setUp(self):
        self.synth = SyntheticEnv()
        self.log = os.path.join(self.synth.tmp.name, "calls.log")

    def tearDown(self):
        self.synth.close()

    def calls(self):
        with open(self.log) as fh:
            return [line.split() for line in fh if line.strip()]

    def test_losses_run_per_sample_and_metrics_on_float16_batches(self):
        proc = self.synth.run("profile", *FAST, "--no-memory", SYNTH_CALL_LOG=self.log)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.calls()
        self.assertTrue(all(int(b) == 1 for name, _, b in calls if name == "mse"), calls)
        self.assertTrue(any(int(b) == 4 for name, _, b in calls if name == "confidence"), calls)
        p = self.synth.result("profile.json")
        f16 = p["float16_simulation"]
        if tl_perf.engine_downcast() is not None:
            self.assertTrue(f16["active"])
            self.assertEqual({d for _, d, _ in calls}, {"float16"})
        else:
            self.assertFalse(f16["active"])
            self.assertIn("1.0.202", f16["reason"])
        loss = p["metrics"]["handlers"]["loss:mse"]
        self.assertGreater(loss["calls_per_sample"], 0.9)           # one call per sample

    def test_disabling_the_simulation_is_reported(self):
        proc = self.synth.run("profile", *FAST, "--no-memory", SYNTH_CALL_LOG=self.log,
                              TL_DISABLE_ENGINE_FLOAT16_SIMULATION="1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(self.synth.result("profile.json")["float16_simulation"]["active"])
        self.assertEqual({d for _, d, _ in self.calls()}, {"float32"})


class CorrectnessFixTest(unittest.TestCase):
    def setUp(self):
        self.synth = SyntheticEnv()

    def tearDown(self):
        self.synth.close()

    def profile(self, **env):
        proc = self.synth.run("profile", *FAST, "--no-memory", **env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_output_changing_fix_is_kept_with_its_reason(self):
        self.profile()
        self.profile(SYNTH_ALTER="1")
        self.assertEqual(self.synth.run("compare", "--correctness-fix", " ").returncode, tl_perf.EXIT_BLOCKER)
        proc = self.synth.run("compare", "--correctness-fix", "metadata was off by one")
        self.assertEqual(proc.returncode, tl_perf.EXIT_BLOCKER, proc.stdout + proc.stderr)
        self.assertIn("--fields", proc.stderr)                       # changed outputs must be declared
        proc = self.synth.run("compare", "--correctness-fix", "metadata was off by one", "--fields", "mean_value")
        self.assertEqual(proc.returncode, tl_perf.EXIT_BLOCKER, proc.stdout + proc.stderr)
        self.assertIn("beyond the declared", proc.stderr)
        proc = self.synth.run("compare", "--correctness-fix", "metadata was off by one", "--fields", "scan_position")
        self.assertEqual(proc.returncode, tl_perf.EXIT_OK, proc.stdout + proc.stderr)
        self.assertIn("CORRECTNESS FIX", proc.stdout)
        fixes = self.synth.result("correctness.json")
        self.assertEqual(len(fixes), 1)
        self.assertTrue(fixes[0]["outputs_changed"])
        self.assertEqual(fixes[0]["verdict_without_it"], tl_perf.EXIT_NOT_EQUIVALENT)
        accepted = self.synth.result("accepted.json")
        self.assertEqual(accepted["equivalence_baseline"], accepted["run"])
        # the fixed outputs' own noise is measured on that run
        self.assertTrue(os.path.exists(os.path.join(accepted["run"], "determinism.json")))
        # the next change is compared with the fixed outputs, not the original ones
        self.profile(SYNTH_ALTER="1")
        proc = self.synth.run("compare")
        self.assertNotEqual(proc.returncode, tl_perf.EXIT_NOT_EQUIVALENT, proc.stdout + proc.stderr)
        # and the report lists the fix for a person to check
        ctx = {"correctness": fixes}
        section = "\n".join(tl_perf._correctness_section(ctx))
        self.assertIn("metadata was off by one", section)
        self.assertIn("scan_position", section)


class InputMappingTest(unittest.TestCase):
    def test_only_numbered_input_nodes_feed_the_model(self):
        from code_loader.inner_leap_binder import global_leap_binder

        def conn(ntype, name):
            return SimpleNamespace(node=SimpleNamespace(type=SimpleNamespace(value=ntype), name=name),
                                   node_inputs=None)
        saved = getattr(global_leap_binder, "mapping_connections", None)
        global_leap_binder.mapping_connections = [conn("Input", "full_image"), conn("Input0", "crop"),
                                                  conn("Input1", "meta")]
        try:
            model_inputs, _ = tl_perf.mapping_info()
        finally:
            global_leap_binder.mapping_connections = saved
        self.assertEqual(model_inputs, {0: "crop", 1: "meta"})


class GateAndAcceptedRunTest(unittest.TestCase):
    def test_code_total_leaves_out_the_model(self):
        p = {"dataset": {"state_lengths": {"training": 6, "validation": 4}},
             "startup": {"stats": {"mean": 2.0}}}
        costs = {"generation": 0.1, "inference": 5.0, "metrics": 0.01, "visualizers": 0.5}
        self.assertAlmostEqual(tl_perf.model_total(p, costs), 50.0)
        self.assertAlmostEqual(tl_perf.code_total(p, costs, 3),
                               tl_perf.DEFAULT_STARTUP_WORKERS * 2.0 + 10 * 0.11 + 3 * 0.5)

    def test_large_dataset_startup_fix_clears_the_gain_bar(self):
        """A 22.5 s -> 2.6 s per-worker preprocess fix on 97,816 samples (a real run that the
        old once-only count rejected as no gain) passes the 5% bar once startup is per worker."""
        def profile(startup):
            return {"dataset": {"state_lengths": {"training": 17754, "validation": 2500, "test": 77562}},
                    "startup": {"stats": {"mean": startup}}}
        costs = {"generation": 0.004, "inference": 0.002, "metrics": 0.001, "visualizers": 0.0}

        def gain(workers):
            before = tl_perf.code_total(profile(22.5), costs, None, workers)
            after = tl_perf.code_total(profile(2.6), costs, None, workers)
            return (before - after) / before
        self.assertLess(gain(1), 0.05)
        self.assertGreater(gain(tl_perf.DEFAULT_STARTUP_WORKERS), 0.05)

    def test_startup_workers_follow_the_latest_run(self):
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(tl_perf.startup_workers(out), tl_perf.DEFAULT_STARTUP_WORKERS)
            tl_perf.write_json(os.path.join(out, "score.json"), {"startup_workers": 8})
            self.assertEqual(tl_perf.startup_workers(out), 8)
            tl_perf.write_json(os.path.join(out, "compare.json"), {"startup_workers": 12})
            os.utime(os.path.join(out, "score.json"), (1, 1))
            self.assertEqual(tl_perf.startup_workers(out), 12)
            self.assertEqual(tl_perf.startup_workers(out, 2), 2)

    def test_startup_workers_must_be_positive(self):
        self.assertEqual(tl_perf.positive_int("3"), 3)
        for bad in ("0", "-2"):
            with self.assertRaises(argparse.ArgumentTypeError):
                tl_perf.positive_int(bad)

    def test_score_and_report_read_the_accepted_run(self):
        with tempfile.TemporaryDirectory() as out:
            for d, run in (("baseline", "001"), ("runs/001", "001"), ("runs/002", "002"), ("runs/003", "003")):
                tl_perf.write_json(os.path.join(out, d, "profile.json"), {"run": run})
            tl_perf.write_json(os.path.join(out, "profile.json"), {"run": "003"})   # rejected, restored
            self.assertEqual(tl_perf.accepted_profile(out)["run"], "001")          # baseline
            tl_perf.write_json(os.path.join(out, "accepted.json"), {"run": os.path.join(out, "runs", "002")})
            self.assertEqual(tl_perf.accepted_profile(out)["run"], "002")


class DownstreamOfNoiseTest(unittest.TestCase):
    def test_a_loss_fed_a_noisy_input_is_not_compared_bit_for_bit(self):
        r1 = {("input|x|value", "a"): 1.0, ("input|x|value", "b"): 2.0,
              ("loss|mse|value", "a"): 0.5, ("loss|mse|value", "b"): 0.7}
        r2 = dict(r1)
        r2[("input|x|value", "a")] = 1.01           # sample "a" is noisy upstream
        r2[("loss|mse|value", "a")] = 0.5005        # and so is the loss on it
        nondet = tl_perf.determinism(r1, r2)
        cur = dict(r1)
        cur[("input|x|value", "a")] = 0.99
        cur[("loss|mse|value", "a")] = 0.501          # within 3x the baseline's own difference
        self.assertTrue(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])
        cur[("loss|mse|value", "a")] = 0.503          # beyond it
        self.assertFalse(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])
        cur[("loss|mse|value", "a")] = 0.501
        cur[("loss|mse|value", "b")] = 0.8            # "b" has no upstream noise: still strict
        self.assertFalse(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])


class NoisyAugmentationTest(unittest.TestCase):
    """Every sample's input is noisy (random augmentation): handlers are still compared per sample."""
    N = 16

    def setUp(self):
        self.r1 = {}
        for s in range(self.N):
            self.r1[("input|aug|", s)] = np.array([float(s)], np.float32)
            self.r1[("gt|y|", s)] = np.array([float(s % 3)], np.float32)
            self.r1[("metric|gt_only|", s)] = np.array([1.0 + s], np.float32)
            self.r1[("visualizer|v|", s)] = (np.arange(100, dtype=np.uint8) + s).astype(np.uint8)
        r2 = dict(self.r1)
        for s in range(self.N):
            r2[("input|aug|", s)] = np.array([float(s) + 0.5], np.float32)
        self.nondet = tl_perf.determinism(self.r1, r2)
        self.reads = {"handlers": {"metric|gt_only": ["gt|y"], "visualizer|v": ["input|aug"]},
                      "model_feed": ["input|aug"]}

    def equivalent(self, cur, reads="given"):
        return tl_perf.compare_snapshots(self.r1, cur, self.nondet, 0, 0,
                                         self.reads if reads == "given" else None)["equivalent"]

    def test_unchanged_outputs_are_equivalent(self):
        self.assertTrue(self.equivalent(dict(self.r1)))
        self.assertTrue(self.equivalent(dict(self.r1), reads=None))

    def test_a_metric_on_clean_fields_shifted_by_1_5_percent(self):
        cur = dict(self.r1)
        for s in range(self.N):
            cur[("metric|gt_only|", s)] = np.array([(1.0 + s) * 1.015], np.float32)
        self.assertFalse(self.equivalent(cur))
        self.assertFalse(self.equivalent(cur, reads=None))

    def test_metric_values_permuted_across_samples(self):
        cur = dict(self.r1)
        for s in range(self.N):
            cur[("metric|gt_only|", s)] = self.r1[("metric|gt_only|", (s + 1) % self.N)]
        self.assertFalse(self.equivalent(cur))
        self.assertFalse(self.equivalent(cur, reads=None))

    def test_a_visualizer_image_shifted(self):
        cur = dict(self.r1)
        for s in range(self.N):
            cur[("visualizer|v|", s)] = np.roll(self.r1[("visualizer|v|", s)], 7)
        self.assertFalse(self.equivalent(cur))
        self.assertFalse(self.equivalent(cur, reads=None))

    def test_a_non_numeric_metric_on_a_noisy_sample_is_compared_exactly(self):
        r1 = {("input|x|", 0): np.array([1.0], np.float32), ("metric|m|a", 0): "cat"}
        r2 = dict(r1)
        r2[("input|x|", 0)] = np.array([1.1], np.float32)
        nondet = tl_perf.determinism(r1, r2)
        cur = dict(r1)
        cur[("metric|m|a", 0)] = "dog"
        self.assertFalse(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])

    def test_after_an_output_changing_fix_the_noise_band_is_recentred(self):
        r1 = {("prediction|0|", s): np.array([1.0 + s], np.float32) for s in range(self.N)}
        r2 = {k: v + np.float32(0.001) for k, v in r1.items()}
        nondet = tl_perf.determinism(r1, r2)
        fix = {k: v * 2 for k, v in r1.items()}           # the fix doubles the (noisy) prediction
        nxt = {k: v + np.float32(0.0005) for k, v in fix.items()}
        self.assertFalse(tl_perf.compare_snapshots(fix, nxt, nondet, 0, 0)["equivalent"])
        self.assertTrue(tl_perf.compare_snapshots(fix, nxt, tl_perf.recentred(nondet, fix), 0, 0)["equivalent"])


class PerSampleNoiseTest(unittest.TestCase):
    """Tiny noise on every prediction; in the baseline one count flipped by 1 and one mask pixel."""
    N = 20
    READS = {"handlers": {"metric|count": ["prediction|0"], "visualizer|mask": ["prediction|0"],
                          "metric|gt_only": ["gt|y"], "metric|both": ["gt|y", "prediction|0"]},
             "model_feed": ["input|x"]}

    def run_once(self):
        r = {}
        for s in range(self.N):
            r[("input|x|value", s)] = np.array([float(s)], np.float32)
            r[("gt|y|value", s)] = np.array([float(s % 3)], np.float32)
            r[("prediction|0|value", s)] = np.array([0.5 + s * 0.01, 0.5 - s * 0.01], np.float32)
            r[("metric|count|value", s)] = np.array([float(s % 5)], np.float32)
            r[("metric|gt_only|value", s)] = np.array([float(s % 3) * 2], np.float32)
            r[("metric|both|value", s)] = np.array([1000.0], np.float32)
            img = np.zeros((8, 8), np.uint8)
            img[:s % 8, :] = 200
            r[("visualizer|mask|value", s)] = img
        return r

    def setUp(self):
        self.r1, r2 = self.run_once(), self.run_once()
        for s in range(self.N):
            r2[("prediction|0|value", s)] = self.r1[("prediction|0|value", s)] + np.float32(1e-7 * (s + 1))
        r2[("metric|count|value", 3)] = self.r1[("metric|count|value", 3)] + 1
        v = r2[("visualizer|mask|value", 4)].copy()
        v[7, 7] = 200
        r2[("visualizer|mask|value", 4)] = v
        self.r2 = r2
        self.nondet = tl_perf.determinism(self.r1, r2)

    def equivalent(self, change):
        cur = dict(self.r1)
        for s in range(self.N):
            cur.update(change(s))
        return tl_perf.compare_snapshots(self.r1, cur, self.nondet, 0, 0, self.READS)["equivalent"]

    def test_the_baseline_repeat_is_equivalent(self):
        self.assertTrue(tl_perf.compare_snapshots(self.r1, self.r2, self.nondet, 0, 0, self.READS)["equivalent"])

    def test_one_flipped_sample_does_not_open_the_whole_field(self):
        self.assertFalse(self.equivalent(lambda s: {("metric|count|value", s): self.r1[("metric|count|value", s)] + 2.9}))

    def test_a_mask_visualizer_replaced_by_a_constant_image(self):
        self.assertFalse(self.equivalent(lambda s: {("visualizer|mask|value", s): np.full((8, 8), 17, np.uint8)}))

    def test_a_metric_on_clean_fields_is_exact(self):
        self.assertFalse(self.equivalent(
            lambda s: {("metric|gt_only|value", s): self.r1[("metric|gt_only|value", s)] + 1e-3}))

    def test_no_float16_slack_where_the_baseline_runs_agreed(self):
        self.assertFalse(self.equivalent(
            lambda s: {("metric|both|value", s): np.array([1000.0 * 1.0009], np.float32)}))

    def test_a_handler_that_became_noisy_after_a_fix_is_judged_by_the_fix_runs_noise(self):
        rng = np.random.default_rng(0)
        reads = {"handlers": {"metric|m": ["input|aug"]}, "model_feed": ["input|aug"]}

        def run():
            r = {}
            for s in range(12):
                a = np.array([s + rng.normal()], np.float32)
                r[("input|aug|value", s)] = a
                r[("metric|m|value", s)] = a * 10
            return r
        fix, fix_repeat, nxt = run(), run(), run()
        nondet = tl_perf.determinism(fix, fix_repeat)        # what compare measures on the fix run
        self.assertTrue(tl_perf.compare_snapshots(fix, nxt, nondet, 0, 0, reads)["equivalent"])

    def test_an_older_noise_record_keeps_the_distribution_check(self):
        rng = np.random.default_rng(1)

        def run():
            r = {}
            for s in range(12):
                a = np.array([s + rng.normal()], np.float32)
                r[("input|aug|value", s)] = a
                r[("metric|m|value", s)] = a * 10
            return r
        b1, b2 = run(), run()
        nondet = tl_perf.determinism(b1, b2)
        for info in nondet.values():
            info.pop("max_abs_diff")
            info.pop("diffs")
        self.assertTrue(tl_perf.compare_snapshots(b1, run(), nondet, 0, 0, None)["equivalent"])


class RealisticNoiseTest(unittest.TestCase):
    """GPU-like prediction noise read through float16 storage: a loss changes only where the noise
    crosses a float16 rounding step. Unchanged code must pass; a lossy change must not."""
    N, C = 200, 10

    def snapshot(self, rng, noise):
        r = {}
        for s in range(self.N):
            z = self.logits[s] + rng.normal(scale=noise, size=self.C).astype(np.float32)
            p = (np.exp(z) / np.exp(z).sum()).astype(np.float32)
            r[("input|image|value", s)] = np.zeros(4, np.float32)
            r[("gt|label|value", s)] = np.array([self.gt[s]])
            r[("prediction|0|value", s)] = p
            r[("loss|ce|value", s)] = np.array([-np.log(p.astype(np.float16)[self.gt[s]].astype(np.float32))],
                                               np.float32)
        return r

    def setUp(self):
        rng = np.random.default_rng(0)
        self.logits = rng.normal(size=(self.N, self.C)).astype(np.float32)
        self.gt = rng.integers(0, self.C, self.N)
        self.reads = {"handlers": {"loss|ce": ["prediction|0", "gt|label"]}, "model_feed": ["input|image"]}

    def test_unchanged_code_is_rarely_rejected(self):
        for noise in (1e-7, 1e-6, 1e-5):
            rejected = 0
            for t in range(40):
                rng = np.random.default_rng(1000 + t)
                b1, b2, b3 = (self.snapshot(rng, noise) for _ in range(3))
                eq = tl_perf.compare_snapshots(b1, b3, tl_perf.determinism(b1, b2), 0, 0, self.reads)
                rejected += not eq["equivalent"]
            self.assertLessEqual(rejected, 2, "noise %g: %d/40 unchanged runs rejected" % (noise, rejected))

    def test_one_large_baseline_flip_does_not_open_a_densely_noisy_field(self):
        rng = np.random.default_rng(0)
        loss = rng.uniform(0.5, 1.5, self.N).astype(np.float32)
        pred = rng.uniform(0, 1, (self.N, 8)).astype(np.float32)
        reads = {"handlers": {"loss|det": ["prediction|0"]}, "model_feed": ["input|image"]}

        def snap(loss_v, pred_v):
            r = {}
            for s in range(self.N):
                r[("input|image|value", s)] = np.zeros(2, np.float32)
                r[("prediction|0|value", s)] = pred_v[s]
                r[("loss|det|value", s)] = np.array([loss_v[s]], np.float32)
            return r
        b1 = snap(loss, pred)
        repeat = loss + rng.normal(scale=1e-3, size=self.N).astype(np.float32)
        repeat[17] += 0.4                              # one match flipped in the baseline repeat
        nondet = tl_perf.determinism(b1, snap(repeat, pred + rng.normal(scale=1e-4, size=pred.shape).astype(np.float32)))
        lossy = snap(loss * 1.015, pred * 1.003)       # 1.5% higher loss on every sample
        self.assertFalse(tl_perf.compare_snapshots(b1, lossy, nondet, 0, 0, reads)["equivalent"])


class ImportCostTest(unittest.TestCase):
    def test_libraries_that_load_each_other_are_one_candidate(self):
        probes = {("ultra",): (235.0, 1.2, ["ultra", "pd", "mpl"]), ("pd",): (40.0, 0.3, ["pd"]),
                  ("mpl",): (30.0, 0.2, ["mpl"]), ("tv",): (60.0, 0.4, ["tv"]),
                  ("mpl", "pd", "ultra"): (240.0, 1.3, ["ultra", "pd", "mpl"])}
        seen_keep = []

        def probe(_python, packages, keep):
            seen_keep.append(list(keep))
            return probes[tuple(packages)]
        saved = tl_perf._import_probe
        tl_perf._import_probe = probe
        try:
            ic = tl_perf.import_costs("python", ["ultra", "pd", "mpl", "tv"], keep=["torch", "tv"])
        finally:
            tl_perf._import_probe = saved
        self.assertTrue(all(k == ["torch"] for k in seen_keep))      # what the code keeps is pre-loaded
        self.assertEqual(ic["groups"], [{"packages": ["mpl", "pd", "ultra"], "mb": 240.0, "seconds": 1.3}])
        um = {"footprint_gb": 1.0, "import_costs_mb": {k: v["mb"] for k, v in ic["packages"].items()},
              "import_costs_seconds": {k: v["seconds"] for k, v in ic["packages"].items()},
              "import_groups": ic["groups"],
              "findings": [{"class": "M1", "path": n, "bytes": 0, "detail": "d", "lossless_hint": True,
                            "variant": "unused"} for n in ("ultra", "pd", "mpl", "tv")]}
        targets = [c["target"] for c in tl_perf.memory_candidates({"user_memory": um})]
        self.assertIn("mpl + pd + ultra", targets)
        self.assertIn("tv", targets)
        self.assertNotIn("pd", targets)

    def test_libraries_that_load_the_same_library_are_one_candidate(self):
        probes = {("a",): (50.0, 0.3, ["a", "scipy"]), ("b",): (50.0, 0.3, ["b", "scipy"]),
                  ("a", "b"): (90.0, 0.5, ["a", "b", "scipy"])}
        saved = tl_perf._import_probe
        tl_perf._import_probe = lambda _python, packages, keep: probes[tuple(packages)]
        try:
            grouped = tl_perf.import_costs("python", ["a", "b"], keep=[])
            kept = tl_perf.import_costs("python", ["a", "b"], keep=["scipy"])
        finally:
            tl_perf._import_probe = saved
        self.assertEqual([g["packages"] for g in grouped["groups"]], [["a", "b"]])
        self.assertEqual(kept["groups"], [])          # scipy stays loaded anyway: each frees its own

    def test_census_counts_a_method_cache(self):
        class Loader(object):
            @functools.lru_cache(maxsize=None)
            def load(self, i):
                return np.zeros(2 ** 20, np.float64) + i
        Loader.__module__ = "user_mod"
        loader = Loader()
        for i in range(3):
            loader.load(i)
        space = {"__name__": "user_mod", "Loader": Loader}
        found = dict(tl_perf._cached_methods(space))
        self.assertIn("Loader.load", found)
        self.assertGreater(tl_perf.Census().size(found["Loader.load"], "user_mod.Loader.load"), 3 * 8 * 2 ** 20)

    def test_census_counts_an_unbounded_cache(self):
        @functools.cache
        def load(i):
            return np.zeros(2 ** 20, np.float64) + i
        for i in range(3):
            load(i)
        self.assertGreater(tl_perf.Census().size(load, "mod.load"), 3 * 8 * 2 ** 20)

    def test_a_lossy_speed_change_is_not_a_correctness_fix(self):
        eq = {"equivalent": False, "mismatched_fields": {"metric|m|value": {}}}
        refusal = tl_perf._correctness_refusal
        self.assertIn("land the fix alone", refusal(eq, ["metric|m|value"], 0.2, 0.0, 1.0, "m"))
        self.assertIn("land the fix alone", refusal(eq, ["metric|m|value"], 0.0, 0.3, 1.0, "m"))
        self.assertIsNone(refusal(eq, ["metric|m|value"], 0.05, 0.0, 1.0, "m"))   # timing noise
        self.assertIn("incomplete", refusal({"equivalent": False, "error": "snapshot missing"}, [], 0.0, 0.0, 1.0, "m"))
        self.assertEqual(refusal(eq, [], 0.0, 0.0, 1.0, "m", setup_warning="float16 differs"), "float16 differs")

    def test_a_declared_output_that_vanished_counts_as_changed(self):
        eq = {"equivalent": False, "missing": ["metric|m|value @ s1"]}
        refusal = tl_perf._correctness_refusal
        self.assertIsNone(refusal(eq, [], 0.0, 0.0, 1.0, "m"))
        self.assertIn("incomplete", refusal(eq, [], 0.0, 0.0, 1.0, "other"))

    def test_an_equivalent_change_with_a_gain_is_not_a_correctness_fix(self):
        refusal = tl_perf._correctness_refusal
        self.assertIn("plain `tl_perf compare`", refusal({"equivalent": True}, [], 0.2, 0.0, 1.0, None, min_gain=0.05))
        self.assertIsNone(refusal({"equivalent": True}, [], 0.01, 0.0, 1.0, None, min_gain=0.05))

    def test_a_correctness_fix_may_not_hide_a_regression(self):
        ok = {"equivalent": True}
        refusal = tl_perf._correctness_refusal
        self.assertIn("--accept-regression", refusal(ok, [], 0.0, 0.0, 1.0, None, "memory grew 30%"))
        self.assertIsNone(refusal(ok, [], 0.0, 0.0, 1.0, None, "memory grew 30%", accept_regression=True))
        self.assertIsNone(refusal(ok, [], 0.0, 0.0, 1.0, None))

    def test_the_report_lists_every_correctness_fix(self):
        ctx = {"correctness": [{"run": "/x/run003", "reason": "off by one", "verdict_without_it": 9,
                                "outputs_changed": False, "changed_fields": []}]}
        section = "\n".join(tl_perf._correctness_section(ctx))
        self.assertIn("off by one", section)
        self.assertIn("no gain (exit 9)", section)

    def test_census_counts_what_an_lru_cache_holds(self):
        @functools.lru_cache(maxsize=8)
        def load(i):
            return np.zeros(2 ** 20, np.float64) + i         # 8 MB each
        for i in range(3):
            load(i)
        n = tl_perf.Census().size(load, "mod.load")
        self.assertGreater(n, 3 * 8 * 2 ** 20)


if __name__ == "__main__":
    unittest.main()
