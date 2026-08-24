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

# --- hygiene (captured so the comment can show a one-line summary) ------------
python3 "$TOOL_DIR/scripts/hygiene.py" --body "$work/body.md" \
  > "$work/hygiene.txt" 2>&1 || true
hyg_line=$(grep -m1 -o 'hygiene: [0-9]*/[0-9]* checks passed' "$work/hygiene.txt" || true)
hyg_summary="${hyg_line#hygiene: }"
hyg_passed="${hyg_summary%%/*}"
hyg_total="${hyg_summary#*/}"; hyg_total="${hyg_total%% *}"

# count_items FILE -> "findings questions" (numbered items / question bullets)
count_items() {
  python3 - "$1" <<'PY'
import re, sys
t = open(sys.argv[1]).read()
def sect(header):
    m = re.search(r"^\*\*" + header + r"\*\*[^\n]*\n(.*?)(?=^\*\*|\Z)", t, re.M | re.S)
    return m.group(1) if m else ""
f = len(re.findall(r"^\d+\.", sect("(?:Security )?[Ff]indings"), re.M))
q = len(re.findall(r"^\s*(?:[-*]|\d+\.)\s+\S", sect("Questions"), re.M))
print(f, q)
PY
}

# --- run review profiles --------------------------------------------------------
total_findings=0
total_questions=0
failed_profiles=0
for p in $profiles; do
  out="$work/review-$p.txt"
  if python3 "$TOOL_DIR/scripts/review.py" --diff "$work/diff.patch" \
      --prompt-file "$TOOL_DIR/prompts/$p.md" > "$out" 2> "$work/review-$p.err"; then
    read -r f q <<< "$(count_items "$out")"
    total_findings=$((total_findings + f))
    total_questions=$((total_questions + q))
    label=""
    [ "$f" -gt 0 ] && label="⚠️ $f findings"
    [ "$q" -gt 0 ] && label="${label:+$label · }❓ $q questions"
    [ -z "$label" ] && label="✅ no findings"
  else
    failed_profiles=$((failed_profiles + 1))
    label="❌ failed"
  fi
  printf '%s\n' "$label" > "$work/label-$p"
done

# --- top-level verdict -----------------------------------------------------------
verdict=""
if [ -n "$hyg_passed" ]; then
  if [ "$hyg_passed" -eq "$hyg_total" ]; then verdict="✅ hygiene $hyg_passed/$hyg_total"
  else verdict="⚠️ hygiene $hyg_passed/$hyg_total"; fi
fi
if [ "$total_findings" -gt 0 ]; then
  verdict="${verdict:+$verdict · }⚠️ $total_findings findings"
fi
if [ "$total_questions" -gt 0 ]; then
  verdict="${verdict:+$verdict · }❓ $total_questions questions"
fi
if [ "$failed_profiles" -gt 0 ]; then
  # NB: pluralize via a plain variable — `$( [ x ] && echo s )` would make the
  # assignment exit non-zero and kill the script under `set -e`.
  if [ "$failed_profiles" -ne 1 ]; then pl="s"; else pl=""; fi
  verdict="${verdict:+$verdict · }❌ $failed_profiles profile${pl} failed"
fi
if [ "$total_findings" -eq 0 ] && [ "$total_questions" -eq 0 ] && [ "$failed_profiles" -eq 0 ]; then
  verdict="${verdict:+$verdict · }✅ no findings"
fi

# --- compose the comment ------------------------------------------------------
{
  echo "$MARKER"
  echo "## 🤖 Automated PR review"
  echo
  echo "**Verdict:** ${verdict:-n/a}"
  echo
  echo "<details>"
  echo "<summary>🧼 PR hygiene${hyg_summary:+ — $hyg_summary}</summary>"
  echo
  echo '```text'
  cat "$work/hygiene.txt"
  echo '```'
  echo
  echo "</details>"
  for p in $profiles; do
    echo
    echo "### 🔍 \`$p\` — $(cat "$work/label-$p")"
    echo
    if [ -s "$work/review-$p.txt" ]; then
      cat "$work/review-$p.txt"
    else
      echo "_⚠️ profile \`$p\` failed — endpoint/model problem, see runner logs_"
    fi
  done
  echo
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
