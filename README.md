# pr-review

## On-demand pilot

The opt-in [GitHub App pilot](docs/pilot.md) reviews enrolled repositories
only on `/review` or the `ai-review` label. A private Actions controller owns
the AI service and [shared template](prompts/pilot.md). Each repository can
add [local guidance](examples/repository/ai-review.md). Existing callers
continue unchanged.

The [advisory comment](docs/pilot.md#read-the-decision) leads with 🟢 PASS,
🟡 CAUTION, 🔴 BLOCK or ⚪ INCOMPLETE for the reviewed revision. It separates
specific defects and open questions from risk and blast radius. Expand the
area table for the evidence. CI and human approvals stay separate.
For a mixed or oversized diff, the App lists changes outside its text review.
Any skipped patch prevents a green result. An incomplete run explains the
failure without exposing upstream response bodies.

## Reusable workflow

Self-hosted PR review tooling, packaged as a **reusable GitHub Actions
workflow**: a deterministic PR-body hygiene check plus LLM code review with
pluggable endpoint, model, and per-profile prompts. Any repo adopts it with a
~10-line caller workflow. Stdlib-only Python — no dependencies beyond `gh`,
`python3`, and bash on the runner.

- The bot **never blocks** a PR: hygiene runs in warn mode and review findings
  are posted as a comment, not a required check.
- One comment per PR, updated in place (matched by an HTML marker) — no spam.
- LLM output is high-confidence-only and capped, tuned to minimize noise.

## Layout

```
.github/workflows/review.yml   reusable workflow (workflow_call)
scripts/run-review.sh          orchestrator: fetch → hygiene → reviews → upsert
scripts/review.py              LLM review client (OpenAI/Anthropic dialects)
scripts/hygiene.py             deterministic PR-body checker (warn-only)
prompts/default.md             runs on every PR
prompts/security.md            runs when label need-security-review is set
run-local.sh                   local wrapper (dry-run by default, --post to post)
```

## Adopt in a repo

1. Copy `caller.example.yml` from this repo to
   `.github/workflows/pr-review.yml` in the consuming repo:

   ```yaml
   name: PR review
   on:
     pull_request:
       types: [opened, synchronize, labeled, unlabeled]
   permissions:
     contents: read
     pull-requests: write
     issues: write   # PR conversation comments live under the issues API
   jobs:
     review:
       uses: whytobe/pr-review/.github/workflows/review.yml@main
       with:
         # default ["ubuntu-latest"] works for cloud endpoints; for a local
         # LLM on a self-hosted runner use your labels instead:
         runner: '["self-hosted","local-review"]'
         tooling_ref: main        # pin to the same ref as the uses: above
       secrets:
         REVIEW_API_KEY: ${{ secrets.REVIEW_API_KEY }}   # omit for local Ollama
   ```

2. Configure the model via the **caller repo's variables** (Settings →
   Secrets and variables → Actions → Variables): `REVIEW_BASE_URL`,
   `REVIEW_MODEL`, `REVIEW_FORMAT` — and optionally the `REVIEW_API_KEY`
   secret. The reusable workflow reads them from the caller's context
   directly; leave them unset for the local-Ollama default.

3. Optional extra profiles: create a label `need-<name>-review` on the PR and
   add `prompts/<name>.md` here. The label is ignored with a warning if the
   prompt file doesn't exist.

Note: the reusable workflow checks out this repo at `tooling_ref`, so this
repo must be readable from the runner — public repo, or a token with access.
Cross-organization callers require this repo to be **public** (GitHub allows
private reusable workflows only within the same org).

## Workflow inputs

| Input | Default | Meaning |
|---|---|---|
| `runner` | `'["ubuntu-latest"]'` | `runs-on` as a JSON array |
| `tooling_ref` | `main` | Ref of this repo to check out |
| secret `REVIEW_API_KEY` | (empty → `ollama`) | API key for cloud endpoints |

Model config is not an input: the reusable workflow reads `REVIEW_MODEL` /
`REVIEW_BASE_URL` / `REVIEW_FORMAT` from the **caller repo's** variables
context directly (a `vars` lookup in a called workflow resolves against the
caller, not this repo).

## Local usage

```bash
./run-local.sh 282             # dry run: print hygiene + review comment
./run-local.sh 282 --post      # upsert it as the PR comment
```

Or the pieces directly:

```bash
scripts/run-review.sh 282 OWNER/REPOSITORY --dry-run
gh pr view 282 -R OWNER/REPOSITORY --json body --jq .body | scripts/hygiene.py
git diff main...HEAD | scripts/review.py
```

## review.py configuration

Every CLI flag has an env-var equivalent (flag wins). Defaults point at local
Ollama so it runs with zero setup. Empty values fall back to the default.

| Env var | CLI flag | Default | Meaning |
|---|---|---|---|
| `REVIEW_BASE_URL` | `--base-url` | `http://localhost:11434/v1` | Endpoint base — everything before `/chat/completions` (openai) or `/messages` (anthropic) |
| `REVIEW_API_KEY` | `--api-key` | `ollama` | API key (`Authorization: Bearer` for openai, `x-api-key` for anthropic) |
| `REVIEW_MODEL` | `--model` | `ornith:9b` | Model id, passed through verbatim |
| `REVIEW_FORMAT` | `--format` | `openai` | Response dialect: `openai` or `anthropic` |
| `REVIEW_PROMPT_FILE` | `--prompt-file` | (built-in) | Path to a custom system prompt; overrides the built-in reviewer prompt |
| `REVIEW_MAX_TOKENS` | `--max-tokens` | `4096` | Response length cap |
| `REVIEW_MAX_DIFF_CHARS` | `--max-diff-chars` | `96000` | Diff truncation cap (warning on stderr when hit); override per repo via the `REVIEW_MAX_DIFF_CHARS` variable |
| `REVIEW_TIMEOUT` | `--timeout` | `600` | Request timeout, seconds |

## Runner prerequisites

`gh` (authenticated for the target repo), `python3`, bash. For a local LLM
endpoint the runner must also reach it (e.g. Ollama on the same machine).

## Design notes

- **Hygiene is deterministic** — no LLM, warn-only (`--strict` exists for a
  future blocking gate). Checks: What & why, ≥1 traceable Source origin,
  Contact handle, Acceptance criteria filled-or-n/a, Evidence complete.
- **Profiles map 1:1 to prompt files** — adding a review dimension is adding a
  file in `prompts/` and a label; no code change.
- **Thinking-mode reasoning is suppressed at two layers** — review.py sends
  `chat_template_kwargs: {"enable_thinking": false}` (retrying without it on
  endpoints that reject the field) and strips any leaked
  `<think>`/chain-of-thought from the answer before printing; if nothing
  usable remains it emits an explicit warning instead of dumping raw output.
- **The workflow posts with `GITHUB_TOKEN`** — the caller workflow must grant
  `pull-requests: write` and `issues: write` (PR conversation comments are
  served by the issues API, so `pull-requests: write` alone 404s there).
