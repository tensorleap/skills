#!/usr/bin/env python3
"""Serve a label review page and save the verdicts it sends back.

    python3 review_server.py DIR [--port 8765] [--out FILE] [--keep]

Serves DIR (the review page and its images) on 127.0.0.1 only. The page's
Finish button POSTs its verdict JSON to /verdicts; the server checks that it
parses, writes it to FILE (default DIR/verdicts.json, replaced atomically),
prints `saved: <path> (<n> verdicts)` and exits, unless --keep is given
(then it keeps serving and each Finish overwrites the file).

Prints `serving: http://127.0.0.1:<port>/` once it listens. Exit 0 after a
save, 2 on bad arguments, 3 when the port is taken. Stdlib only.
"""

import argparse
import functools
import http.server
import json
import os
import sys
import tempfile
import threading

MAX_BODY = 64 * 1024 * 1024


def save_verdicts(body, out_path):
    """Parse the posted JSON, check its shape, write it atomically. Returns the count."""
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), list):
        raise ValueError("expected an object with a 'verdicts' list")
    out_dir = os.path.dirname(os.path.abspath(out_path))
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".verdicts-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, out_path)
    return len(data["verdicts"])


class Handler(http.server.SimpleHTTPRequestHandler):
    out_path = None
    keep = False
    on_saved = None

    def log_message(self, *args):  # keep stdout for the machine-readable lines
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _reply(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path.rstrip("/") != "/verdicts":
            return self._reply(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._reply(400, {"error": "empty or too large"})
        try:
            n = save_verdicts(self.rfile.read(length), self.out_path)
        except (ValueError, UnicodeDecodeError) as e:
            return self._reply(400, {"error": str(e)})
        self._reply(200, {"saved": n})
        print("saved: %s (%d verdicts)" % (self.out_path, n), flush=True)
        if not self.keep and self.on_saved:
            self.on_saved()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dir")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    if not os.path.isdir(args.dir):
        print("error: not a directory: %s" % args.dir, file=sys.stderr)
        return 2
    out = os.path.abspath(args.out or os.path.join(args.dir, "verdicts.json"))

    handler = functools.partial(Handler, directory=os.path.abspath(args.dir))
    Handler.out_path, Handler.keep = out, args.keep
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    except OSError as e:
        print("error: port %d: %s" % (args.port, e), file=sys.stderr)
        return 3
    Handler.on_saved = staticmethod(
        lambda: threading.Thread(target=server.shutdown, daemon=True).start())
    print("serving: http://127.0.0.1:%d/" % server.server_address[1], flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
