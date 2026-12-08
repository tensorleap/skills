"""tl_perf on an integration with element instances: the masks encoder and the false-positive
encoder are profiled when registered, instance rows are not counted as samples, and masks are
compared the way the engine keeps them.

    python -m unittest discover -s tests -v
"""
import os
import sys
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_tl_perf import SyntheticEnv, tl_perf  # noqa: E402
from test_profile import FAST, latest  # noqa: E402

INSTANCES = dict(SYNTH_INSTANCES="3")


class InstanceProfile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.synth = SyntheticEnv()
        proc = cls.synth.run("profile", *FAST, SYNTH_MASK_F64="1", **INSTANCES)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        cls.profile = latest(cls.synth, "profile.json")

    @classmethod
    def tearDownClass(cls):
        cls.synth.close()

    def test_both_instance_encoders_are_profiled(self):
        handlers = self.profile["instances"]["handlers"]
        self.assertAlmostEqual(handlers["instance_mask:x"]["calls_per_sample"], 3.0)
        self.assertIn("false_positive:fp", handlers)

    def test_an_instance_row_reruns_the_parent_encoders(self):
        # get_sample(parent, instance_id=k), as the evaluation builds the row
        self.assertAlmostEqual(self.profile["instances"]["handlers"]["input:x"]["calls_per_sample"], 3.0)

    def test_instance_rows_are_not_samples(self):
        self.assertEqual(self.profile["dataset"]["state_lengths"], {"training": 16, "validation": 16})

    def test_mask_shapes_and_dtypes_are_reported(self):
        outputs = self.profile["instances"]["outputs"]
        self.assertEqual(set(outputs["instance_masks"]["shapes"]), {"(64, 64) float64"})
        self.assertGreater(outputs["false_positive"]["mask_bytes_per_sample"], 0)

    def test_instance_cost_is_a_score_candidate(self):
        proc = self.synth.run("score")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        blocks = {c["block"] for c in self.synth.result("score.json")["candidates"]}
        self.assertIn("instances", blocks)


class NoInstanceEncoders(unittest.TestCase):
    def test_nothing_is_profiled_when_none_is_registered(self):
        synth = SyntheticEnv()
        try:
            proc = synth.run("profile", *FAST)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIsNone(latest(synth, "profile.json").get("instances"))
        finally:
            synth.close()


class InstanceEquivalence(unittest.TestCase):
    def setUp(self):
        self.synth = SyntheticEnv()

    def tearDown(self):
        self.synth.close()

    def profile(self, **env):
        proc = self.synth.run("profile", *FAST, **dict(INSTANCES, **env))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_narrower_mask_dtype_is_the_same_output(self):
        self.profile(SYNTH_MASK_F64="1")
        self.profile()                                  # float32 masks: the engine keeps mask > 0
        self.synth.run("compare")
        self.assertTrue(self.synth.result("compare.json")["equivalence"]["equivalent"])

    def test_a_changed_mask_is_not_equivalent(self):
        self.profile()
        self.profile(SYNTH_MASK_SHIFT="1")
        proc = self.synth.run("compare")
        self.assertEqual(proc.returncode, tl_perf.EXIT_NOT_EQUIVALENT, proc.stdout + proc.stderr)
        fields = self.synth.result("compare.json")["equivalence"]["mismatched_fields"]
        self.assertTrue(any(f.startswith("instance_mask|") for f in fields), fields)
        self.assertTrue(any(f.startswith("false_positive|") for f in fields), fields)


class EngineMask(unittest.TestCase):
    def test_copies_over_channels_and_dtypes_give_one_grid(self):
        grid = np.zeros((6, 4), np.float32)
        grid[1:3] = 1
        for variant in (grid.astype(np.float64), grid.astype(bool), np.stack([grid] * 3),
                        grid[None], grid[..., None]):
            np.testing.assert_array_equal(tl_perf.engine_mask(variant), grid > 0)


if __name__ == "__main__":
    unittest.main()
