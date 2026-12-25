# Pickable Agent Readiness Gate

Fail a pull request when it makes your site or MCP server harder for AI agents to discover, read and use.

The action runs [Pickable](https://pickable.dev)'s deterministic site and live MCP checks
against a preview deployment or a server you start in the job. It writes a report to the job
summary, can post one sticky PR comment and a check run, and fails the step on a blocking finding. With a
baseline, it fails only on findings that are **new**, so you can turn it on before everything is fixed.

This is the **quick check**: fixed rules, and no AI agent runs. An **agent test**, where a real agent does a job in
your product, is separate and not part of this action.

No API key, no account, and nothing is sent to Pickable. The Pickable CLI is vendored in this repository
(`vendor/pickable.pyz`) and its SHA-256 is checked before every run.

## Quickstart

`.github/workflows/agent-readiness.yml`:

```yaml
name: Agent readiness

on:
  pull_request:

permissions:
  contents: read
  pull-requests: write # PR comment
  checks: write        # check run

jobs:
  pickable:
    runs-on: ubuntu-latest
    steps:
      - uses: getpickable/agent-readiness-action@v1
        with:
          url: https://deploy-preview-${{ github.event.pull_request.number }}.example.com
          github-token: ${{ secrets.GITHUB_TOKEN }}
          check-run: true
```

To block merging, add **Pickable / Agent readiness** as a required status check in branch protection.

### Check the pull request's own build

No preview deployments? Start the site in the job and check `localhost`:

```yaml
    steps:
      - uses: actions/checkout@v4
      - run: npm ci && npm run build
      - run: npm run start &          # serves http://localhost:3000
      - run: npx wait-on http://localhost:3000
      - uses: getpickable/agent-readiness-action@v1
        with:
          url: http://localhost:3000
          github-token: ${{ secrets.GITHUB_TOKEN }}
```

Only the origin you give may be a loopback or private address. Redirects and links to any other host keep a
public-only policy, and cloud metadata and link-local addresses stay blocked. Some rules need public DNS (DNS-AID)
and are reported `UNMEASURED` on localhost. Use `http://` for a local server; a self-signed certificate fails.

### Adopt it on a site that already has failures: baseline

1. Record today's state once, locally or in a job:

   ```
   curl -fsSLO https://pickable.dev/cli/pickable.pyz
   python3 pickable.pyz test --url https://example.com --save-baseline   # writes .pickable/baseline.json
   ```

   Or run the action once and keep its `run-json` output.
2. Commit `.pickable/baseline.json` and point the action at it:

   ```yaml
      - uses: actions/checkout@v4
      - uses: getpickable/agent-readiness-action@v1
        with:
          url: https://deploy-preview-${{ github.event.pull_request.number }}.example.com
          baseline: .pickable/baseline.json
          github-token: ${{ secrets.GITHUB_TOKEN }}
   ```

Known failures are still listed as `FAIL (in baseline)` but do not fail the check. A blocking finding that the
baseline did not have fails it. After you fix things, record a new baseline so a fixed rule cannot quietly fail
again. A missing or unreadable baseline is reported as not measured, never as a pass.

### MCP server

```yaml
      - uses: getpickable/agent-readiness-action@v1
        with:
          mcp-url: https://mcp.example.com/mcp
```

Runs `initialize`, `tools/list`, tool schema and auth discovery checks (rules `PCK-MCP-*`). It sends no
`tools/call`. `url` and `mcp-url` can be used together.

## What fails the check

| Exit code | Conclusion | When |
| :--- | :--- | :--- |
| 0 | `success` | No blocking finding, and at least half of the checks were measured. |
| 1 | `failure` | A blocking finding: a `FAIL` with severity `high` or `critical`. With a baseline: one the baseline did not have. |
| 2 | `neutral` | Less than half of the checks could be measured (site down, blocked, wrong URL), or the baseline cannot be compared. Never reported as a pass, and the step fails unless `fail-on: never`. |
| 64 | — | Bad input: no `url` or `mcp-url`, a URL that is not `http(s)`, credentials in the URL. |

`UNKNOWN`, `UNMEASURED`, `ERROR`, `NA` and `WARNING` are reported separately and never counted as `FAIL`. A low or
medium severity `FAIL` is listed but does not block. Every finding carries what was observed and a `curl` command
to reproduce it.

The checks cover only the listed rules. They do not show that a real AI agent completes a task on your site, and
they do not predict rankings, AI referrals or revenue.

## Inputs

| Input | Default | Description |
| :--- | :--- | :--- |
| `url` | `""` | Site origin to check. |
| `mcp-url` | `""` | MCP endpoint to check. Set `url`, `mcp-url` or both. |
| `baseline` | `""` | Path in your checkout to a `pickable.run/1` baseline. Only new blocking findings fail. |
| `fail-on` | `blocking` | `blocking` fails the step on exit 1 or 2. `never` only reports. |
| `timeout` | `10` | Per-request timeout in seconds (1–120). |
| `github-token` | `""` | `secrets.GITHUB_TOKEN`, for the PR comment and the check run. Without it only the job summary is written. |
| `comment` | `true` | Post or update one sticky PR comment. Needs `github-token` and `pull-requests: write`. |
| `check-run` | `false` | Create a `Pickable / Agent readiness` check run. Needs `github-token` and `checks: write`. |

## Outputs

| Output | Description |
| :--- | :--- |
| `exit-code` | `0`, `1` or `2`, as in the table above. |
| `conclusion` | `success`, `failure` or `neutral`. |
| `run-json` | Path of the `pickable.run/1` JSON on the runner (every finding with evidence). Upload it with `actions/upload-artifact` or commit it as a baseline. |
| `report` | Path of the Markdown report on the runner. |

## Security

- Use `pull_request`, not `pull_request_target`. The action never checks out or runs pull request code itself. It
  reads your baseline file and sends `GET` requests (and, for `mcp-url`, MCP `initialize` / `tools/list`) to the
  URLs you give.
- On pull requests from forks the token is read-only: the comment and check run are skipped with a notice and
  the job summary is still written. API errors never change the gate's result.
- Inputs reach the script through environment variables, never through the script text.
- Report text from the checked site is escaped before it goes into Markdown (no links, mentions or HTML).

## Other CI systems (GitLab, Bitbucket, Jenkins, CircleCI, …)

The gate is the Pickable CLI, so it works in any pipeline that has Python 3.10+. The exit codes above are the
CLI's.

GitLab CI (`.gitlab-ci.yml`):

```yaml
agent-readiness:
  image: python:3.12-slim
  stage: test
  script:
    - |
      python3 - <<'PY'
      import urllib.request as u
      for name in ("pickable.pyz", "SHA256SUMS"):
          req = u.Request("https://pickable.dev/cli/" + name, headers={"User-Agent": "ci-pickable-gate"})
          open(name, "wb").write(u.urlopen(req).read())
      PY
    - grep ' pickable.pyz$' SHA256SUMS | sha256sum -c -
    - python3 pickable.pyz test --url "$REVIEW_APP_URL" --out pickable-run.json
    # With a committed baseline, gate only on new blocking findings instead:
    # - python3 pickable.pyz diff --baseline .pickable/baseline.json --url "$REVIEW_APP_URL"
  artifacts:
    when: always
    paths: [pickable-run.json]
```

Any shell (the CLI is also on PyPI: `uvx pickable test --url ...` or `pipx run pickable test --url ...`):

```
curl -fsSLO https://pickable.dev/cli/pickable.pyz
python3 pickable.pyz test --url https://staging.example.com            # exit 0 / 1 / 2
python3 pickable.pyz diff --baseline .pickable/baseline.json --url https://staging.example.com
```

`gate.py` from this repository also runs outside GitHub (`python3 gate.py --url ... --baseline ...`): it prints
the same Markdown report and skips the GitHub steps when their environment variables are missing.

Copy-paste files: [`examples/github-preview.yml`](examples/github-preview.yml), [`examples/github-local-build.yml`](examples/github-local-build.yml), [`examples/gitlab-ci.yml`](examples/gitlab-ci.yml).

## Versions

`v1` follows the latest `v1.x.y` release. Pin a full commit SHA if you want a fixed CLI and rule set. The
vendored CLI version is `pickable --version` inside `vendor/pickable.pyz` (today 0.1.5, rules `pickable-0.13`).

## License

Apache-2.0.
