import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "review_server.py")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start(d, *extra):
    port = free_port()
    p = subprocess.Popen([sys.executable, SERVER, d, "--port", str(port), *extra],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = p.stdout.readline()
    assert line.startswith("serving: http://127.0.0.1:%d/" % port), line
    return p, "http://127.0.0.1:%d" % port


def post(url, body):
    req = urllib.request.Request(url + "/verdicts", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def check_serves_page_and_saves_then_exits():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "index.html"), "w") as f:
        f.write("<!DOCTYPE html><title>t</title>")
    p, url = start(d)
    with urllib.request.urlopen(url + "/index.html", timeout=5) as r:
        assert b"<title>t</title>" in r.read()
    doc = {"task": "detection", "verdicts": [{"sample": "a", "action": "keep"}]}
    code, reply = post(url, json.dumps(doc).encode())
    assert code == 200 and reply == {"saved": 1}, (code, reply)
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0
    assert "saved: %s (1 verdicts)" % os.path.join(d, "verdicts.json") in out, out
    with open(os.path.join(d, "verdicts.json")) as f:
        assert json.load(f) == doc


def check_rejects_bad_json_and_keeps_serving():
    d = tempfile.mkdtemp()
    p, url = start(d)
    try:
        assert post(url, b"not json")[0] == 400
        assert post(url, b'{"verdicts": 3}')[0] == 400
        assert not os.path.exists(os.path.join(d, "verdicts.json"))
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()


def check_keep_overwrites_and_stays_up():
    d = tempfile.mkdtemp()
    out = os.path.join(d, "v.json")
    p, url = start(d, "--keep", "--out", out)
    try:
        post(url, b'{"verdicts": [1]}')
        post(url, b'{"verdicts": [1, 2]}')
        time.sleep(0.2)
        assert p.poll() is None
        with open(out) as f:
            assert len(json.load(f)["verdicts"]) == 2
    finally:
        p.kill()
        p.wait()


def main():
    failed = []
    for name, check in sorted(globals().items()):
        if not name.startswith("check_"):
            continue
        try:
            check()
            print(f"PASS {name}")
        except Exception as e:
            failed.append(name)
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    if failed:
        raise SystemExit(1)
    print("all checks passed")


if __name__ == "__main__":
    main()
