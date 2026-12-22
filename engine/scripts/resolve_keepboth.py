#!/usr/bin/env python3
"""usage: resolve_keepboth.py <clone>   (needs merge.conflictStyle=diff3)
Keeps both sides (HEAD first) of hunks where both sides only ADDED lines: empty base section, no shared
non-blank line; an unclosed <section> gets its closing tag between them. Any other hunk (a line both sides
changed, delete/modify, binary) leaves every file untouched, exits 2, one line per file:
  REBASE CONFLICT (needs a hand resolve): <file>: <n> hunk(s)
Success: "<file>: <n> hunk(s) kept both" per file."""
import re, subprocess, sys

clone = sys.argv[1]
files = subprocess.run(["git", "-C", clone, "diff", "--name-only", "--diff-filter=U"], capture_output=True,
                       text=True).stdout.split()
pat = re.compile(r"<<<<<<< [^\n]*\n(.*?)(?:\|\|\|\|\|\|\| [^\n]*\n(.*?))?=======\n(.*?)>>>>>>> [^\n]*\n", re.S)


def merge(a, b):
    if a.count("<section") > a.count("</section>"):
        a += "      </section>\n"
    if a and not a.endswith("\n"):
        a += "\n"
    return a + b


def pure_add(m):
    """diff3 base present and empty, no non-blank line on both sides"""
    ours, base, theirs = m.group(1), m.group(2), m.group(3)
    if base is None or base.strip():
        return False
    return not ({l.strip() for l in ours.splitlines() if l.strip()} & {l.strip() for l in theirs.splitlines() if l.strip()})


out, bad = {}, []
for f in files:
    try:
        s = open(f"{clone}/{f}", encoding="utf-8").read()
    except (OSError, UnicodeDecodeError):
        bad.append((f, "not a text file")); continue
    ms = list(pat.finditer(s))
    refused = [m for m in ms if not pure_add(m)]
    s2 = pat.sub(lambda m: merge(m.group(1), m.group(3)), s)
    if not ms or "<<<<<<<" in s2 or ">>>>>>>" in s2:   # delete/modify, binary, or a marker the pattern missed
        bad.append((f, f"{len(refused) or 1} hunk(s)")); continue
    if refused:
        bad.append((f, f"{len(refused)} hunk(s)")); continue
    out[f] = (s2, len(ms))
for f, why in bad:
    print(f"REBASE CONFLICT (needs a hand resolve): {f}: {why}")
if bad:
    sys.exit(2)
for f, (s2, n) in out.items():
    open(f"{clone}/{f}", "w", encoding="utf-8").write(s2)
    print(f"{f}: {n} hunk(s) kept both")
