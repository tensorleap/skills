"""Tests for scripts/perf_preflight.sh, driven by a stub `leap` CLI (TL_CLI)."""
import os
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(os.path.dirname(HERE), "scripts", "perf_preflight.sh")


class PerfPreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "integration")
        os.makedirs(self.root)
        with open(os.path.join(self.root, "leap.yaml"), "w") as fh:
            fh.write("entryFile: leap_integration.py\n")

    def tearDown(self):
        self.tmp.cleanup()

    def stub_cli(self, whoami, server_info="", es_health="green"):
        path = os.path.join(self.tmp.name, "leap-stub")
        with open(path, "w") as fh:
            fh.write('#!/usr/bin/env bash\n'
                     'if [[ "$1 $2" == "auth whoami" ]]; then printf "%%s\\n" %s; exit 0; fi\n'
                     'if [[ "$1 $2" == "server info" ]]; then printf "%%s\\n" %s; exit 0; fi\n'
                     'if [[ "$1 $2" == "server tools" ]]; then printf "%%s" %s; exit 0; fi\n'
                     'exit 1\n' % (self._quote(whoami), self._quote(server_info), self._quote(es_health)))
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return path

    @staticmethod
    def _quote(lines):
        return " ".join("'%s'" % line for line in lines.splitlines()) or "''"

    def stub_df(self, pct):
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        path = os.path.join(bin_dir, "df")
        with open(path, "w") as fh:
            fh.write('#!/usr/bin/env bash\necho "Filesystem 1024-blocks Used Available Capacity Mounted"\n'
                     'echo "/dev/x 100 %d %d %d%% /"\n' % (pct, 100 - pct, pct))
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def run_gate(self, cli, root=None, disk_pct=50):
        self.stub_df(disk_pct)
        env = dict(os.environ, TL_CLI=cli, TL_SKILL_NO_UPDATE="1",
                   PATH=os.path.join(self.tmp.name, "bin") + os.pathsep + os.environ["PATH"])
        return subprocess.run(["bash", GATE, root or self.root], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_remote_authenticated_is_ready(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: a@b.c")
        self.assertEqual(self.run_gate(cli).returncode, 0)

    def test_local_server_answering_is_ready(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: a@b.c",
                            "datasetvolumes:\n  - /data")
        self.assertEqual(self.run_gate(cli).returncode, 0)

    def test_local_server_with_a_full_disk_exits_7(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: a@b.c", "port: 4589")
        proc = self.run_gate(cli, disk_pct=91)
        self.assertEqual(proc.returncode, 7, proc.stdout)
        self.assertIn("90%", proc.stdout)

    def test_local_server_with_red_elasticsearch_exits_7(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: a@b.c", "port: 4589", "red")
        proc = self.run_gate(cli)
        self.assertEqual(proc.returncode, 7, proc.stdout)
        self.assertIn("tensorleap-troubleshoot", proc.stdout)

    def test_remote_server_ignores_the_local_disk(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: a@b.c")
        self.assertEqual(self.run_gate(cli, disk_pct=95).returncode, 0)

    def test_runs_from_a_source_checkout_without_errors(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: a@b.c")
        proc = self.run_gate(cli)
        self.assertNotIn("No such file", proc.stderr)

    def test_not_authenticated_exits_3(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2")
        self.assertEqual(self.run_gate(cli).returncode, 3)

    def test_local_url_without_server_exits_6(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: a@b.c",
                            "Tensorleap is not running")
        self.assertEqual(self.run_gate(cli).returncode, 6)

    def test_missing_cli_exits_2(self):
        self.assertEqual(self.run_gate("leap-does-not-exist").returncode, 2)

    def test_missing_leap_yaml_exits_2(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: a@b.c")
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        self.assertEqual(self.run_gate(cli, root=empty).returncode, 2)


if __name__ == "__main__":
    unittest.main()
