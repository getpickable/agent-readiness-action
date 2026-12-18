"""A stand-in for Pickable's deploy-check API, for the self-test workflow and local runs (stdlib only).

python3 tests/fake_pickable.py PORT SCENARIO   # SCENARIO: regressed | ok | warning
Accepts the key in FAKE_PICKABLE_KEY. The domain refused.example answers 403 ownership_not_verified, like
the real server does for a site whose ownership is not verified. Each check reports "running" once, then done.
"""
import http.server
import json
import os
import sys

PORT, SCENARIO = int(sys.argv[1]), sys.argv[2]
KEY = os.environ.get("FAKE_PICKABLE_KEY", "")
CHECKS = {}


def result(domain):
    regressions = [{"check_id": "llms_txt", "title": "llms.txt", "before": "PASS", "after": "FAIL"}] \
        if SCENARIO == "regressed" else []
    unmeasured = [{"check_id": "mcp", "title": "MCP server card", "before": "PASS", "after": "UNKNOWN"}] \
        if SCENARIO == "warning" else []
    return {"verdict": SCENARIO, "checks": {"has_baseline": True, "score_before": 82.0, "score_after": 74.0,
                                            "score_delta": -8.0, "regressions": regressions, "fixed": [],
                                            "unmeasured_now": unmeasured},
            "agent_delta": {"regressions": [], "no_longer_verified": [], "fixed": [], "newly_blocked": []},
            "agent_status": "ran", "usage": {"model_calls": 0},
            "scope": f"Deterministic readiness checks of https://{domain}/ (self-test server)."}


class Handler(http.server.BaseHTTPRequestHandler):
    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self.send_json(401, {"error": "A valid workspace agent key is required.", "code": "invalid_agent_key"})
            return False
        return True

    def do_POST(self):
        if self.path != "/api/deploy-checks" or not self.authorized():
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("domain") == "refused.example":
            self.send_json(403, {"error": "Verify that you own this site first.", "code": "ownership_not_verified"})
            return
        check_id = f"dc_selftest{len(CHECKS):06d}"
        CHECKS[check_id] = {"domain": body["domain"], "polls": 0, "request": body}
        print(json.dumps({"received": body}), flush=True)
        self.send_json(202, {"id": check_id, "domain": body["domain"], "status": "queued", "disposition": "queued"})

    def do_GET(self):
        if not self.authorized():
            return
        check_id = self.path.rsplit("/", 1)[-1]
        check = CHECKS.get(check_id)
        if check is None:
            self.send_json(404, {"error": "Not found.", "code": "not_found"})
            return
        check["polls"] += 1
        view = {"id": check_id, "domain": check["domain"], "status": "running" if check["polls"] == 1 else "done"}
        if view["status"] == "done":
            view.update(verdict=SCENARIO, result=result(check["domain"]))
        self.send_json(200, view)

    def log_message(self, *_):
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
