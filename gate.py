#!/usr/bin/env python3
"""Pickable agent-readiness gate for CI.

Runs the vendored Pickable CLI (vendor/pickable.pyz) against one site and/or MCP endpoint,
optionally compares the run with a committed baseline, and reports the result:

- Markdown report on stdout and in $GITHUB_STEP_SUMMARY (no token needed),
- the pickable.run/1 JSON (and pickable.diff/1 with a baseline) written to --out-dir,
- with a token: a sticky pull request comment and a "Pickable / Agent readiness" check run.

Exit codes are the CLI's: 0 pass, 1 blocking (with a baseline: new blocking) finding,
2 not enough measured (never a pass), 64 usage error. With --no-fail the gate always exits 0
after reporting. Reporting never changes the exit code.

Standard library only. Works outside GitHub too: every GitHub step is skipped when its
environment variables are missing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
PYZ = HERE / "vendor" / "pickable.pyz"
SUMS = HERE / "vendor" / "SHA256SUMS"
RUN_SCHEMA = "pickable.run/1"
EXIT_OK, EXIT_BLOCKING, EXIT_UNMEASURED, EXIT_USAGE = 0, 1, 2, 64
CHECK_NAME = "Pickable / Agent readiness"
COMMENT_MARKER = "<!-- pickable-agent-readiness-gate -->"
SUMMARY_LIMIT = 60000
TITLE_LIMIT = 250
HTTP_TIMEOUT = 20
NOT_MEASURED = ("UNKNOWN", "UNMEASURED", "ERROR")
ORDER = {"FAIL": 0, "ERROR": 1, "WARNING": 2, "UNKNOWN": 3, "UNMEASURED": 4, "NA": 5, "PASS": 6}
VERDICT = {
    EXIT_OK: "Passed: no blocking finding, and at least half of the checks were measured.",
    EXIT_BLOCKING: "Failed: at least one blocking finding (a FAIL with severity high or critical).",
    EXIT_UNMEASURED: "Not measured: less than half of the checks could be measured. This is not a pass.",
}
DIFF_VERDICT = {
    EXIT_OK: "Passed: no new blocking finding compared with the baseline.",
    EXIT_BLOCKING: "Failed: new blocking finding(s) compared with the baseline.",
    EXIT_UNMEASURED: "Not measured: the run could not be compared with the baseline. This is not a pass.",
}
SCOPE_NOTE = ("These are deterministic rule checks: the same responses give the same result. They cover only "
              "the listed rules. They do not show that a real agent completes a task on the site, and they do "
              "not predict rankings, AI referrals or revenue.")


class UsageError(Exception):
    pass


# -- running the CLI -------------------------------------------------------------------------

def verify_pyz(pyz: Path = PYZ, sums: Path = SUMS) -> None:
    """Refuse to run a CLI whose bytes do not match the checksum committed next to it."""
    expected = ""
    for line in sums.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == pyz.name:
            expected = parts[0].lower()
    actual = hashlib.sha256(pyz.read_bytes()).hexdigest()
    if not expected or actual != expected:
        raise UsageError(f"{pyz.name} does not match {sums.name}; refusing to run it")


def run_cli(args: Sequence[str], timeout: int = 600) -> Tuple[int, str, str]:
    proc = subprocess.run([sys.executable, "-I", str(PYZ), *args], capture_output=True, text=True,
                          timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# -- shaping the result ----------------------------------------------------------------------

def gate_doc(current: Mapping[str, Any], diff: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The run that is reported. With a baseline, only new blocking failures stay blocking."""
    doc = json.loads(json.dumps(current))
    if diff is None:
        return doc
    new_blocking = {i.get("rule_id") for i in diff.get("new_failures") or [] if i.get("blocking")}
    for f in doc.get("findings") or []:
        if f.get("blocking") and f.get("rule_id") not in new_blocking:
            f["blocking"] = False
            f["baseline_known"] = True
    summary = dict(doc.get("summary") or {})
    summary["blocking"] = sum(1 for f in doc.get("findings") or [] if f.get("blocking"))
    doc["summary"] = summary
    doc["exit_code"] = diff.get("exit_code", EXIT_UNMEASURED)
    if diff.get("errors"):
        cov = dict(doc.get("coverage") or {})
        cov["checks_measured"] = 0
        doc["coverage"] = cov
    return doc


