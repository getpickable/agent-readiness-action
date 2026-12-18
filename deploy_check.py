#!/usr/bin/env python3
"""Ask Pickable to re-check a site after a deploy, wait for the result, and report it (stdlib only).

Used by the action when deploy-check-domain is set, and runnable from any CI:

    PICKABLE_DEPLOY_KEY=pk_... python3 deploy_check.py \\
        --domain example.com --environment production --sha "$GIT_SHA" --fail-on-regression

The key is read from the environment only, never from the command line. Pickable measures
``https://<domain>/`` (a site the key's workspace tracks and has verified); the deploy URL is
sent as a label and is never fetched.

Exit codes: 0 done (or skipped, or timed out without --fail-on-timeout); 1 regressed with
--fail-on-regression; 2 the request was refused or the check failed; 64 bad arguments.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_API = "https://pickable.yunusardaguney.com"
DEFAULT_ENVIRONMENTS = "production,prod,live"
USER_AGENT = "pickable-deploy-check/1"


def _request(method: str, url: str, key: str, body: Optional[dict] = None, timeout: float = 30,
             opener=urllib.request.urlopen) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": USER_AGENT,
        **({"Content-Type": "application/json"} if data is not None else {})})
    try:
        with opener(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read() or b"{}")
        except ValueError:
            payload = {}
        return error.code, payload if isinstance(payload, dict) else {}


def github_deployment(event_path: Optional[str]) -> Dict[str, Any]:
    """Fields of a GitHub ``deployment_status`` event, or {} for any other event."""
    if not event_path or not os.path.isfile(event_path):
        return {}
    try:
        with open(event_path, encoding="utf-8") as handle:
            event = json.load(handle)
    except (OSError, ValueError):
        return {}
    status = event.get("deployment_status") if isinstance(event, dict) else None
    deployment = event.get("deployment") if isinstance(event, dict) else None
    if not isinstance(status, dict) or not isinstance(deployment, dict):
        return {}
    return {"state": status.get("state"), "environment": status.get("environment") or deployment.get("environment"),
            "deploy_url": status.get("environment_url") or status.get("target_url"),
            "commit_sha": deployment.get("sha"), "ref": deployment.get("ref"),
            "deploy_id": str(deployment.get("id")) if deployment.get("id") is not None else None}


def md(value: Any, limit: int = 120) -> str:
    """Neutralise server-relayed text for Markdown (no links, mentions or HTML)."""
    text = " ".join(str(value if value is not None else "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    for ch, rep in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("|", "&#124;"), ("`", "&#96;"),
                    ("[", "&#91;"), ("]", "&#93;"), ("@", "&#64;"), ("*", "&#42;"), ("_", "&#95;"),
                    ("!", "&#33;")):
        text = text.replace(ch, rep)
    return text


def _rows(items: List[Dict[str, Any]], cols: Tuple[str, ...], heads: Tuple[str, ...]) -> List[str]:
    lines = ["| " + " | ".join(heads) + " |", "|" + "---|" * len(heads)]
    for item in items[:20]:
        lines.append("| " + " | ".join(md(item.get(c, "")) for c in cols) + " |")
    return lines


def render_markdown(view: Dict[str, Any]) -> str:
    lines = [f"## Pickable deploy check: {md(view.get('domain', ''))}", ""]
    if view.get("status") != "done":
        lines.append(f"Status: **{md(view.get('status'))}**" + (f" ({md(view.get('error'))})" if view.get("error") else ""))
        return "\n".join(lines) + "\n"
    result = view.get("result") or {}
    checks, agent = result.get("checks") or {}, result.get("agent_delta") or {}
    lines.append(f"Verdict: **{md(result.get('verdict'))}**")
    if isinstance(checks.get("score_delta"), (int, float)):
        lines.append(f"Score: {md(checks.get('score_before'))} -> {md(checks.get('score_after'))} "
                     f"({checks['score_delta']:+})")
    elif checks.get("score_after") is not None:
        lines.append(f"Score: {md(checks.get('score_after'))}")
    if not checks.get("has_baseline"):
        lines.append("First recorded run of this site: nothing to compare yet.")
    if checks.get("rubric_changed"):
        lines.append("Note: the scoring rubric changed since the previous run, so some changes may come from "
                     "Pickable, not from your deploy.")
    lines.append("")
    if checks.get("regressions"):
        lines += ["### Checks that regressed", ""] + _rows(checks["regressions"], ("title", "before", "after"),
                                                           ("Check", "Before", "After")) + [""]
    if agent.get("regressions") or agent.get("newly_blocked"):
        lines += ["### Agent tasks that now fail", ""]
        lines += _rows(agent.get("regressions") or [], ("task", "before", "after"), ("Task", "Before", "After"))
        if agent.get("newly_blocked"):
            lines.append("")
            lines.append("Newly blocked agents: " + ", ".join(md(a, 60) for a in agent["newly_blocked"]))
        lines.append("")
    not_measured = (checks.get("unmeasured_now") or []) + [
        {"title": item.get("task"), "before": item.get("before"), "after": item.get("after")}
        for item in agent.get("no_longer_verified") or []]
    if not_measured:
        lines += ["### Not measured this time (not counted as failures)", ""]
        lines += _rows(not_measured, ("title", "before", "after"), ("Check or task", "Before", "After")) + [""]
    if checks.get("fixed") or agent.get("fixed"):
        fixed = [item.get("title") for item in checks.get("fixed") or []] + \
                [item.get("task") for item in agent.get("fixed") or []]
        lines += ["### Fixed", "", ", ".join(md(f) for f in fixed), ""]
    status = result.get("agent_status")
    if status == "disabled_on_server":
        lines.append("Agent task tests are not enabled on this Pickable server; only the deterministic checks ran.")
    if result.get("scope"):
        lines.append(f"Scope: {md(result['scope'], 600)}")
    if view.get("status_url"):
        lines.append(f"Details: {md(view['status_url'], 300)}")
    return "\n".join(lines).rstrip() + "\n"


def _append(path: Optional[str], text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: Optional[List[str]] = None, *, opener=urllib.request.urlopen, sleep=time.sleep,
         clock=time.monotonic, environ=None) -> int:
    env = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default=env.get("PICKABLE_API_URL") or DEFAULT_API)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--environment", default="")
    parser.add_argument("--sha", default="")
    parser.add_argument("--ref", default="")
    parser.add_argument("--deploy-url", default="")
    parser.add_argument("--environments", default=DEFAULT_ENVIRONMENTS,
                        help="Comma-separated deployment environments that trigger a check (GitHub events)")
    parser.add_argument("--github-event", default=env.get("PICKABLE_DEPLOY_EVENT_PATH") or env.get("GITHUB_EVENT_PATH"))
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--poll", type=float, default=10)
    parser.add_argument("--fail-on-regression", action="store_true")
    parser.add_argument("--fail-on-timeout", action="store_true")
    parser.add_argument("--summary", default=env.get("GITHUB_STEP_SUMMARY"))
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)
    key = (env.get("PICKABLE_DEPLOY_KEY") or "").strip()
    if not key.startswith("pk_"):
        print("::error::Set PICKABLE_DEPLOY_KEY to a Pickable workspace agent key (pk_...).")
        return 64
    deploy = github_deployment(args.github_event)
    if deploy:
        wanted = {e.strip().lower() for e in args.environments.split(",") if e.strip()}
        if deploy.get("state") != "success" or str(deploy.get("environment") or "").lower() not in wanted:
            print(f"Skipped: deployment {deploy.get('state')} to {deploy.get('environment')} "
                  f"(checks run on success to: {', '.join(sorted(wanted))}).")
            return 0
    body = {"domain": args.domain, "source": "github" if deploy else "api",
            "environment": args.environment or deploy.get("environment") or None,
            "commit_sha": args.sha or deploy.get("commit_sha") or env.get("GITHUB_SHA") or None,
            "ref": args.ref or deploy.get("ref") or env.get("GITHUB_REF_NAME") or None,
            "deploy_url": args.deploy_url or deploy.get("deploy_url") or None,
            "deploy_id": deploy.get("deploy_id")}
    base = args.api.rstrip("/")
    status, view = _request("POST", f"{base}/api/deploy-checks", key, {k: v for k, v in body.items() if v},
                            opener=opener)
    if status != 202:
        print(f"::error::Pickable refused the deploy check (HTTP {status}): {view.get('error')} [{view.get('code')}]")
        return 2
    check_id = view.get("id")
    print(f"Deploy check {check_id} {view.get('disposition')}; waiting up to {args.timeout}s.")
    deadline = clock() + args.timeout
    while view.get("status") in ("queued", "running") and clock() < deadline:
        sleep(args.poll)
        status, polled = _request("GET", f"{base}/api/deploy-checks/{check_id}", key, opener=opener)
        if status == 200:
            view = polled
        elif status in (401, 403, 404):
            print(f"::error::Could not read the deploy check (HTTP {status}).")
            return 2
    _append(args.summary, render_markdown(view))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(view, handle, indent=2, sort_keys=True)
    verdict = view.get("verdict") or view.get("status")
    _append(env.get("GITHUB_OUTPUT"), f"verdict={verdict}\ncheck-id={check_id}\n")
    print(render_markdown(view))
    if view.get("status") in ("queued", "running"):
        print(f"::warning::The deploy check did not finish within {args.timeout}s. See {view.get('status_url')}")
        return 2 if args.fail_on_timeout else 0
    if view.get("status") == "failed":
        print(f"::error::The deploy check failed: {view.get('error')}")
        return 2
    if verdict == "regressed":
        print("::error::Pickable found regressions after this deploy." if args.fail_on_regression
              else "::warning::Pickable found regressions after this deploy.")
        return 1 if args.fail_on_regression else 0
    if verdict == "warning":
        print("::warning::Some results could not be measured again after this deploy (not failures).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
