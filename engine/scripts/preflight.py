#!/usr/bin/env python3
"""usage: preflight.py <ID> <sha> <clone> <base>   deterministic checks of the commits base..sha (scripts/preflight.sh)
Rules from the repo profile; an empty one is off: PREFLIGHT_SUBJECT_MAX, PREFLIGHT_ASCII (added lines, except paths of
PREFLIGHT_ASCII_EXCLUDE), PREFLIGHT_COMMENT_MAX (lines of one added comment block), PREFLIGHT_FORBID_REGEX (commit
message and added comments); from config.env TRAILER_POLICY=forbid with TRAILER_REGEX. Always: exactly one commit, the
configured author, no conflict markers. Lengths are nits (fixed in the polish pass), the rest sends the task back.
Writes tasks/<ID>.preflight-<sha>.json. Exit 0 clean, 1 findings, 3 cannot check."""
import json, os, re, subprocess, sys

ORCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KINDS = {".py": "#", ".sh": "#", ".yaml": "#", ".yml": "#", ".js": "//", ".ts": "//", ".kt": "//", ".java": "//",
         ".c": "//", ".h": "//", ".cpp": "//", ".hpp": "//", ".ino": "//"}


def comment_kind(path):
    """the comment marker of a file type, None when unknown"""
    return KINDS.get(os.path.splitext(path or "")[1])


def is_comment(kind, line):
    t = line.strip()
    return t.startswith(kind) and not t.startswith("#!") or (kind == "//" and t.startswith(("/*", "* ", "*/")))


def trailing_comment(kind, line):
    return bool(re.search(r"\s" + re.escape(kind) + r"\s", line)) and not is_comment(kind, line)


def git(clone, *a):
    return subprocess.run(["git", "-C", clone, *a], capture_output=True, text=True, errors="replace", check=True).stdout


def check(clone, base, sha, env):
    find, nits = [], []
    rule = lambda k: (env.get(k) or "").strip()
    forbid = re.compile(rule("PREFLIGHT_FORBID_REGEX")) if rule("PREFLIGHT_FORBID_REGEX") else None
    skip = re.compile(rule("PREFLIGHT_ASCII_EXCLUDE")) if rule("PREFLIGHT_ASCII_EXCLUDE") else None
    commits = git(clone, "rev-list", f"{base}..{sha}").split()
    if len(commits) != 1:
        find.append(f"{len(commits)} commits above Base: one commit per task (amend)")
    for c in commits:
        author, body = git(clone, "log", "-1", "--format=%ae%n%B", c).split("\n", 1)
        if rule("GIT_EMAIL") and author != rule("GIT_EMAIL"):
            find.append(f"commit {c[:7]}: author {author} is not {rule('GIT_EMAIL')}")
        subj = body.split("\n", 1)[0]
        if rule("PREFLIGHT_SUBJECT_MAX") and len(subj) > int(rule("PREFLIGHT_SUBJECT_MAX")):
            nits.append(f"commit {c[:7]}: subject has {len(subj)} characters (max {rule('PREFLIGHT_SUBJECT_MAX')})")
        if forbid and forbid.search(body):
            find.append(f"commit {c[:7]}: the message has the forbidden token {forbid.search(body).group(0)}")
        if rule("TRAILER_POLICY") == "forbid" and rule("TRAILER_REGEX") and re.search(rule("TRAILER_REGEX"), body, re.I | re.M):
            find.append(f"commit {c[:7]}: remove the co-author trailer")
    path, n, block, start = None, 0, 0, 0
    cmax = int(rule("PREFLIGHT_COMMENT_MAX") or 0)

    def close():
        if cmax and block > cmax:
            nits.append(f"{path}:{start}: comment block of {block} lines (max {cmax})")
    for raw in git(clone, "diff", "-U0", "--no-color", "--no-ext-diff", base, sha).splitlines():
        if raw.startswith("+++ "):
            close(); block = 0; path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            close(); block = 0; n = int(re.search(r"\+(\d+)", raw).group(1))
        elif raw.startswith("+") and path:
            t, k = raw[1:], comment_kind(path)
            if rule("PREFLIGHT_ASCII") == "1" and not t.isascii() and not (skip and skip.search(path)):
                find.append(f"{path}:{n}: non-ASCII character (user texts belong in the i18n files)")
            if re.match(r"^(<{7}|>{7}|\|{7})( |$)", t):
                find.append(f"{path}:{n}: conflict marker")
            if k and is_comment(k, t):
                start = start if block else n; block += 1
                if forbid and forbid.search(t):
                    find.append(f"{path}:{n}: the comment has the forbidden token {forbid.search(t).group(0)}")
            else:
                close(); block = 0
            n += 1
    close()
    return find[:40], nits[:40]


def main():
    i, sha, clone, base = sys.argv[1:5]
    rep = {"type": "preflight", "task": i, "commit": sha, "base": base}
    try:
        find, nits = check(clone, base, sha, os.environ)
        rep.update(ok=not find, findings=find, nits=nits)
    except Exception as e:   # a broken check is no verdict: exit 3
        rep["error"] = str(e)[:500]; find = nits = []
    p = f"{ORCH}/tasks/{i}.preflight-{sha}.json"
    json.dump(rep, open(p + ".tmp", "w"), indent=1); os.replace(p + ".tmp", p)
    for f in find: print("  [fix]", f)
    for f in nits: print("  [nit, for the polish pass]", f)
    if "error" in rep:
        print("preflight error:", rep["error"], file=sys.stderr); return 3
    return 1 if find else 0


if __name__ == "__main__":
    sys.exit(main())
