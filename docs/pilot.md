# On-demand GitHub App review

## Request and read a review

An enrolled user with current write access can post a fresh PR conversation
comment containing only `/review` or add the exact label `ai-review`. Open PRs
(including drafts) must target the default branch. A command selects the head
when the worker verifies it. A label selects the head from the event.

The App updates one advisory comment. Check its head and base SHAs. Pushes
do not refresh it. To request another pass, post a new command or remove and
reapply the label. The App never executes PR code, approves or merges.

Copy [the example](../examples/repository/ai-review.md) to `.github/ai-review.md`
on the default branch to add domain rules and accepted trade-offs. The worker
loads guidance from the accepted base SHA. Proposed edits are untrusted patch
data. The [central template](../prompts/pilot.md) controls severity, evidence
and output. Each `@context path` line advertises one exact text file, up to ten.
Changed files use the PR blob. Other context comes from literal base tree paths
without following symlinks. No shell, arbitrary path or URL tool is available.

## Operator setup

Keep the App disabled or the allowlist empty through setup. Obtain each owner's
approval for the shared provider, data handling, retention and budget first.

### GitHub App

Use a dedicated App. For other owners, [enable external installations](https://docs.github.com/en/apps/creating-github-apps/setting-up-a-github-app/making-a-github-app-public-or-private)
and have them [select repositories](https://docs.github.com/en/apps/using-github-apps/installing-a-github-app-from-a-third-party).
Grant Metadata and Contents read, Issues read for [issue comments](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issue_comment)
and Pull requests write for [PR comments](https://docs.github.com/en/rest/issues/comments#create-an-issue-comment).
Subscribe only to Issue comment and Pull request. Deliver signed JSON over
verified HTTPS to `/webhook` with a [webhook secret](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).

### Private controller

Only trusted operators for **all** enrolled repositories should control this
dedicated private repository, its workflows, environment and protected `main`.
Export a reviewed revision from this project into an empty controller checkout.

```bash
revision='REVIEWED_FULL_COMMIT_ID'
controller='/absolute/path/to/empty/controller-checkout'
git archive "$revision" pilot scripts/review.py prompts/pilot.md | tar -x -C "$controller"
mkdir -p "$controller/.github/workflows"
git show "${revision}:examples/controller/review-pilot.yml" > "$controller/.github/workflows/review-pilot.yml"
```

Commit through normal review to `main`. Restrict the `review-pilot` environment
to that branch. Configure these environment-scoped values.

| Kind | Names and values |
| --- | --- |
| Variables | `PILOT_RELAY_URL` (HTTPS prefix before `/claim`), `REVIEW_APP_CLIENT_ID` |
| Shared service variables | `REVIEW_FORMAT` (`openai` Chat Completions or `anthropic` Messages), `REVIEW_BASE_URL` (HTTPS including version path), `REVIEW_MODEL` (JSON-capable) |
| Secrets | `REVIEW_APP_PRIVATE_KEY`, `REVIEW_API_KEY`, `CLAIM_SECRET` |

The [workflow](../examples/controller/review-pilot.yml) runs for up to 12 minutes
on a fresh GitHub-hosted Linux runner. It checks out only the controller, claims
a ticket and mints a [single-repository token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)
with Contents read and Pull requests write. Target repositories cannot choose
a different service or supply credentials.

### Relay

Run the reviewed source as an unprivileged user behind HTTPS. Preserve raw
bodies and headers. Disable body and credential logging. Configure through the
host's secret manager.

| Setting | Value |
| --- | --- |
| `CONTROL_REPOSITORY` | Private controller `owner/name` |
| `DISPATCH_TOKEN` | Separate fine-grained token with [Actions write](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) only there. It can invoke other workflows there too. |
| `WEBHOOK_SECRET`, `CLAIM_SECRET` | Independent random secrets of at least 32 bytes each |
| `REVIEW_INBOX` | Private, persistent local SQLite file shared by relay workers |
| `REVIEW_ACCESS_FILE` | Absolute path to operator-owned read-only enrollment JSON, initially `{}` |

```bash
umask 077
python3 -m venv .venv
.venv/bin/python -m pip install 'gunicorn==27.0.1'
.venv/bin/gunicorn --bind 127.0.0.1:8080 --workers 2 'pilot.relay:create_app()'
```

Use [this enrollment shape](../examples/access.json). Pin repository ID, exact
name, installation and requester IDs. Replace the file atomically. Re-enroll
after rename, transfer or reinstall. Create the label if needed. Retire any
legacy automatic caller separately.

## Boundaries and recovery

- The relay checks signatures and enrollment before dispatch, then rechecks
  enrollment at claim. Dispatch receives only a random job ID and numeric
  repo/PR group. SQLite stores delivery ID, body digest, job ID, timestamp and
  a one-use ticket. Claims clear tickets. Later enqueues clear expired tickets
  (15 minutes) and prune receipts (seven days).
- The worker checks installation, repository, permission and live trigger.
  Before each model request and publication it rechecks access, head, base,
  title and description. Deleting the command or removing the label withdraws
  that request. The last read and comment write cannot be atomic.
- Identical successful snapshots and controller/model settings skip inference
  while the App comment remains. Runner jobs still cost time. GitHub may replace
  older pending runs for the same PR. Active runs continue.
- Model input includes title, up to 8,000 description and 5,000 previous comment
  characters, 12,000 guidance bytes, paths and 96,000 patch characters across
  at most 100 files. One optional second call resends input with up to three
  advertised files totaling 48,000 bytes. Each call allows 4,096 output tokens
  and a 120-second HTTP timeout. No retries or fallback. Set provider spending
  caps. Filters cannot detect every secret or prevent all model mistakes.
- Missing patches, unsupported binary changes, provider errors and invalid
  findings fail the job. The worker posts **Review incomplete** when still
  authorized and current. A stale request or outage can leave an old comment.
- Check App deliveries, then the private Actions queue and worker log. HTTP 202
  means dispatched, 204 ignored or duplicate, 401 invalid authentication.
  Redeliver a 502 dispatch failure. For a 410 claim (expired, disabled or used),
  resolve enrollment or queue delays and request a fresh review.
- To disable, remove enrollment and cancel already claimed jobs. For emergency
  shutdown suspend the installation and revoke credentials.

## Verification

Use Python 3.12+. The offline suite uses loopback HTTP, SQLite and recording
doubles. Optional contracts fetch digest-pinned GitHub OpenAPI and Octokit
examples and validate SDK response shapes. Neither needs live credentials.

```bash
python3 -m unittest discover
actionlint examples/controller/review-pilot.yml
python3 -m venv /tmp/pr-review-contracts
/tmp/pr-review-contracts/bin/python -m pip install -r tests/requirements-contracts.txt
/tmp/pr-review-contracts/bin/python -m tests.contracts
```

Start live testing on a disposable repo. Check both triggers, zero jobs on
push or unauthorized users, a clean refactor, a known business-rule violation,
a stale head, a provider failure and revocation. Confirm a repeated successful
snapshot costs zero model calls. Measure queue and run time, attempted calls,
reported token coverage, confirmed defects, false positives and missing results.
