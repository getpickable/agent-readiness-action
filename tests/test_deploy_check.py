"""The CI client for deploy checks (deploy_check.py). No network."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deploy_check as client  # noqa: E402

KEY = "pk_" + "k" * 40


class FakeResponse(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(json.dumps(body).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeApi:
    def __init__(self, views, post_status=202):
        self.views = list(views)
        self.post_status = post_status
        self.requests = []

    def __call__(self, request, timeout=None):
        body = json.loads(request.data) if request.data else None
        self.requests.append((request.get_method(), request.full_url, dict(request.header_items()), body))
        if request.get_method() == "POST":
            if self.post_status != 202:
                import urllib.error
                raise urllib.error.HTTPError(request.full_url, self.post_status, "x", {},
                                             io.BytesIO(b'{"error": "no", "code": "ownership_not_verified"}'))
            return FakeResponse(202, {"id": "dc_abcdefghijkl", "status": "queued", "disposition": "queued"})
        return FakeResponse(200, self.views.pop(0))


def done(verdict, **checks):
    result = {"verdict": verdict, "checks": {"has_baseline": True, "regressions": [], "fixed": [],
                                             "unmeasured_now": [], "score_before": 80.0, "score_after": 70.0,
                                             "score_delta": -10.0, **checks},
              "agent_delta": {"regressions": [], "no_longer_verified": [], "fixed": [], "newly_blocked": []},
              "agent_status": "disabled_on_server", "scope": "Deterministic readiness checks."}
    return {"id": "dc_abcdefghijkl", "domain": "acme.com", "status": "done", "verdict": verdict, "result": result,
            "status_url": "https://pickable.test/api/deploy-checks/dc_abcdefghijkl"}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.summary = os.path.join(self.tmp, "summary.md")
        self.output = os.path.join(self.tmp, "output")
        self.env = {"PICKABLE_DEPLOY_KEY": KEY, "GITHUB_OUTPUT": self.output, "GITHUB_SHA": "c" * 40}

    def run_client(self, api, *args, env=None):
        with redirect_stdout(io.StringIO()) as out:
            code = client.main(["--domain", "acme.com", "--api", "https://pickable.test", "--summary", self.summary,
                                "--poll", "0", *args], opener=api, sleep=lambda _: None, environ=self.env if env is None else env)
        return code, out.getvalue()

    def test_regression_fails_only_with_the_flag(self):
        regressed = done("regressed", regressions=[{"check_id": "llms", "title": "llms.txt", "before": "PASS",
                                                    "after": "FAIL"}])
        api = FakeApi([{"id": "dc_abcdefghijkl", "status": "running"}, regressed])
        code, _ = self.run_client(api, "--fail-on-regression")
        self.assertEqual(code, 1)
        method, url, headers, body = api.requests[0]
        self.assertEqual((method, url), ("POST", "https://pickable.test/api/deploy-checks"))
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual((body["domain"], body["commit_sha"], body["source"]), ("acme.com", "c" * 40, "api"))
        summary = Path(self.summary).read_text()
        self.assertIn("Verdict: **regressed**", summary)
        self.assertIn("| llms.txt | PASS | FAIL |", summary)
        self.assertIn("Details: https://pickable.test/api/deploy&#95;checks/dc&#95;abcdefghijkl".replace("deploy&#95;checks", "deploy-checks"), summary)
        self.assertIn("verdict=regressed", Path(self.output).read_text())
        self.assertEqual(self.run_client(FakeApi([regressed]))[0], 0)

    def test_relayed_text_cannot_inject_markdown(self):
        evil = done("regressed", regressions=[{"check_id": "x", "title": "[click](https://evil.example) @team <img>",
                                               "before": "PASS", "after": "FAIL"}])
        self.run_client(FakeApi([evil]))
        summary = Path(self.summary).read_text()
        self.assertNotIn("](http", summary)
        self.assertNotIn("@team", summary)
        self.assertNotIn("<img>", summary)

    def test_ok_and_warning_pass(self):
        self.assertEqual(self.run_client(FakeApi([done("ok")]))[0], 0)
        code, out = self.run_client(FakeApi([done("warning", unmeasured_now=[
            {"check_id": "mcp", "title": "MCP", "before": "PASS", "after": "UNKNOWN"}])]), "--fail-on-regression")
        self.assertEqual(code, 0)
        self.assertIn("not counted as failures", Path(self.summary).read_text())

    def test_refusal_and_missing_key(self):
        self.assertEqual(self.run_client(FakeApi([], post_status=403))[0], 2)
        self.assertEqual(self.run_client(FakeApi([]), env={})[0], 64)

    def test_timeout_is_a_warning_unless_asked(self):
        running = {"id": "dc_abcdefghijkl", "status": "running", "domain": "acme.com"}
        self.assertEqual(self.run_client(FakeApi([running] * 50), "--timeout", "0")[0], 0)
        self.assertEqual(self.run_client(FakeApi([running] * 50), "--timeout", "0", "--fail-on-timeout")[0], 2)

    def test_github_deployment_status_event(self):
        event = os.path.join(self.tmp, "event.json")

        def write(state, environment):
            with open(event, "w") as handle:
                json.dump({"deployment_status": {"state": state, "environment": environment,
                                                 "environment_url": "https://acme.com"},
                           "deployment": {"sha": "d" * 40, "ref": "main", "id": 7, "environment": environment}},
                          handle)
        write("success", "Preview")
        api = FakeApi([])
        self.assertEqual(self.run_client(api, "--github-event", event)[0], 0)
        self.assertEqual(api.requests, [])  # a preview deploy starts nothing
        write("failure", "production")
        self.assertEqual(self.run_client(FakeApi([]), "--github-event", event)[0], 0)
        write("success", "production")
        api = FakeApi([done("ok")])
        self.assertEqual(self.run_client(api, "--github-event", event)[0], 0)
        body = api.requests[0][3]
        self.assertEqual((body["source"], body["commit_sha"], body["deploy_id"], body["environment"]),
                         ("github", "d" * 40, "7", "production"))


if __name__ == "__main__":
    unittest.main()
