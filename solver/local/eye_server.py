"""One process that keeps the local models (SigLIP + DINOv2) loaded and
answers puzzle rounds for several solves at once.

Each solve (solver/hcaptcha_solve.py --eye-server URL) drives its own browser
tab with hcaptcha-challenger and sends every round's screenshot here instead
of loading the models itself (about 3 GB and 16 s per solve). The models run
one round at a time (LocalSolver.gpu); the brain calls to the LLM gateway run
in parallel.

  python eye_server.py --port 8731 --eye siglip --log-dir data/solver-cache/local

  POST /solve  {"image": ".../x_challenge_view.png", "prompt": "...", "request_type": "image_label_binary"}
            -> {"kind", "view": [w, h], "objects": [[x0, y0, x1, y1], ...], "pick": [...], "rec": {...}}
  GET /health -> {"ok": true, "eye": "siglip"}

Prints {"event": "ready", "port": N} on stdout once the models are loaded.
Listens on 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from solve import LocalSolver  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--eye", default="siglip", choices=["siglip", "dinov2", "qwen-vl"])
    ap.add_argument("--log-dir", default=str(HERE.parents[1] / "data" / "solver-cache" / "local"))
    args = ap.parse_args()

    solver = LocalSolver(eye=args.eye, log_dir=Path(args.log_dir))
    solver.warm()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"ok": True, "eye": args.eye})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/solve":
                return self._send(404, {"error": "not found"})
            try:
                job = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
                solver.warm()  # re-checks the gateway in the background when its state is old
                ch, pick, rec = solver.solve_round(Path(job["image"]), job["prompt"], job["request_type"])
                self._send(200, {"kind": ch.kind, "view": [ch.view.width, ch.view.height],
                                 "objects": [list(map(int, o.box)) for o in ch.objects], "pick": pick, "rec": rec})
            except Exception as err:  # one bad round never stops the server
                self._send(500, {"error": f"{type(err).__name__}: {err}"[:300]})

        def log_message(self, *a):  # quiet
            pass

    def exit_with_parent():
        # the Node server holds our stdin open; when it goes away, so do we
        sys.stdin.read()
        os._exit(0)

    threading.Thread(target=exit_with_parent, daemon=True).start()

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(json.dumps({"event": "ready", "port": srv.server_address[1]}), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
