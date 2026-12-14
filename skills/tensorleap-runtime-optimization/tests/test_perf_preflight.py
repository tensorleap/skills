"""Tests for scripts/perf_preflight.sh, driven by a stub `leap` CLI (TL_CLI)."""
import os
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL = "API Url: http://localhost:4589/api/v2\nUser email: tester"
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

    def stub_cli(self, whoami, server_info="", es_health="green", kubectl_ok=True, pod_disk_pct=None):
        """A fake `leap`: every call is logged to calls.log; `server tools kubectl` answers the
        Elasticsearch health and, for `exec`, a df line from the Elasticsearch pod."""
        path = os.path.join(self.tmp.name, "leap-stub")
        self.calls = os.path.join(self.tmp.name, "calls.log")
        pod_df = ("Filesystem 1024-blocks Used Available Capacity Mounted\n/dev/y 100 %d %d %d%% /data"
                  % (pod_disk_pct, 100 - pod_disk_pct, pod_disk_pct)) if pod_disk_pct is not None else ""
        with open(path, "w") as fh:
            fh.write('#!/usr/bin/env bash\n'
                     'echo "$*" >> %s\n'
                     'if [[ "$1 $2" == "auth whoami" ]]; then printf "%%s\\n" %s; exit 0; fi\n'
                     'if [[ "$1 $2" == "server info" ]]; then printf "%%s\\n" %s; exit 0; fi\n'
                     'if [[ "$1 $2" == "server tools" ]]; then\n'
                     '  %s\n'
                     '  if [[ " $* " == *" exec "* ]]; then printf "%%b\\n" %s; exit 0; fi\n'
                     '  printf "%%s" %s; exit 0\n'
                     'fi\n'
                     'exit 1\n' % (self.calls, self._quote(whoami), self._quote(server_info),
                                   "" if kubectl_ok else 'echo "kubectl: not found" >&2; exit 127',
                                   "'%s'" % pod_df, self._quote(es_health)))
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return path

    @staticmethod
    def _quote(lines):
        return " ".join("'%s'" % line for line in lines.splitlines()) or "''"

    def stub_df(self, pct):
        """A fake df on PATH that logs the path it was asked about to df.log."""
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        path = os.path.join(bin_dir, "df")
        self.df_log = os.path.join(self.tmp.name, "df.log")
        with open(path, "w") as fh:
            fh.write('#!/usr/bin/env bash\necho "${@: -1}" >> %s\n'
                     'echo "Filesystem 1024-blocks Used Available Capacity Mounted"\n'
                     'echo "/dev/x 100 %d %d %d%% /"\n' % (self.df_log, pct, 100 - pct, pct))
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def make_install(self, name):
        """A directory that looks like a server data dir (it holds manifests/params.yaml)."""
        d = os.path.join(self.tmp.name, name)
        os.makedirs(os.path.join(d, "manifests"))
        open(os.path.join(d, "manifests", "params.yaml"), "w").close()
        return d

    def run_gate(self, cli, root=None, disk_pct=50, data_dir="default", **extra_env):
        self.stub_df(disk_pct)
        home = os.path.join(self.tmp.name, "home")
        os.makedirs(home, exist_ok=True)
        env = dict(os.environ, TL_CLI=cli, TL_SKILL_NO_UPDATE="1", HOME=home,
                   _TL_PROFILE_D=os.path.join(self.tmp.name, "no-profile.sh"),
                   PATH=os.path.join(self.tmp.name, "bin") + os.pathsep + os.environ["PATH"])
        env.pop("TL_DATA_DIR", None)
        env.pop("TL_SKIP_LOCAL_CHECKS", None)
        if data_dir == "default":
            data_dir = self.make_install("data") if not os.path.isdir(os.path.join(self.tmp.name, "data")) \
                else os.path.join(self.tmp.name, "data")
        if data_dir:
            env["TL_DATA_DIR"] = data_dir
        env.update(extra_env)
        return subprocess.run(["bash", GATE, root or self.root], env=env,
                              capture_output=True, text=True, timeout=60)

    def logged(self, path):
        if not os.path.exists(path):
            return ""
        with open(path) as fh:
            return fh.read()

    def test_remote_authenticated_is_ready(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: tester")
        self.assertEqual(self.run_gate(cli).returncode, 0)

    def test_local_server_answering_is_ready(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: tester",
                            "datasetvolumes:\n  - /data")
        self.assertEqual(self.run_gate(cli).returncode, 0)

    def test_local_server_with_a_full_disk_exits_14(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: tester", "port: 4589")
        proc = self.run_gate(cli, disk_pct=91)
        self.assertEqual(proc.returncode, 14, proc.stdout)
        self.assertIn("90%", proc.stdout)

    def test_local_server_with_red_elasticsearch_exits_14(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: tester", "port: 4589", "red")
        proc = self.run_gate(cli)
        self.assertEqual(proc.returncode, 14, proc.stdout)
        self.assertIn("tensorleap-troubleshoot", proc.stdout)

    def test_remote_server_ignores_the_local_disk(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: tester")
        self.assertEqual(self.run_gate(cli, disk_pct=95).returncode, 0)

    def test_runs_from_a_source_checkout_without_errors(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: tester")
        proc = self.run_gate(cli)
        self.assertNotIn("No such file", proc.stderr)

    def test_not_authenticated_exits_3(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2")
        self.assertEqual(self.run_gate(cli).returncode, 3)

    def test_local_url_without_server_exits_6(self):
        cli = self.stub_cli("API Url: http://localhost:4589/api/v2\nUser email: tester",
                            "Tensorleap is not running")
        self.assertEqual(self.run_gate(cli).returncode, 6)

    def test_missing_cli_exits_2(self):
        self.assertEqual(self.run_gate("leap-does-not-exist").returncode, 2)

    def test_missing_leap_yaml_exits_2(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: tester")
        empty = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty)
        self.assertEqual(self.run_gate(cli, root=empty).returncode, 2)

    def test_disk_check_uses_the_data_dir_leap_uses(self):
        # $TL_DATA_DIR without an install is passed over; the leap config's data_dir holds one.
        install = self.make_install("from-config")
        home = os.path.join(self.tmp.name, "home", ".config", "tensorleap")
        os.makedirs(home)
        with open(os.path.join(home, "config.yaml"), "w") as fh:
            fh.write("data_dir: %s\n" % install)
        cli = self.stub_cli(LOCAL, "port: 4589")
        proc = self.run_gate(cli, data_dir=os.path.join(self.tmp.name, "not-an-install"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.logged(self.df_log).split(), [install])
        self.assertIn(install, proc.stdout)

    def test_data_dir_not_on_this_host_asks_the_elasticsearch_pod(self):
        cli = self.stub_cli(LOCAL, "port: 4589", pod_disk_pct=92)
        proc = self.run_gate(cli, data_dir=None, _TL_DEFAULT_DATA_DIR=os.path.join(self.tmp.name, "absent"))
        self.assertEqual(proc.returncode, 14, proc.stdout)
        self.assertIn("Elasticsearch data volume", proc.stdout)
        self.assertIn("exec tl-elasticsearch-es-master-0 -- df -P /usr/share/elasticsearch/data",
                      self.logged(self.calls))

    def test_the_elasticsearch_pod_disk_is_preferred_when_kubectl_answers(self):
        cli = self.stub_cli(LOCAL, "port: 4589", pod_disk_pct=93)
        proc = self.run_gate(cli, disk_pct=10)          # the host's data dir has room
        self.assertEqual(proc.returncode, 14, proc.stdout)
        self.assertIn("Elasticsearch data volume", proc.stdout)
        self.assertEqual(self.logged(self.df_log), "")

    def test_kubectl_failing_skips_and_stays_ready(self):
        cli = self.stub_cli(LOCAL, "port: 4589", kubectl_ok=False)
        proc = self.run_gate(cli, data_dir=None)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("[SKIP] Elasticsearch", proc.stdout)

    def test_skip_local_checks(self):
        cli = self.stub_cli(LOCAL, "port: 4589", "red")
        proc = self.run_gate(cli, disk_pct=95, TL_SKIP_LOCAL_CHECKS="1")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("server tools", self.logged(self.calls))
        self.assertEqual(self.logged(self.df_log), "")

    def test_remote_server_never_calls_server_tools(self):
        cli = self.stub_cli("API Url: https://tl.example.com/api/v2\nUser email: tester", es_health="red")
        self.assertEqual(self.run_gate(cli, disk_pct=95).returncode, 0)
        self.assertNotIn("server tools", self.logged(self.calls))
        self.assertEqual(self.logged(self.df_log), "")


if __name__ == "__main__":
    unittest.main()
