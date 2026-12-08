"""Signals that misled earlier runs: `# noqa` re-exports flagged as unused, bounded caches and
uncollected figures read as growth; and the report/skill_run command-line surface.

    python -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_tl_perf import TL_PERF, SyntheticEnv, tl_perf  # noqa: E402
from test_memory import FAST, HAS_MPL, user_memory  # noqa: E402


class NoqaReexportTest(unittest.TestCase):
    def test_noqa_imports_are_not_reported_unused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            path = os.path.join(root, "reexports_mod.py")
            with open(path, "w") as fh:
                fh.write("import json  # noqa: F401\n"
                         "import csv  # noqa\n"
                         "import shlex  # NOQA: f401\n"
                         "from os import (  # noqa: F401\n    sep,\n)\n"
                         "import string  # noqa: E402\n"
                         "import textwrap\n")
            spec = importlib.util.spec_from_file_location("reexports_mod", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            sys.modules["reexports_mod"] = mod
            try:
                names = {i["name"] for i in tl_perf._static_unused_imports(root)}
            finally:
                del sys.modules["reexports_mod"]
        self.assertEqual(names, {"string", "textwrap"})


class GrowthSignalTest(unittest.TestCase):
    def test_object_counts_ignore_garbage_waiting_for_the_collector(self):
        class Figure(object):       # a cycle the collector frees: not held
            pass
        Figure.__module__ = "matplotlib.figure"
        for _ in range(5):
            f = Figure()
            f.self = f
        del f
        self.assertNotIn("Figure", tl_perf._object_counts())


class GrowthByStageTest(unittest.TestCase):
    """One memory pass with a bounded cache, a session loaded per encoder call and a figure
    left open per visualizer call: growth is judged in the second half of each stage."""

    @classmethod
    def setUpClass(cls):
        cls.synth = SyntheticEnv()
        env = dict(SYNTH_MEM_BOUNDED="30", SYNTH_SESSION_LEAK="1")   # 30: full before mid-pass, above the growth bar
        if HAS_MPL:
            env["SYNTH_MEM_FIG"] = "1"
        cls.proc = cls.synth.run("profile", *FAST, **env)
        cls.m8 = {f["path"]: f for f in user_memory(cls.synth)["findings"] if f["class"] == "M8"} \
            if cls.proc.returncode == 0 else {}

    @classmethod
    def tearDownClass(cls):
        cls.synth.close()

    def test_profile_ran(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stderr[-3000:])

    def test_a_cache_that_filled_and_stopped_is_not_growth(self):
        self.assertFalse([p for p in self.m8 if p.endswith("BOUNDED")], self.m8)

    def test_a_session_loaded_per_encoder_call_is_reported(self):
        self.assertIn("InferenceSession", self.m8)
        self.assertIn("generation", self.m8["InferenceSession"]["detail"])

    @unittest.skipUnless(HAS_MPL, "matplotlib not installed")
    def test_a_figure_left_open_per_visualizer_call_is_reported(self):
        self.assertIn("Figure", self.m8)
        self.assertIn("visualizers", self.m8["Figure"]["detail"])


class CommandLineTest(unittest.TestCase):
    def run_cli(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, TL_DISABLE_ANALYTICS="1")
            return subprocess.run([sys.executable, TL_PERF] + list(args) + ["--root", tmp],
                                  capture_output=True, text=True, timeout=120, env=env)

    def test_report_accepts_visualized_samples(self):
        proc = self.run_cli("report", "--visualized-samples", "1000")
        self.assertNotIn("unrecognized arguments", proc.stderr)
        self.assertEqual(proc.returncode, tl_perf.EXIT_BAD_REPORT)      # no report.json here

    def test_visualized_samples_reach_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "report.json")
            with open(src, "w") as fh:
                json.dump({"summary": "x"}, fh)
            seen = {}

            def render(doc, _out):
                seen.update(doc)
                return "# r\n"
            saved = (tl_perf.validate_report, tl_perf._perf_online, tl_perf.render_report, tl_perf._report_html)
            tl_perf.validate_report = lambda doc: []
            tl_perf._perf_online = lambda: SimpleNamespace(validate_online=lambda doc, out: [])
            tl_perf.render_report = render
            tl_perf._report_html = lambda: SimpleNamespace(write_html=lambda *a, **k: os.path.join(tmp, "r.html"))
            try:
                code = tl_perf.cmd_report(SimpleNamespace(root=tmp, out=tmp, input=src, visualized_samples=1000))
            finally:
                (tl_perf.validate_report, tl_perf._perf_online, tl_perf.render_report, tl_perf._report_html) = saved
            with open(src) as fh:
                stored = json.load(fh)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("visualized_samples"), 1000)
        self.assertEqual(stored.get("visualized_samples"), 1000)

    def test_stopped_records_the_outcome(self):
        proc = self.run_cli("stopped", "--outcome", "integration_invalid")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("integration_invalid", proc.stdout)


if __name__ == "__main__":
    unittest.main()
