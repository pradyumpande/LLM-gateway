#!/usr/bin/env python3
"""Fail if likely secrets are tracked by git or appear in git history.

Prints the file and the kind of secret only, never the match itself.
Fake example keys in tests are expected findings: review each one.
"""
import re
import subprocess
import sys

PATTERNS = {
    "groq key": r"gsk_[A-Za-z0-9]{20,}",
    "google api key": r"AIza[0-9A-Za-z_\-]{35}",
    "openrouter key": r"sk-or-v1-[0-9a-f]{20,}",
    "gateway key": r"gw_[A-Za-z0-9_\-]{30,}",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "remote postgres url": r"postgres(?:ql)?://[^\s:@/]+:[^\s@/]+@(?!localhost|postgres|127\.0\.0\.1|h/)[^\s/'\"]+",
    "remote redis url": r"rediss?://[^\s:@/]*:(?!<)[^\s@/]+@(?!localhost|redis|127\.0\.0\.1|<)[^\s/'\"]+",
}


def main() -> int:
    files = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.splitlines()
    findings = []
    for name in files:
        try:
            with open(name, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except OSError:
            continue
        for kind, rx in PATTERNS.items():
            if re.search(rx, text):
                findings.append((name, kind))
    # History that a push can publish: branches, tags and remote branches. Not
    # --all, which also walks local-only refs (stashes, tool checkpoints).
    for kind, rx in PATTERNS.items():  # count commits only
        out = subprocess.run(
            ["git", "log", "--branches", "--tags", "--remotes", "--oneline", "-G", rx],
            capture_output=True, text=True,
        ).stdout.strip()
        if out:
            findings.append(("<git history>", f"{kind} in {len(out.splitlines())} commit(s)"))
    for name, kind in findings:
        print(f"POSSIBLE SECRET: {name} ({kind})")
    print("CLEAN" if not findings else f"{len(findings)} finding(s): review each one")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
