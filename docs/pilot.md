# On-demand GitHub App review pilot

This package is inactive until an operator deploys the relay, installs the App,
and enables a private controller repository. It uses the existing Python
provider adapters. Existing reusable-workflow consumers continue unchanged.

## Request a review

1. Open a PR targeting the enrolled repository's default branch.
2. As an enrolled user with current write access, post a new conversation
   comment containing only `/review`, or add the exact label `ai-review`.
3. Read the App's advisory comment. Check its **head and base SHAs** before
   acting on the findings. Pushes do not trigger a refresh. Post a new command
   or remove and reapply the label to request another review.

A label request is pinned to the event's head. A command targets the open PR
at the time the worker first verifies it. Editing a comment to add the command
does nothing. Editing it away, deleting it or removing the triggering label
withdraws that request at the next access check. A draft is eligible on demand.

The App updates one comment. A blocker includes the changed path and line,
triggering scenario, code evidence, impact, suggested fix and regression check.
Questions stay separate. Reviews are static and advisory. No checkout of the
target PR, execution of PR code, approval, required status or merge occurs.

## How it works

1. A GitHub App sends signed JSON to a small HTTPS relay. The relay verifies
   the raw body and checks the event, human requester and operator allowlist
   **before** allocating a runner. It stores a short-lived ticket in SQLite.
2. The relay dispatches a fixed workflow on the private controller's `main`.
   Only an opaque single-use job ID and numeric repo/PR concurrency group
   travel in the dispatch. PR code and instructions stay out of workflow inputs.
3. A fresh GitHub-hosted Linux runner claims the ticket. The relay rechecks
   enrollment. A pinned action creates a short-lived installation token scoped
   to the target repository. The worker checks the installation, repository ID,
   requester's current write permission, PR state, default branch and live trigger.
4. The worker reads the patch and the base branch's optional guidance using
   GitHub APIs. It checks live access and the PR snapshot again before each
   model request and before posting. A changed head, base, title or description
   aborts the review. The comment names both revisions because the last read
   and the GitHub comment write cannot be atomic.
5. The model receives only bounded review data. The worker validates structured
   output, including the changed line for each finding, before rendering. It only
   updates comments from the configured App's bot identity.

GitHub App installations can span owners. Operators control which installations,
repositories and requesters can use this service. Target maintainers need no
runner configuration, service key or workflow. Treat the controller's maintainers,
protected branch and environment admins as trusted operators for **all** enrolled
repositories. A repository author must never be able to modify controller code.

## Configure the operator side

### 1. Obtain authorization and register the App

