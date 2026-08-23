#!/usr/bin/env bash
# run-review.sh — review one PR end to end and upsert a single PR comment.
#
# Steps (same as the reusable GitHub Actions workflow):
#   1. fetch PR diff + body + labels via gh
#   2. deterministic PR-body hygiene check (warn-only)
#   3. LLM review: the `default` profile always runs; each label
#      `need-<name>-review` adds prompts/<name>.md if it exists
#   4. upsert one comment per PR (matched by an HTML marker, never duplicated)
#
# Usage:
#   run-review.sh <pr-number> <owner/repo> [--dry-run]
#   --dry-run   print the comment instead of posting it
#
# Endpoint/model/auth come from the REVIEW_* env vars review.py reads
# (default: local Ollama + ornith:9b). Requires: gh (authenticated), python3.
set -euo pipefail

[ $# -ge 2 ] || { echo "usage: $(basename "$0") <pr-number> <owner/repo> [--dry-run]" >&2; exit 2; }
PR="$1"; REPO="$2"; DRY_RUN=0
[ "${3:-}" = "--dry-run" ] && DRY_RUN=1

TOOL_DIR="$(cd "$(dirname "$0")/.." && pwd)"   # tooling repo root
MARKER="<!-- pr-review:bot -->"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

echo "==> PR #$PR in $REPO: fetching diff, body, labels" >&2
gh pr diff "$PR" -R "$REPO" > "$work/diff.patch"
gh pr view "$PR" -R "$REPO" --json body --jq '.body' > "$work/body.md"
gh pr view "$PR" -R "$REPO" --json labels --jq '.labels[].name' > "$work/labels.txt"
echo "    diff: $(wc -c < "$work/diff.patch" | tr -d ' ') bytes" >&2

# --- select profiles: default + one per need-<name>-review label ------------
profiles="default"
while IFS= read -r label; do
  case "$label" in
    need-*-review)
      name="${label#need-}"; name="${name%-review}"
      if [ -f "$TOOL_DIR/prompts/$name.md" ]; then
        profiles="$profiles $name"
      else
        echo "    label '$label' has no prompts/$name.md — skipped" >&2
      fi
      ;;
  esac
done < "$work/labels.txt"
echo "    profiles: $profiles" >&2

# --- compose the comment ------------------------------------------------------
{
  echo "$MARKER"
  echo "## 🤖 Automated PR review"
  echo
  echo "### 🧼 PR hygiene"
  echo '```text'
  python3 "$TOOL_DIR/scripts/hygiene.py" --body "$work/body.md" 2>&1 || true
  echo '```'
  echo
  for p in $profiles; do
    echo "### Review profile: \`$p\`"
    echo
    if ! python3 "$TOOL_DIR/scripts/review.py" --diff "$work/diff.patch" \
        --prompt-file "$TOOL_DIR/prompts/$p.md" 2>&1; then
      echo "_⚠️ profile \`$p\` failed — endpoint/model problem, see logs_"
    fi
    echo
  done
  echo "---"
  echo "_Automated assist (warn-only, not a substitute for human review)." \
       "Model: \`${REVIEW_MODEL:-ornith:9b}\` · format: \`${REVIEW_FORMAT:-openai}\`._"
} > "$work/comment.md"

# --- upsert ---------------------------------------------------------------
if [ "$DRY_RUN" = 1 ]; then
  echo "==> dry run: comment that would be posted" >&2
  cat "$work/comment.md"
  exit 0
fi

# Note: `// empty` + a -n test, not `!= "null"` — gh api --jq prints NOTHING
# (not "null") when the filter yields null, so the captured value is "".
existing=$(gh api "repos/$REPO/issues/$PR/comments" --paginate \
  --jq "([.[] | select(.body | contains(\"$MARKER\")) | .id] | .[0]) // empty")
if [ -n "$existing" ]; then
  gh api -X PATCH "repos/$REPO/issues/comments/$existing" \
    -F body=@"$work/comment.md" > /dev/null
  echo "==> updated existing comment $existing" >&2
else
  gh api -X POST "repos/$REPO/issues/$PR/comments" \
    -F body=@"$work/comment.md" > /dev/null
  echo "==> created new comment" >&2
fi