def error_doc(target: str, reason: str) -> Dict[str, Any]:
    finding = {"schema": "pickable.finding/1", "rule_id": "PCK-GATE-000", "rule_version": "1",
               "title": "Target could be checked", "status": "ERROR", "finding_class": "deterministic",
               "severity": "info", "blocking": False, "expected": "", "observed": reason, "evidence": [],
               "reproduce": ""}
    return {"schema": RUN_SCHEMA, "target": target, "mode": "ci", "engine_version": "",
            "coverage": {"checks_total": 1, "checks_measured": 0, "ratio": 0.0},
            "summary": {"ERROR": 1, "blocking": 0}, "exit_code": EXIT_UNMEASURED, "findings": [finding]}


def conclusion_for(doc: Mapping[str, Any]) -> str:
    """failure if anything blocks; neutral when too little was measured; never success unmeasured."""
    if any(f.get("blocking") for f in doc.get("findings") or []):
        return "failure"
    if doc.get("exit_code") == EXIT_UNMEASURED:
        return "neutral"
    cov = doc.get("coverage") or {}
    total, measured = int(cov.get("checks_total") or 0), int(cov.get("checks_measured") or 0)
    if total == 0 or measured * 2 < total:
        return "neutral"
    return "success"


def md_cell(value: Any, limit: int = 120) -> str:
    """Neutralise untrusted text for a Markdown table cell (no links, mentions or HTML)."""
    text = " ".join(str(value if value is not None else "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    for ch, rep in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("|", "&#124;"), ("`", "&#96;"),
                    ("[", "&#91;"), ("]", "&#93;"), ("@", "&#64;"), ("*", "&#42;"), ("_", "&#95;"),
                    ("!", "&#33;")):
        text = text.replace(ch, rep)
    return text


def check_title(doc: Mapping[str, Any]) -> str:
    conclusion = conclusion_for(doc)
    findings = doc.get("findings") or []
    cov = doc.get("coverage") or {}
    measured, total = cov.get("checks_measured", 0), cov.get("checks_total", 0)
    if conclusion == "failure":
        blocking = [f for f in findings if f.get("blocking")]
        title = f"failed: {blocking[0].get('rule_id')} {blocking[0].get('title')}"
        if len(blocking) > 1:
            title += f" (+{len(blocking) - 1} more blocking)"
    elif conclusion == "neutral":
        title = f"not enough measured: {measured}/{total} checks; no pass is reported"
    else:
        warnings = sum(1 for f in findings if f.get("status") in ("WARNING", "FAIL"))
        title = f"no blocking finding: {measured}/{total} checks measured"
        if warnings:
            title += f", {warnings} non-blocking FAIL/WARNING"
    title = " ".join(title.split())
    return title if len(title) <= TITLE_LIMIT else title[: TITLE_LIMIT - 1] + "…"


def findings_markdown(doc: Mapping[str, Any]) -> str:
    findings = sorted(doc.get("findings") or [], key=lambda f: (not f.get("blocking"),
                                                                ORDER.get(f.get("status"), 9),
                                                                str(f.get("rule_id"))))
    cov = doc.get("coverage") or {}
    s = doc.get("summary") or {}
    lines = ["### Findings", "",
             f"Coverage: {cov.get('checks_measured', 0)} of {cov.get('checks_total', 0)} checks measured. "
             f"Blocking: {s.get('blocking', 0)}. FAIL {s.get('FAIL', 0)}, WARNING {s.get('WARNING', 0)}, "
             f"UNKNOWN {s.get('UNKNOWN', 0)}, UNMEASURED {s.get('UNMEASURED', 0)}, ERROR {s.get('ERROR', 0)}, "
             f"NA {s.get('NA', 0)}, PASS {s.get('PASS', 0)}.",
             "",
             "Only a FAIL with severity high or critical blocks. UNKNOWN, UNMEASURED, ERROR and WARNING are "
             "never counted as FAIL, and a check that could not be measured is never a PASS.",
             "",
             "| Rule | Status | Severity | Finding | Observed |",
             "| :--- | :--- | :--- | :--- | :--- |"]
    for f in findings:
        status = f.get("status")
        if f.get("blocking"):
            status = f"{status} (blocking)"
        elif f.get("baseline_known"):
            status = f"{status} (in baseline)"
        lines.append(f"| {md_cell(f.get('rule_id'), 20)} | {md_cell(status, 30)} | {md_cell(f.get('severity'), 10)} "
                     f"| {md_cell(f.get('title'))} | {md_cell(f.get('observed'), 160)} |")
    return "\n".join(lines) + "\n"


def diff_markdown(diff: Mapping[str, Any]) -> str:
    base = diff.get("baseline") or {}
    lines = ["### Compared with the baseline", "",
             f"Baseline: {md_cell(base.get('target'))} ({md_cell(base.get('finished_at'))}). Only a blocking "
             "finding that is new compared with the baseline fails the gate.", ""]
    if diff.get("errors"):
        lines.append("Cannot compare: " + md_cell("; ".join(map(str, diff["errors"])), 400))
        return "\n".join(lines) + "\n"
    lines += ["| Change | Rule | Before | After | Finding |", "| :--- | :--- | :--- | :--- | :--- |"]
    labels = (("new_failures", "New failure"), ("fixed", "Fixed"), ("still_failing", "Still failing"),
              ("became_unmeasured", "Not measured now"), ("newly_measured", "Newly measured"),
              ("other_changes", "Changed"))
    rows = 0
    for key, label in labels:
        for item in diff.get(key) or []:
            tag = f"{label} (blocking)" if key == "new_failures" and item.get("blocking") else label
            lines.append(f"| {md_cell(tag, 30)} | {md_cell(item.get('rule_id'), 20)} | "
                         f"{md_cell(item.get('before_status') or '-', 12)} | {md_cell(item.get('after_status') or '-', 12)} "
                         f"| {md_cell(item.get('title'))} |")
            rows += 1
    if not rows:
        lines.append("| No change | - | - | - | - |")
    lines += ["", f"Unchanged PASS: {int(diff.get('unchanged_pass') or 0)}."]
    for note in diff.get("notes") or []:
        lines += ["", "Note: " + md_cell(note, 400)]
    return "\n".join(lines) + "\n"


def report_markdown(doc: Mapping[str, Any], diff: Optional[Mapping[str, Any]]) -> str:
    code = doc.get("exit_code", EXIT_UNMEASURED)
    verdict = (DIFF_VERDICT if diff is not None else VERDICT).get(code, VERDICT[EXIT_UNMEASURED])
    parts = [COMMENT_MARKER, "## Pickable agent-readiness gate", "",
             f"Target: {md_cell(doc.get('target'))}. Engine {md_cell(doc.get('engine_version') or 'n/a')}.", "",
             f"**{verdict}**", "", SCOPE_NOTE, ""]
    if diff is not None:
        parts.append(diff_markdown(diff))
    parts.append(findings_markdown(doc))
    return "\n".join(parts)


def truncate(text: str, limit: int = SUMMARY_LIMIT) -> str:
    if len(text) <= limit:
        return text
    note = "\n\n> Truncated to stay under the GitHub limit. The job summary and the run JSON keep everything.\n"
    cut = text.rfind("\n", 0, limit - len(note))
    return text[: cut if cut > limit // 2 else limit - len(note)] + note


# -- GitHub reporting (each step optional; never changes the exit code) ----------------------

def _event(env: Mapping[str, str]) -> Dict[str, Any]:
    path = env.get("GITHUB_EVENT_PATH")
    if not path:
        return {}
    data = load_json(Path(path))
    return data or {}


def pull_request(env: Mapping[str, str]) -> Dict[str, Any]:
    pr = _event(env).get("pull_request")
    return pr if isinstance(pr, dict) else {}


def head_sha(env: Mapping[str, str]) -> str:
    head = pull_request(env).get("head")
    sha = str(head.get("sha") or "").strip() if isinstance(head, dict) else ""
    return sha or str(env.get("GITHUB_SHA") or "").strip()


def is_fork_pr(env: Mapping[str, str]) -> bool:
    pr = pull_request(env)
    head_repo = (pr.get("head") or {}).get("repo") if isinstance(pr.get("head"), dict) else None
    base_repo = (pr.get("base") or {}).get("repo") if isinstance(pr.get("base"), dict) else None
    if not isinstance(head_repo, dict):
        return False
    if head_repo.get("fork") is True:
        return True
    return bool(isinstance(base_repo, dict) and base_repo.get("full_name")
                and head_repo.get("full_name") != base_repo.get("full_name"))


def api(method: str, url: str, token: str, payload: Optional[Mapping[str, Any]] = None) -> Any:
    if urlsplit(url).scheme != "https":
        raise OSError("GitHub API URL must be https")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
        "Content-Type": "application/json", "User-Agent": "pickable-agent-readiness-action",
        "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        body = resp.read()
    return json.loads(body or b"null")


def post_comment(report: str, env: Mapping[str, str], token: str) -> str:
    pr = pull_request(env)
    number, repo = pr.get("number"), env.get("GITHUB_REPOSITORY", "")
    if not number or not repo:
        return "skipped: not a pull request event"
    if is_fork_pr(env):
        return "skipped: pull request from a fork (read-only token); see the job summary"
    base = f"{(env.get('GITHUB_API_URL') or 'https://api.github.com').rstrip('/')}/repos/{repo}"
    body = truncate(report)
    try:
        existing = None
        for page in range(1, 11):
            comments = api("GET", f"{base}/issues/{number}/comments?per_page=100&page={page}", token)
            if not comments:
                break
            existing = next((c for c in comments if COMMENT_MARKER in str(c.get("body") or "")), existing)
            if len(comments) < 100:
                break
        if existing:
            api("PATCH", f"{base}/issues/comments/{existing['id']}", token, {"body": body})
            return "updated"
        api("POST", f"{base}/issues/{number}/comments", token, {"body": body})
        return "created"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"not posted ({exc}); the workflow needs permissions: pull-requests: write"


def create_check(doc: Mapping[str, Any], report: str, env: Mapping[str, str], token: str) -> str:
    repo, sha = env.get("GITHUB_REPOSITORY", ""), head_sha(env)
    if not repo or not sha:
        return "skipped: no repository or commit"
    if is_fork_pr(env):
        return "skipped: pull request from a fork (read-only token); see the job summary"
    url = f"{(env.get('GITHUB_API_URL') or 'https://api.github.com').rstrip('/')}/repos/{repo}/check-runs"
    payload = {"name": CHECK_NAME, "head_sha": sha, "status": "completed", "conclusion": conclusion_for(doc),
               "output": {"title": check_title(doc), "summary": truncate(report)}}
    try:
        api("POST", url, token, payload)
        return f"created ({conclusion_for(doc)})"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"not created ({exc}); the workflow needs permissions: checks: write"


def set_output(env: Mapping[str, str], name: str, value: str) -> None:
    path = env.get("GITHUB_OUTPUT")
    if path and "\n" not in value:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


# -- main ------------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pickable agent-readiness gate for CI")
    p.add_argument("--url", default="", help="site origin to check")
    p.add_argument("--mcp", default="", help="MCP endpoint to check")
    p.add_argument("--baseline", default="", help="pickable.run/1 baseline file; fail only on new blocking findings")
    p.add_argument("--out-dir", default="", help="where to write run.json, diff.json and report.md")
    p.add_argument("--timeout", type=int, default=10, help="per-request timeout in seconds (1-120)")
    p.add_argument("--no-fail", action="store_true", help="report only; always exit 0")
    p.add_argument("--comment", action="store_true", help="post a sticky PR comment (needs GITHUB_TOKEN)")
    p.add_argument("--check-run", action="store_true", help="create a check run (needs GITHUB_TOKEN)")
    return p


def main(argv: Optional[Sequence[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if env is None else env
    args = build_parser().parse_args(argv)
    url, mcp = args.url.strip(), args.mcp.strip()
    out_dir = Path(args.out_dir or env.get("RUNNER_TEMP") or ".pickable-gate")
    try:
        if not url and not mcp:
            raise UsageError("set url and/or mcp-url")
        if not 1 <= args.timeout <= 120:
            raise UsageError("timeout must be between 1 and 120 seconds")
        verify_pyz()
    except UsageError as exc:
        print(f"::error::Pickable gate: {exc}", file=sys.stderr)
        return EXIT_USAGE
    out_dir.mkdir(parents=True, exist_ok=True)
    run_path, diff_path, report_path = out_dir / "pickable-run.json", out_dir / "pickable-diff.json", out_dir / "pickable-report.md"
    for stale in (run_path, diff_path):
        stale.unlink(missing_ok=True)

    cli = ["test", "--json", "--out", str(run_path), "--timeout", str(args.timeout)]
    if url:
        cli += ["--url", url]
    if mcp:
        cli += ["--mcp", mcp]
    code, _, err = run_cli(cli)
    if code == EXIT_USAGE:
        print(f"::error::Pickable gate: {err.strip() or 'usage error'}", file=sys.stderr)
        return EXIT_USAGE
    current = load_json(run_path)
    diff: Optional[Dict[str, Any]] = None
    if current is None or current.get("schema") != RUN_SCHEMA:
        doc = error_doc(url or mcp, (err.strip() or "The checks produced no result.")[:300])
    else:
        if args.baseline:
            if not Path(args.baseline).is_file():
                diff = {"errors": [f"baseline file not found: {args.baseline}"], "exit_code": EXIT_UNMEASURED}
            else:
                run_cli(["diff", "--baseline", args.baseline, "--current", str(run_path), "--json",
                         "--out", str(diff_path)])
                diff = load_json(diff_path) or {"errors": [f"could not compare with {args.baseline}"],
                                                "exit_code": EXIT_UNMEASURED}
                if diff.get("errors"):
                    diff["exit_code"] = EXIT_UNMEASURED
        doc = gate_doc(current, diff)

    report = report_markdown(doc, diff)
    report_path.write_text(report, encoding="utf-8")
    print(report)
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    exit_code = int(doc.get("exit_code", EXIT_UNMEASURED))
    for name, value in (("exit-code", str(exit_code)), ("conclusion", conclusion_for(doc)),
                        ("run-json", str(run_path)), ("report", str(report_path))):
        set_output(env, name, value)

    token = env.get("PICKABLE_GITHUB_TOKEN", "")
    if args.comment:
        print(f"[pickable] PR comment: {post_comment(report, env, token) if token else 'skipped: no github-token'}")
    if args.check_run:
        print(f"[pickable] check run: {create_check(doc, report, env, token) if token else 'skipped: no github-token'}")

    if exit_code != EXIT_OK and not args.no_fail:
        print(f"::error::Pickable gate: {(DIFF_VERDICT if diff is not None else VERDICT).get(exit_code, '')}",
              file=sys.stderr)
        return exit_code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
