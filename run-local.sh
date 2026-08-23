#!/usr/bin/env bash
# run-local.sh — local convenience wrapper around scripts/run-review.sh
# (the same script the reusable GitHub Actions workflow runs).
#
# Usage:
#   ./run-local.sh 282             # dry run: print the review comment
#   ./run-local.sh 282 --post      # upsert it as the PR comment
#
# Endpoint/model/auth come from the REVIEW_* env vars review.py reads
# (default: local Ollama + ornith:9b). REVIEW_REPO optionally picks the repo;
# otherwise gh resolves the repository from the current checkout.
set -euo pipefail

[ $# -ge 1 ] || { echo "usage: $0 <pr-number> [--post]"; exit 2; }
PR="$1"; POST=0
[ "${2:-}" = "--post" ] && POST=1

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
REPO="${REVIEW_REPO:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}"

if [ "$POST" = 1 ]; then
  exec bash "$SCRIPT_DIR/scripts/run-review.sh" "$PR" "$REPO"
else
  exec bash "$SCRIPT_DIR/scripts/run-review.sh" "$PR" "$REPO" --dry-run
fi