Agree on the central AI provider, allowed repository data, retention and cost
limits with each owner before enrollment. Use a dedicated App. For other account
owners, [allow installation by other accounts](https://docs.github.com/en/apps/creating-github-apps/setting-up-a-github-app/making-a-github-app-public-or-private)
and have each owner [select their repositories](https://docs.github.com/en/apps/using-github-apps/installing-a-github-app-from-a-third-party).
Registration visibility alone grants no service access.

| Component | Access |
| --- | --- |
| Target GitHub App | Metadata read, Contents read, Issues read for [issue comment events](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issue_comment), Pull requests write for PR data and [conversation comments](https://docs.github.com/en/rest/issues/comments#create-an-issue-comment) |
| Per-job installation token | [One selected repository](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app), Contents read, Pull requests write, implicit Metadata read |
| Relay dispatch credential | A separate fine-grained credential with [Actions write](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) only on the dedicated private controller. This can invoke other workflows there, so keep that repository dedicated to review. |
| Controller workflow token | Contents read on the controller, checkout credentials disabled |

Subscribe only to **Issue comment** and **Pull request** events. Configure JSON
delivery to `https://<relay-host>/webhook`, TLS verification enabled, and a
unique high-entropy [webhook secret](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).
Use an empty allowlist until the remaining setup is verified.

### 2. Prepare the private controller

Create a dedicated private repository with protected `main`. Use an empty local
directory for its reviewed sources. From this tooling repository, export a
specific reviewed commit, replacing both placeholders.

```bash
revision='REVIEWED_FULL_COMMIT_ID'
controller='/absolute/path/to/empty/controller-checkout'
git archive "$revision" pilot scripts/review.py prompts/pilot.md | tar -x -C "$controller"
mkdir -p "$controller/.github/workflows"
git show "${revision}:examples/controller/review-pilot.yml" > "$controller/.github/workflows/review-pilot.yml"
```

Commit the exported files to the private controller's default branch through its
normal review process. Update by reviewing a new revision and replacing those
files. The worker uses Python 3.12+ and the standard library. The
[workflow](../examples/controller/review-pilot.yml) pins both actions and uses
`ubuntu-latest` with a 12-minute timeout. There is no dependency on an operator's
computer or a consumer's persistent runner.

Create a protected environment named `review-pilot`. Restrict deployment branches
to `main`. Keep all secrets environment-scoped. Protect workflow changes. Do not
allow untrusted branches to obtain the App key.

| Environment setting | Value |
| --- | --- |
| Variable `PILOT_RELAY_URL` | HTTPS origin or path prefix of the relay, without `/claim` |
| Variable `REVIEW_APP_CLIENT_ID` | GitHub App client ID |
| Variables `REVIEW_FORMAT`, `REVIEW_BASE_URL`, `REVIEW_MODEL` | One shared service. Use `openai` for the Chat Completions dialect or `anthropic` for Messages, an HTTPS base including the API version path and one model ID. Choose a compatible model that returns plain JSON. |
| Secret `CLAIM_SECRET` | Independent random bearer shared only with the relay |
| Secret `REVIEW_APP_PRIVATE_KEY` | App private key, used only to mint the scoped token |
| Secret `REVIEW_API_KEY` | Central service key, supplied only to the worker |

The operator chooses exactly one provider configuration. No repository-specific
endpoint, credentials, model, fallback service or tool execution is supported.

### 3. Run the relay

Use the same reviewed source on one small host, behind an HTTPS reverse proxy.
The relay process runs as a dedicated unprivileged user. Set a restrictive umask,
keep the database on a persistent local filesystem and deny public access to
configuration and state. Preserve the raw request body and forward the GitHub
headers. Disable logging of request bodies, authorization headers and secrets.

| Relay environment | Value |
| --- | --- |
| `CONTROL_REPOSITORY` | The dedicated private controller's exact `owner/name` |
| `DISPATCH_TOKEN` | Controller-only dispatch credential |
| `WEBHOOK_SECRET`, `CLAIM_SECRET` | Separate random secrets, each at least 32 bytes |
| `REVIEW_INBOX` | Absolute path to a writable SQLite file in a private directory |
| `REVIEW_ACCESS_FILE` | Absolute path to operator-owned, read-only enrollment JSON, initially `{}` |

The relay needs neither the App private key nor the AI key. Provision secrets
through the host secret manager. On Linux, launch WSGI from the reviewed
source using a separate Python virtual environment.

```bash
umask 077
python3 -m venv .venv
.venv/bin/python -m pip install 'gunicorn==27.0.1'
.venv/bin/gunicorn --bind 127.0.0.1:8080 --workers 2 'pilot.relay:create_app()'
```

Use one shared local SQLite file for all workers. The pilot has no distributed
queue. The relay creates a receipts table on first start. It records delivery
ID, body digest, job ID, issue time and the minimal request ticket. It never
stores the webhook body, patch, prompt or AI response. Claims consume the ticket
once. Tickets expire after 15 minutes. Subsequent enqueues clear expired ticket
data and remove receipts at seven days. Manage backups and secure deletion
separately.

### 4. Enroll one pilot repository

Start with a disposable repository and synthetic code. Copy the shape of
[access.json](../examples/access.json) into the private operator file. The
top-level key is the repository's **numeric ID as a string**. Each entry pins
the exact full name, installation ID and a list of authorized numeric user IDs.
Obtain IDs from the verified installation and repository data. Do not commit
live enrollment or keys to the tooling repository. Replace the file atomically.
A rename, transfer or reinstall requires an updated entry. Create the
`ai-review` label if the repository will use it.

For repositories already calling the original reusable workflow, retire that
caller separately when ready. Otherwise its automatic reviews will still run.

## Customize review guidance

Copy [the example](../examples/repository/ai-review.md) to `.github/ai-review.md`
on the target's default branch. Keep it short and focus on concrete invariants,
role boundaries, units, intentional trade-offs and failure examples. A PR
proposing new instructions is evaluated under the previously accepted guidance.
Its edits are visible as untrusted patch data. The [shared template](../prompts/pilot.md)
owns review scope, severity, evidence and response format.

An optional line beginning with `@context ` declares an exact relative path.
Declare up to ten small, non-sensitive files. A declared unchanged file comes
from the accepted base SHA. A changed file uses the blob listed in the PR, except
that the guidance file is never available as a head instruction. No glob,
arbitrary filesystem access, executable plugin or network tool is exposed.
The worker resolves base files by tree entries and refuses symlinks.

## Cost, data and failure boundaries

- One runner group per repository ID and PR. GitHub may replace older pending
  runs with newer ones in the same group. It does not cancel the active run.
  An identical successful snapshot and controller/model configuration skips AI
  work when the App comment remains intact. The second request still uses a
  short runner job. A changed base, head, title, description, model, template
  or controller commit permits a new review. A failed review can be retried.
- At most two model requests. The second is only for a bounded context request
  and resends the review input. Each allows 4,096 output tokens and a 120-second
  HTTP timeout. No automatic retries. Worker logs show attempted requests and
  provider-reported token counts, including how many calls reported usage.
  Counts with missing usage are partial. Apply a spending cap at the provider.
- The service receives title, up to 8,000 description characters, up to 5,000
  characters of the previous App comment, base guidance up to 12,000 bytes,
  paths and patches for up to 100 files and 96,000 patch characters. It may
  request up to three advertised text files totaling 48,000 bytes. Protect
  private code accordingly. Path filters catch some common credential files.
  They cannot detect every secret in arbitrary code, titles, patches or text.
  Prompt instructions and output validation cannot guarantee model accuracy
  or prevent all unwanted disclosure. Keep sensitive repositories unenrolled
  until their data is approved for this service.
- Missing patches, partial hunks, unsupported binary changes, invalid citations,
  truncated model output and upstream failures cannot produce a clean verdict.
  If authorization and the snapshot remain valid, the worker attempts a
  **Review incomplete** comment and fails the job. Access failures, stale
  requests, runner outages or GitHub errors can leave the PR without a new
  comment. The old comment always identifies its original SHAs.
- Diagnose missing reviews in order. Check App delivery response, controller
  Actions queue and environment approvals, then the worker result. HTTP 202
  means dispatched. HTTP 204 means ignored or deduplicated. HTTP 401 means the
  signature or claim credential failed. A 502 dispatch failure releases an
  unclaimed receipt for redelivery. HTTP 410 on claim means expired, consumed
  or disabled. After a consumed or expired job, send a **fresh** command.
- To disable enrollment, remove the entry. This blocks new dispatches and claims.
  Cancel already claimed controller runs separately. For immediate shutdown,
  suspend the installation and revoke credentials. Disabling the workflow and
  relay leaves target code and the existing reusable workflow unchanged.

## Verify before enabling real repositories

Run from this repository with Python 3.12+.

```bash
python3 -m unittest discover
actionlint examples/controller/review-pilot.yml
python3 -m venv /tmp/pr-review-contracts
/tmp/pr-review-contracts/bin/python -m pip install -r tests/requirements-contracts.txt
/tmp/pr-review-contracts/bin/python -m tests.contracts
```

The standard-library suite uses a loopback HTTP server, disposable SQLite,
signed events and recording GitHub and AI doubles. The optional contract suite
fetches digest-pinned public GitHub OpenAPI and Octokit examples. It validates
both request triggers, REST payloads, SDK response shapes and the workflow's
trust boundary. These checks do not call a live model or install an App.

For a live pilot, confirm these outcomes on a disposable repository before
authorizing any private source.

1. Opening, synchronizing, editing, unrelated labels and an unknown requester
   create zero controller jobs. Each authorized trigger works independently.
2. Use a synthetic owner-filter bug and a clean refactor. Verify the exact line,
   impact, regression check, SHA and advisory status. Compare the same cutoff
   change with and without an accepted domain rule. Verify the PR cannot change
   its own review instructions or endpoint.
3. Request an unchanged review twice. Verify one App comment and zero model calls
   on the second job. Push during an active review and confirm no stale result.
4. Simulate a provider refusal or timeout. Verify an incomplete review and
   unsuccessful job, then a successful fresh request. Remove enrollment and
   confirm new requests stop.
5. Record queue time, run time, attempted calls, token coverage and confirmed
   defects per request. Track false positives, missing results and provider
   cost separately. Keep merge authority with maintainers throughout the pilot.
