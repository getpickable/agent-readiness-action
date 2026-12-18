"""Unit tests for gate.py. No network: the CLI and the GitHub API are stubbed.

Run: python3 -m unittest discover tests -v
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gate  # noqa: E402


def finding(rule_id, status="PASS", severity="medium", **kw):
    blocking = status == "FAIL" and severity in ("high", "critical")
    return {"schema": "pickable.finding/1", "rule_id": rule_id, "rule_version": "1", "title": f"rule {rule_id}",
            "status": status, "finding_class": "deterministic", "severity": severity, "blocking": blocking,
            "observed": kw.get("observed", ""), "reproduce": ""}


def run(findings, target="https://example.com"):
    measured = sum(1 for f in findings if f["status"] not in gate.NOT_MEASURED)
    total = len(findings)
    summary = {s: sum(1 for f in findings if f["status"] == s) for s in gate.ORDER}
    summary["blocking"] = sum(1 for f in findings if f["blocking"])
    if summary["blocking"]:
        code = 1
    elif total == 0 or measured * 2 < total:
        code = 2
    else:
        code = 0
    return {"schema": gate.RUN_SCHEMA, "target": target, "mode": "local", "engine_version": "test",
            "coverage": {"checks_total": total, "checks_measured": measured}, "summary": summary,
            "exit_code": code, "findings": findings}


class FakeCli:
    """Stands in for the vendored CLI: `test` writes the given run, `diff` writes the given diff."""

    def __init__(self, current, diff=None, test_code=None):
        self.current, self.diff, self.test_code, self.calls = current, diff, test_code, []

    def __call__(self, args, timeout=600):
        self.calls.append(list(args))
        out = Path(args[args.index("--out") + 1])
        if args[0] == "test":
            if self.current is None:
                return (self.test_code or 2), "", "connection refused"
            out.write_text(json.dumps(self.current), encoding="utf-8")
            return self.current["exit_code"], "", ""
        if self.diff is not None:
            out.write_text(json.dumps(self.diff), encoding="utf-8")
            return self.diff.get("exit_code", 0), "", ""
        return 2, "", "bad baseline"


class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.summary = self.tmp / "summary.md"
        self.output = self.tmp / "output.txt"
        self.env = {"GITHUB_STEP_SUMMARY": str(self.summary), "GITHUB_OUTPUT": str(self.output)}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def gate(self, cli, *args, env=None):
        with patch.object(gate, "run_cli", cli), patch.object(gate, "verify_pyz", lambda: None), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = gate.main(["--url", "https://example.com", "--out-dir", str(self.tmp / "out"), *args],
                             env=env if env is not None else self.env)
        return code, out.getvalue()

    def outputs(self):
        return dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())

    def test_pass(self):
        code, out = self.gate(FakeCli(run([finding("A"), finding("B", "WARNING", "high")])))
        self.assertEqual(code, 0)
        self.assertIn("Passed", out)
        self.assertIn(gate.COMMENT_MARKER, self.summary.read_text(encoding="utf-8"))
        self.assertEqual(self.outputs()["conclusion"], "success")
        self.assertEqual(self.outputs()["exit-code"], "0")

    def test_blocking_fail(self):
        code, _ = self.gate(FakeCli(run([finding("A", "FAIL", "high"), finding("B")])))
        self.assertEqual(code, 1)
        self.assertEqual(self.outputs()["conclusion"], "failure")

    def test_no_fail_reports_but_exits_zero(self):
        code, _ = self.gate(FakeCli(run([finding("A", "FAIL", "critical"), finding("B")])), "--no-fail")
        self.assertEqual(code, 0)
        self.assertEqual(self.outputs()["exit-code"], "1")

    def test_low_severity_fail_does_not_block(self):
        code, _ = self.gate(FakeCli(run([finding("A", "FAIL", "low"), finding("B")])))
        self.assertEqual(code, 0)

    def test_unmeasured_is_never_a_pass(self):
        code, out = self.gate(FakeCli(run([finding("A", "UNKNOWN"), finding("B", "UNMEASURED"), finding("C")])))
        self.assertEqual(code, 2)
        self.assertEqual(self.outputs()["conclusion"], "neutral")
        self.assertIn("This is not a pass", out)

    def test_unreachable_target_is_error_and_neutral(self):
        code, out = self.gate(FakeCli(None))
        self.assertEqual(code, 2)
        self.assertEqual(self.outputs()["conclusion"], "neutral")
        self.assertIn("connection refused", out)

    def test_cli_usage_error_is_64(self):
        code, _ = self.gate(FakeCli(None, test_code=64))
        self.assertEqual(code, 64)

    def test_baseline_known_failure_passes(self):
        base = self.tmp / "baseline.json"
        base.write_text("{}", encoding="utf-8")
        current = run([finding("A", "FAIL", "high"), finding("B")])
        diff = {"schema": "pickable.diff/1", "baseline": {"target": "https://example.com"}, "new_failures": [],
                "still_failing": [{"rule_id": "A", "before_status": "FAIL", "after_status": "FAIL", "blocking": True}],
                "unchanged_pass": 1, "errors": [], "exit_code": 0}
        code, out = self.gate(FakeCli(current, diff), "--baseline", str(base))
        self.assertEqual(code, 0)
        self.assertIn("FAIL (in baseline)", out)
        self.assertEqual(self.outputs()["conclusion"], "success")

    def test_baseline_new_failure_fails(self):
        base = self.tmp / "baseline.json"
        base.write_text("{}", encoding="utf-8")
        current = run([finding("A", "FAIL", "high"), finding("B", "FAIL", "high"), finding("C")])
        diff = {"baseline": {}, "new_failures": [{"rule_id": "B", "before_status": "PASS", "after_status": "FAIL",
                                                  "blocking": True, "title": "rule B"}],
                "still_failing": [{"rule_id": "A", "blocking": True}], "errors": [], "exit_code": 1}
        code, out = self.gate(FakeCli(current, diff), "--baseline", str(base))
        self.assertEqual(code, 1)
        self.assertIn("New failure (blocking)", out)
        doc = gate.gate_doc(current, diff)
        self.assertEqual([f["rule_id"] for f in doc["findings"] if f["blocking"]], ["B"])
        self.assertEqual(doc["summary"]["blocking"], 1)

    def test_missing_or_bad_baseline_is_not_a_pass(self):
        current = run([finding("A"), finding("B")])
        code, _ = self.gate(FakeCli(current), "--baseline", str(self.tmp / "missing.json"))
        self.assertEqual(code, 2)
        bad = self.tmp / "bad.json"
        bad.write_text('{"schema": "other"}', encoding="utf-8")
        code, _ = self.gate(FakeCli(current, diff=None), "--baseline", str(bad))
        self.assertEqual(code, 2)
        self.assertEqual(self.outputs()["conclusion"], "neutral")

    def test_needs_a_target(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(["--out-dir", str(self.tmp)], env={}), 64)

    def test_cli_arguments(self):
        cli = FakeCli(run([finding("A"), finding("B")]))
        self.gate(cli, "--mcp", "https://mcp.example.com/mcp", "--timeout", "30")
        args = cli.calls[0]
        self.assertEqual(args[0], "test")
        self.assertEqual(args[args.index("--url") + 1], "https://example.com")
        self.assertEqual(args[args.index("--mcp") + 1], "https://mcp.example.com/mcp")
        self.assertEqual(args[args.index("--timeout") + 1], "30")

    def test_untrusted_text_is_neutralised(self):
        code, out = self.gate(FakeCli(run([finding("A", "FAIL", "low", observed="<img src=x> @team [x](http://e)"),
                                           finding("B")])))
        self.assertNotIn("<img", out)
        self.assertNotIn("@team", out)
        self.assertNotIn("](http", out)

    def test_works_outside_github(self):
        code, out = self.gate(FakeCli(run([finding("A"), finding("B")])), "--comment", "--check-run", env={})
        self.assertEqual(code, 0)
        self.assertIn("skipped: no github-token", out)


class GitHubReportingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, fork=False):
        event = {"pull_request": {"number": 7, "head": {"sha": "abc123", "repo": {"full_name": "o/fork" if fork else "o/r",
                                                                              "fork": fork}},
                                  "base": {"repo": {"full_name": "o/r"}}}}
        path = self.tmp / "event.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        return {"GITHUB_EVENT_PATH": str(path), "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "merge999"}

    def test_check_run_uses_head_sha_and_conclusion(self):
        sent = []
        with patch.object(gate, "api", lambda m, u, t, p=None: sent.append((m, u, p)) or {}):
            result = gate.create_check(run([finding("A", "FAIL", "high")]), "report", self.env(), "tok")
        self.assertTrue(result.startswith("created"))
        method, url, payload = sent[0]
        self.assertEqual((method, url), ("POST", "https://api.github.com/repos/o/r/check-runs"))
        self.assertEqual(payload["head_sha"], "abc123")
        self.assertEqual(payload["conclusion"], "failure")
        self.assertEqual(payload["name"], gate.CHECK_NAME)

    def test_comment_is_sticky(self):
        sent = []

        def fake(method, url, token, payload=None):
            sent.append((method, url))
            if method == "GET":
                return [{"id": 5, "body": "other"}, {"id": 9, "body": gate.COMMENT_MARKER + " old"}]
            return {}
        with patch.object(gate, "api", fake):
            self.assertEqual(gate.post_comment(gate.COMMENT_MARKER + " new", self.env(), "tok"), "updated")
        self.assertEqual(sent[-1], ("PATCH", "https://api.github.com/repos/o/r/issues/comments/9"))

    def test_fork_pr_skips_writes(self):
        with patch.object(gate, "api", side_effect=AssertionError("no API call on forks")):
            self.assertIn("fork", gate.post_comment("r", self.env(fork=True), "tok"))
            self.assertIn("fork", gate.create_check(run([finding("A")]), "r", self.env(fork=True), "tok"))

    def test_api_failure_never_raises(self):
        def boom(*a, **k):
            raise OSError("HTTP 403")
        with patch.object(gate, "api", boom):
            self.assertIn("checks: write", gate.create_check(run([finding("A")]), "r", self.env(), "tok"))
            self.assertIn("pull-requests: write", gate.post_comment("r", self.env(), "tok"))


class VendoredCliTests(unittest.TestCase):
    def test_checksum_matches(self):
        gate.verify_pyz()

    def test_tampered_cli_is_refused(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            pyz = tmp / "pickable.pyz"
            pyz.write_bytes(b"tampered")
            shutil.copy(gate.SUMS, tmp / "SHA256SUMS")
            with self.assertRaises(gate.UsageError):
                gate.verify_pyz(pyz, tmp / "SHA256SUMS")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
