#!/usr/bin/env python3
"""pr-hygiene — check that a PR body contains what the template requires.

Warn mode by default: prints a report and always exits 0.
--strict exits 1 on any failure (future CI gate).

Usage:
  ./hygiene.py 282                 # fetch body of PR #282 via gh
  ./hygiene.py --body body.md      # read the PR body from a file
  gh pr view 282 --json body --jq .body | ./hygiene.py
"""
import argparse
import os
import re
import subprocess
import sys

REPO = os.environ.get("REVIEW_REPO")
COMMENTS = re.compile(r"<!--.*?-->", re.S)
SOURCE_KEYS = ["github issue", "jira ticket", "slack thread", "email / attachment"]
NONE_MARKERS = {"n/a", "na", "none", "-", "–", "—"}


def is_none_marker(val):
    # val is already lowercased/stripped; "ไม่มี…" covers Thai "ไม่มี/ไม่มีข้อมูล/…"
    return val in NONE_MARKERS or val.startswith("ไม่มี")


def clean(text):
    return COMMENTS.sub("", text or "").strip()


def sections(body):
    """heading (lowercased) -> section text."""
    out = {}
    for part in re.split(r"^##\s+", body, flags=re.M)[1:]:
        lines = part.splitlines()
        out[lines[0].strip().lower()] = "\n".join(lines[1:])
    return out


def check_source(text):
    filled = []
    for line in clean(text).splitlines():
        low = line.strip().lower().lstrip("-* ").strip()
        for key in SOURCE_KEYS:
            if low.startswith(key + ":"):
                val = low.split(":", 1)[1].strip()
                if val and not is_none_marker(val):
                    filled.append(key)
    return filled


def check_contact(text):
    m = re.search(r"contact:\s*@([A-Za-z0-9][A-Za-z0-9-]*)", clean(text), re.I)
    return m.group(1) if m else None


def check_acceptance(text):
    txt = clean(text)
    txt = re.sub(r"^\s*-\s*\[[ xX]\]\s*$", "", txt, flags=re.M).strip()
    if not txt:
        return False, "empty — fill criteria or write n/a"
    if re.search(r"\bn/?a\b", txt, re.I):
        return True, "explicit n/a"
    return True, "filled"


def check_evidence(text):
    txt = clean(text)
    low = txt.lower()
    problems = []
    if "<paste" in low:
        problems.append("test output is still the <paste …> placeholder")
    for label, nxt in [("user-visible change", "unverified"), ("unverified", None)]:
        marker = f"**{label}:**"
        i = low.find(marker)
        if i == -1:
            problems.append(f"missing '{label}' field")
            continue
        end = low.find(f"**{nxt}:**") if nxt else len(low)
        if end == -1:
            end = len(low)
        if not txt[i + len(marker):end].strip():
            problems.append(f"'{label}' is empty")
    return problems


def main():
    p = argparse.ArgumentParser(description="PR body hygiene check")
    p.add_argument("pr", nargs="?", help="PR number (body fetched via gh)")
    p.add_argument("--body", help="read PR body from file instead")
    p.add_argument("--strict", action="store_true", help="exit 1 on failure")
    args = p.parse_args()

    if args.body:
        with open(args.body, encoding="utf-8") as f:
            body = f.read()
    elif args.pr:
        command = ["gh", "pr", "view", args.pr]
        if REPO:
            command.extend(["-R", REPO])
        command.extend(["--json", "body", "--jq", ".body"])
        body = subprocess.check_output(command, text=True)
    else:
        body = sys.stdin.read()

    sec = sections(body)

    results = []

    what = clean(sec.get("what & why", ""))
    results.append(("What & why filled", bool(what), "" if what else "empty"))

    filled = check_source(sec.get("source (how this work was requested)", ""))
    results.append((
        "Source: ≥1 traceable origin",
        bool(filled),
        ", ".join(filled) if filled else "all origins blank or n/a",
    ))

    contact = check_contact(sec.get("contact", ""))
    results.append((
        "Contact set",
        bool(contact),
        f"@{contact}" if contact else "no handle after 'Contact: @'",
    ))

    acc_ok, acc_detail = check_acceptance(sec.get("acceptance criteria", ""))
    results.append(("Acceptance criteria filled or n/a", acc_ok, acc_detail))

    ev = check_evidence(sec.get("evidence (required)", ""))
    results.append(("Evidence complete", not ev, "; ".join(ev) if ev else ""))

    failed = 0
    for name, ok, detail in results:
        mark = "PASS" if ok else "MISS"
        if not ok:
            failed += 1
        line = f"{mark}  {name}"
        if detail:
            line += f" — {detail}"
        print(line)

    print(f"\nhygiene: {len(results) - failed}/{len(results)} checks passed"
          + (" — warning only, not blocking" if failed and not args.strict else ""))
    if args.strict and failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
