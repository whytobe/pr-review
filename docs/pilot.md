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

## Read the decision

The worker validates the response, computes counts and chooses the first
applicable recommendation. A successful job can publish a red review.

| Recommendation | What it means | Next step |
| --- | --- | --- |
| ⚪ INCOMPLETE | No usable text patch, invalid evidence or a failed request. No result counts. | Read the reason and review manually or request another pass after recovery. |
| 🔴 BLOCK | At least one credible material defect at a changed line. | Fix the cause and check the proposed regression case. |
| 🟡 CAUTION | A skipped patch, warning, open question or previously reported defect still awaiting verification. | Inspect omitted files and resolve or explicitly accept outstanding concerns. |
| 🟢 PASS | All changed files had complete text patches and no actionable defects, open questions or unverified prior findings remain. | Check CI and human approvals on the same revision. |

Each `important` finding counts as one warning. Questions stay separate from
defects. No request means no assessment. After a push, an old comment may
remain visible. The heading shows the reviewed head's short SHA. Compare the
full head and base in the footer with the intended revisions and request a
new review when they differ.

### Review coverage

The worker validates the file list, totals, paths (including rename sources)
and all available hunks before inference. GitHub can omit a text patch for a
binary, large text file or metadata change. The worker lists each omission in
the comment, without guessing the file type or sending the omitted blob.
When complete patches exceed 96,000 characters, the smallest whole patches
fit first, with original order breaking ties. The model sees them in PR order.
This maximizes file count and may leave a large, important change for a human.
Check the listed paths before merging. A split PR can make a large patch fit.

A defect in a reviewed change still warrants BLOCK. Other partial reviews get
at least CAUTION, even with zero findings. No area receives a green check and
claimed fixes of prior findings remain unverified until coverage is complete.
If no patch fits, the worker spends no model call and posts INCOMPLETE.
Missing totals, truncated hunks, duplicate paths and sensitive paths stop the
entire review. The comment shows a fixed reason or HTTP status, never raw
provider output. The worker never retries by itself.

The first request shows the remaining file, byte and completion budgets.
The model can request one set of up to three files. Complete additions and
modified files whose full contents already match the Git blob ID are excluded
from the choices. Base-only files declared with `@context` must fit in full.
The controller divides the remaining 48,000-byte allowance between requested
head files, up to 16,000 bytes each. For a larger text file it reads a bounded
source blob (up to 1,000,000 bytes) and extracts complete lines within 24 lines
of the changed hunk boundaries. It merges overlaps and narrows the windows
to fit, including range headers in the UTF-8 byte count. If even a complete
window cannot fit, the run is incomplete. The comment identifies supplemental
excerpts separately. They cannot establish the absence of code elsewhere.

### Finding locations

Only added and removed lines in the selected patches can support a finding.
The worker assigns consecutive integer IDs in patch order, starting at one.
An addition like `[42]+return total` has change ID 42. Context lines, file
excerpts, previous findings and omitted files receive no change IDs. Only
the review uses this map. File selection uses a separate list of candidate
IDs. Neither map has meaning outside the current review.

The worker uses spare space in the 96,000-character patch budget to mark
each changed row. When a whole patch fits only without markers, its metadata
gives the first change ID. Count only added and removed rows from that ID,
continuing across hunks. No source line is cut to make room for a marker.

The model returns one `change_id` per finding. The worker resolves the path,
side and line and verifies them against the original diff before rendering
the familiar file and line reference. An invalid ID or model-supplied
coordinates invalidate the entire review, including otherwise valid findings.
An in-range ID confirms a real changed line. Reviewers should still check
that the cited line supports the reported impact.

### Risk and coverage by area

Risk estimates the consequences of a mistake. The worker maps the reported
behavior to high for money, access, data loss or critical flows, medium for
recoverable disruptions and low for minor edits. A correct change to payout
arithmetic can pass with high risk. Blast radius independently estimates
reach from a local path (low) to one service or group (medium) to multiple
systems or all users (high). Both estimates depend on the model's reading
of the change. Neither estimate overrides a finding.

Expand **Review by area** to see the evidence. Review areas cover requirements,
correctness, security and privacy, data integrity, reliability, performance
and cost, compatibility, maintainability, tests, release and operations, and
UX and accessibility. Omitted areas have no assessment. In each row the
strongest signal wins, from a blocker to a warning, an unanswered question
or a specific observation. With open concerns, a partial observation about
requirements or correctness is labeled **Checked only**. The table summarizes
the findings above it. Static inspection cannot establish live CI results.

Flash receives one required field per area in `checked`. Each holds a single
observation or `null`. The worker leaves null areas unassessed and never
counts them as passes. A missing or unexpected key, repeated JSON field or
invalid value stops the review. The other profiles retain their existing
array of observations and reject duplicate areas. For every profile, a
report needs at least one finding, question or verified observation. An
empty report remains INCOMPLETE. The controller fills the example in the
central template before it sends any PR data.

