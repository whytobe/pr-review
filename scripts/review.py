#!/usr/bin/env python3
"""pr-review — send a PR diff to a configurable LLM endpoint, print the review.

Config via env vars (CLI flags override):
  REVIEW_BASE_URL   endpoint base incl. /v1, e.g.
                      http://localhost:11434/v1   (Ollama, OpenAI-compatible)
                      https://api.anthropic.com/v1 (Anthropic)
  REVIEW_API_KEY    API key (default "ollama" for local)
  REVIEW_MODEL      model id, e.g. ornith:9b, deepseek-v4-flash-0731
  REVIEW_FORMAT     openai | anthropic   (default openai)
  REVIEW_PROMPT_FILE optional file with a custom system prompt (overrides built-in)
  REVIEW_MAX_TOKENS response cap         (default 2048)
   REVIEW_MAX_DIFF_CHARS diff size cap    (default 96000)
  REVIEW_TIMEOUT    request seconds      (default 600)

Usage:
  git diff main...HEAD | ./review.py
  ./review.py --diff changes.diff
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

SYSTEM_PROMPT = (
    "You are a senior code reviewer. Review the pull request diff the user "
    "provides. Focus on: (1) bugs and logic errors, (2) security issues, "
    "(3) missing edge cases or error handling, (4) maintainability concerns. "
    "Be specific: cite file names and lines from the diff. Skip style "
    "nitpicks and filler praise. If the diff looks fine, say so briefly. "
    "Do not show your reasoning: begin your reply with **Findings**, "
    "**Questions**, or 'No issues found.' Judge only from the diff itself; "
    "never assert facts about external packages or versions from memory."
)

USER_TEMPLATE = "Review this pull request diff:\n\n```diff\n{diff}\n```\n"

# Thinking-mode models (Qwen3 etc.) may leak chain-of-thought into the answer
# text. Best-effort rescue: keep only the final findings/questions block.
THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
FINDINGS_ANCHOR = re.compile(r"^\*\*(?:Security )?[Ff]indings\*\*", re.MULTILINE)
QUESTIONS_ANCHOR = re.compile(r"^\*\*Questions\*\*", re.MULTILINE)
# Optional **bold** tolerated: models sometimes write "**No issues found.**".
NO_ISSUES_ANCHOR = re.compile(
    r"^\*{0,2}No (?:security )?issues found\.(?:\*\*)?", re.MULTILINE
)


def sanitize_review(text):
    """Return the review with any leaked reasoning stripped.

    Keeps the text from the last findings anchor (the final answer block);
    falls back to questions / no-issues anchors. Returns "" when nothing
    usable remains.
    """
    text = THINK_BLOCK.sub("", text).strip()
    if not text:
        return ""
    for anchor in (FINDINGS_ANCHOR, QUESTIONS_ANCHOR):
        matches = list(anchor.finditer(text))
        if matches:
            return text[matches[-1].start() :].strip()
    match = NO_ISSUES_ANCHOR.search(text)
    if match:
        return text[match.start() :].strip()
    return ""


def env(name, default):
    # Treat an empty value as unset so unset `${{ vars.X }}` in the workflow
    # (which expands to "") does not override the default.
    return os.environ.get(name) or default


def build_request(fmt, base, key, model, system, user_text, max_tokens):
    base = base.rstrip("/")
    if fmt == "openai":
        url = base + "/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
            "max_tokens": max_tokens,
            "stream": False,
            # Suppress thinking-mode reasoning for Qwen3-style models; servers
            # that reject the unknown field are retried without it (see main).
            "chat_template_kwargs": {"enable_thinking": False},
        }
    elif fmt == "anthropic":
        url = base + "/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user_text}],
        }
    else:
        sys.exit(f"unknown REVIEW_FORMAT: {fmt} (use openai|anthropic)")
    return url, headers, body


def extract_text(fmt, payload):
    if fmt == "openai":
        return payload["choices"][0]["message"]["content"]
    return "".join(
        b.get("text", "")
        for b in payload.get("content", [])
        if b.get("type") == "text"
    )


def main():
    p = argparse.ArgumentParser(description="LLM PR review client")
    p.add_argument("--diff", help="diff file (default: stdin)")
    p.add_argument("--base-url", default=env("REVIEW_BASE_URL", "http://localhost:11434/v1"))
    p.add_argument("--api-key", default=env("REVIEW_API_KEY", "ollama"))
    p.add_argument("--model", default=env("REVIEW_MODEL", "ornith:9b"))
    p.add_argument("--format", default=env("REVIEW_FORMAT", "openai"))
    p.add_argument("--prompt-file", default=env("REVIEW_PROMPT_FILE", ""))
    p.add_argument("--max-tokens", type=int, default=int(env("REVIEW_MAX_TOKENS", "4096")))
    p.add_argument("--max-diff-chars", type=int, default=int(env("REVIEW_MAX_DIFF_CHARS", "96000")))
    p.add_argument("--timeout", type=int, default=int(env("REVIEW_TIMEOUT", "600")))
    args = p.parse_args()

    if args.diff:
        with open(args.diff, encoding="utf-8", errors="replace") as f:
            diff = f.read()
    else:
        diff = sys.stdin.read()
    if not diff.strip():
        sys.exit("empty diff")

    truncated = len(diff) > args.max_diff_chars
    if truncated:
        diff = diff[: args.max_diff_chars]
        print(
            f"warning: diff truncated to {args.max_diff_chars} chars",
            file=sys.stderr,
        )

    system = SYSTEM_PROMPT
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8") as f:
            system = f.read().strip()
        if not system:
            sys.exit(f"prompt file is empty: {args.prompt_file}")

    url, headers, body = build_request(
        args.format, args.base_url, args.api_key, args.model, system,
        USER_TEMPLATE.format(diff=diff), args.max_tokens,
    )
    def post(url, headers, body):
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=args.timeout) as resp:
                return json.load(resp), None
        except urllib.error.HTTPError as e:
            return None, e
        except urllib.error.URLError as e:
            sys.exit(f"cannot reach {url}: {e.reason}")

    payload, err = post(url, headers, body)
    if err and err.code in (400, 422) and "chat_template_kwargs" in body:
        # Endpoint rejects the unknown field (e.g. strict OpenAI API) — retry
        # once without it.
        del body["chat_template_kwargs"]
        print("warning: endpoint rejected chat_template_kwargs — retrying without it", file=sys.stderr)
        payload, err = post(url, headers, body)
    if err:
        sys.exit(f"HTTP {err.code} from {url}: {err.read().decode(errors='replace')[:500]}")

    raw = extract_text(args.format, payload)
    review = sanitize_review(raw)
    if not review:
        print(
            "warning: model returned no usable findings; raw output follows\n"
            + raw[:2000],
            file=sys.stderr,
        )
        review = "> ⚠️ Review produced no usable findings — see runner logs for raw model output."
    if truncated:
        review += "\n\n> ⚠️ Review based on a truncated diff."
    print(review)


if __name__ == "__main__":
    main()
