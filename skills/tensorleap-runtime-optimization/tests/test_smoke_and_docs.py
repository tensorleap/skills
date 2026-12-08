"""Signals that misled earlier runs: `# noqa` re-exports flagged as unused, bounded caches and
uncollected figures read as growth; and the report/skill_run command-line surface.

    python -m unittest discover -s tests -v
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_tl_perf import TL_PERF, tl_perf  # noqa: E402


class NoqaReexportTest(unittest.TestCase):
    def test_noqa_imports_are_not_reported_unused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            path = os.path.join(root, "reexports_mod.py")
            with open(path, "w") as fh:
                fh.write("import json  # noqa: F401\n"
                         "import csv  # noqa\n"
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

    def test_stopped_records_the_outcome(self):
        proc = self.run_cli("stopped", "--outcome", "integration_invalid")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("integration_invalid", proc.stdout)


if __name__ == "__main__":
    unittest.main()
