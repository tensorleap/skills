"""tl_perf measures what the platform runs: float16 metric/loss inputs, losses one sample at a
time, model inputs only from Input<N> nodes, the integration code's time as the runtime gate,
the accepted run in score/report, correctness fixes, and import/lru_cache memory.

    python -m unittest discover -s tests -v
"""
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
        proc = self.synth.run("compare", "--correctness-fix", "metadata was off by one", "--min-gain", "0.5")
        self.assertEqual(proc.returncode, tl_perf.EXIT_BLOCKER, proc.stdout + proc.stderr)
        self.assertIn("--fields", proc.stderr)                       # changed outputs must be declared
        proc = self.synth.run("compare", "--correctness-fix", "metadata was off by one", "--fields", "mean_value", "--min-gain", "0.5")
        self.assertEqual(proc.returncode, tl_perf.EXIT_BLOCKER, proc.stdout + proc.stderr)
        self.assertIn("beyond the declared", proc.stderr)
        proc = self.synth.run("compare", "--correctness-fix", "metadata was off by one", "--fields", "scan_position", "--min-gain", "0.5")
        self.assertEqual(proc.returncode, tl_perf.EXIT_OK, proc.stdout + proc.stderr)
        self.assertIn("CORRECTNESS FIX", proc.stdout)
        fixes = self.synth.result("correctness.json")
        self.assertEqual(len(fixes), 1)
        self.assertTrue(fixes[0]["outputs_changed"])
        self.assertEqual(fixes[0]["verdict_without_it"], tl_perf.EXIT_NOT_EQUIVALENT)
        accepted = self.synth.result("accepted.json")
        self.assertEqual(accepted["equivalence_baseline"], accepted["run"])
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
        self.assertAlmostEqual(tl_perf.code_total(p, costs, 3), 2.0 + 10 * 0.11 + 3 * 0.5)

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
        nondet = tl_perf.determinism(r1, r2)
        cur = dict(r1)
        cur[("input|x|value", "a")] = 0.99
        cur[("loss|mse|value", "a")] = 0.502          # float16 rounding let the noise through
        self.assertTrue(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])
        cur[("loss|mse|value", "a")] = 999.0          # but a real change on that sample is caught
        self.assertFalse(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])
        cur[("loss|mse|value", "a")] = 0.502
        cur[("loss|mse|value", "b")] = 0.8            # "b" has no upstream noise: still strict
        self.assertFalse(tl_perf.compare_snapshots(r1, cur, nondet, 0, 0)["equivalent"])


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

    def test_census_counts_an_unbounded_cache(self):
        @functools.cache
        def load(i):
            return np.zeros(2 ** 20, np.float64) + i
        for i in range(3):
            load(i)
        self.assertGreater(tl_perf.Census().size(load, "mod.load"), 3 * 8 * 2 ** 20)

    def test_a_lossy_speed_change_is_not_a_correctness_fix(self):
        eq = {"equivalent": False, "mismatched_fields": {"metric|m|value": {}}}
        why = tl_perf._correctness_refusal(eq, ["metric|m|value"], 0.2, 0.05, 0.0, 0.0625, "m")
        self.assertIn("land the fix alone", why)
        self.assertIsNone(tl_perf._correctness_refusal(eq, ["metric|m|value"], 0.0, 0.05, 0.0, 0.0625, "m"))
        self.assertIn("incomplete", tl_perf._correctness_refusal(
            {"equivalent": False, "error": "snapshot missing"}, [], 0.0, 0.05, 0.0, 0.0625, "m"))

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
