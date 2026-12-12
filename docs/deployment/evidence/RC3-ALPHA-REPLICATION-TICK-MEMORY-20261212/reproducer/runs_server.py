"""Stand-in for GET /api/research-orchestrator/runs without limit/cursor (main.py list_runs: ``return list(matches)``).
Streams a JSON array of ``n`` ExperimentRun-shaped rows from a small template; memory stays flat in this process."""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

n, row_bytes = int(sys.argv[1]), int(sys.argv[2])


def row(i):
    run = {"record_type": "ExperimentRun", "tenant_id": "tenant-a", "strategy_spec_id": f"reg-other-{i}",
           "experiment_run": {"run_id": f"erun-{i}", "task_id": f"etask-{i}", "status": "completed",
                              "metadata": {"evaluation": "x" * row_bytes}}}
    return {"run_id": f"rrun-{i}", "task_id": f"rtask-{i}", "status": "completed", "parameters": run}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b"[")
        for i in range(n):
            self.wfile.write((b"," if i else b"") + json.dumps(row(i)).encode())
        self.wfile.write(b"]")

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", 18101), Handler).serve_forever()