**Previous findings** compares each earlier defect with current evidence.
Resolved means the reviewer identified a fix. Still open points to a current
finding. Unverified explains the gap and carries the item forward. A failed
run preserves earlier items for the next attempt. The worker extracts the
App's own headings and scenario summaries, including older comments, keeping
up to ten items within the existing 5,000-character input budget. Incomplete
dispositions and invalid references fail the review. Only the verdict can
resolve earlier findings.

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
printf '{}\n' > "$controller/review-access.json"
```

Commit through normal review to `main`. Restrict the `review-pilot` environment
to that branch. Configure these environment-scoped values.

| Kind | Names and values |
| --- | --- |
| Variables | `PILOT_RELAY_URL` (HTTPS prefix before `/claim`), `REVIEW_APP_CLIENT_ID` |
| Shared service variable | `REVIEW_PROFILE`, chosen by the operator for all enrolled repositories |
| Secrets | `REVIEW_APP_PRIVATE_KEY`, `CLAIM_SECRET` and the key for each approved profile |

Set the profile in the controller's **review-pilot** environment. Changing it
selects one model, API and secret name together. Existing runs keep their
configuration. Request a new review to use the latest settings.

| Profile example | Environment secret | Protocol |
| --- | --- | --- |
| `go/deepseek-v4.1-flash` | `OPENCODE_GO_API_KEY` | [OpenCode Go](https://opencode.ai/docs/console/go/) Chat Completions |
| `go/muse-ember-1.1` | `OPENCODE_GO_API_KEY` | OpenCode Go Chat Completions |
| `openai/gpt-6.2-sol/high` | `OPENAI_API_KEY` | [OpenAI Responses](https://developers.openai.com/api/docs/guides/reasoning) with high reasoning effort and `store: false` |

Use the provider's exact model ID. The Go client sends its own user agent
and a fresh session ID per review, shared by both calls. Only Go's
`deepseek-v4.1-flash` uses separate file selection and verdict schemas.
Both calls [disable thinking](https://api-docs.deepseek.com/guides/thinking_mode/)
and share 8,192 completion tokens.

1. **Select files.** With any eligible paths, Flash receives the title, the
   first 1,200 description characters, paths, budgets and at most 8,000
   characters sampled across patches. Long samples keep both ends. It gets
   256 output tokens to return zero to three distinct candidate IDs. The
   worker maps them to the original eligible paths and validates every read.
   An empty selection skips retrieval. A duplicate, invalid ID, early verdict
   or failed read stops the review. A sample can miss evidence in the middle
   of a patch, so a reviewer may still need to ask for a missing definition.
2. **Review.** Flash receives the complete selected patches, guidance,
   previous findings and any requested context. Only a final report with
   validated change IDs is allowed. The worker deducts actual selection
   usage, leaving at least 7,936 tokens. With no eligible paths, the worker
   skips selection and sends a single 8,192-token request.

Missing, invalid or over-budget token counts and length stops fail the review.
The worker independently verifies every path, blob, changed line and report
field even if the provider ignores the schema. Other Go models keep their defaults.
For OpenAI the last segment sets reasoning effort separately. Verify account credits and support
for the chosen effort with synthetic data before routing private changes.
An available model ID alone does not establish usable quota. Check the
provider's spending and overage controls separately. The client never
switches providers or retries a failed call.

Before each Go inference the controller reads the public
[model list](https://opencode.ai/docs/console/api/models) and the authenticated
[usage meters](https://opencode.ai/docs/console/go/). These two GET requests
carry no repository data. The listing must confirm that the model excludes
training. DeepSeek profiles also require a positive zero-retention flag.
Model policies vary, so recheck retention and geography before any change.
Missing policy metadata or a non-OK five-hour, weekly or monthly meter stops
the review. These reads cannot reserve quota against concurrent usage.
Disable **Use balance** in Go to prevent paid overages.

For Go, the private log separates the reported
[balance charge and plan allowance](https://opencode.ai/docs/console/api/inference)
in USD. Each total has its own count of reporting calls. A zero balance charge
can still consume subscription allowance. Missing data has no assumed price.

For an existing custom service, leave the profile empty and configure
`REVIEW_FORMAT` (`openai` Chat Completions or `anthropic` Messages),
`REVIEW_BASE_URL` (HTTPS including version path), `REVIEW_MODEL` and the
separate `REVIEW_API_KEY` secret. Named profiles ignore those endpoint settings.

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
name, installation and requester IDs. Commit the same policy as
`review-access.json` in the private controller before enabling it at the relay.
The controller independently checks the claimed ticket against its own copy
before issuing an App token. An upgrade from a relay-only policy must add this
file to the controller. Replace the relay file atomically. Re-enroll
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
  at most 100 files. Supplemental context is limited to three advertised files
  totaling 48,000 bytes. Go Flash sends the full review once, optionally after
  the selection call. Other profiles allow 4,096 tokens per call and can
  resend input once with requested context. Each generation
  has a 120-second HTTP timeout. No retries or fallback. Set provider spending
  caps. Filters cannot detect every secret or prevent all model mistakes.
- See [review coverage](#review-coverage) for mixed changes. Provider errors,
  unusable inputs and invalid findings fail the job. The worker posts
  **⚪ INCOMPLETE** when still authorized and current. A stale request or
  outage can leave an old comment.
- Check App deliveries, then the private Actions queue and worker log. HTTP 202
  means dispatched, 204 ignored or duplicate, 401 invalid authentication.
  Redeliver a 502 dispatch failure. For a 410 claim (expired, disabled or used),
  resolve enrollment or queue delays and request a fresh review.
- For a failed review, look for `Review diagnostic` in that private job's log.
  It records the stage, a safe reason, attempted calls and input counts.
  For Flash, `selection` and `verdict` distinguish the two model operations.
  For an invalid citation it includes the finding's position and one of
  `missing_id`, `invalid_id_type`, `id_out_of_range` or `supplied_coordinates`.
  It stores no proposed ID, paths, source, provider text or reasoning. These
  details stay out of the comment. Existing log access and retention apply.
- To disable, remove enrollment at the relay and controller and cancel already claimed jobs. For emergency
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
