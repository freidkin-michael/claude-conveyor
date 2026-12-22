#!/usr/bin/env python3
"""usage: janitor.py [--dry-run] [--quiet]
Removes what tasks that left the belt no longer need. Only paths of this orchestration dir, matched by the exact task id;
never /tmp, never containers. done: clone, review dirs, tasks/<ID>.* and the role transcripts go once the commit is
in main of the mirror (else the clone stays and the journal says so); one row stays in tasks/retired.list.
cancelled: review dirs and test logs go, the clone stays (it may hold the only copy of the work)."""
import datetime, fcntl, glob, json, os, re, shutil, subprocess, sys

ORCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRY, QUIET = "--dry-run" in sys.argv, "--quiet" in sys.argv


def drop(p):
    if not os.path.lexists(p):
        return
    if not QUIET:
        print(("would remove " if DRY else "removed ") + p)
    if DRY:
        return
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p, ignore_errors=True)
    else:
        os.remove(p)


def busy(path):
    """a live process works inside the path"""
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            continue
        if cwd == path or cwd.startswith(path + "/"):
            return True
    return False


def review_dirs(i):
    return [f"{ORCH}/review/{r}-{i}" for r in ("review", "designer", "design_reviewer", "inputs")]


def landed(i):
    return subprocess.run(["bash", f"{ORCH}/scripts/merged.sh", i], capture_output=True, timeout=300).returncode == 0


def note(text):
    when = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    open(ORCH + "/journal.md", "a").write(f"{when} | {text}\n")


def retire(i, fl):
    clone = f"{ORCH}/wt/exec-{i}"
    if busy(clone) or DRY:
        return
    if os.path.isdir(clone) and not landed(i):
        mark = f"{ORCH}/tasks/{i}.not-landed"
        if not os.path.exists(mark):
            open(mark, "w").close(); note(f"{i} | done, but its commit is not found in main: the clone is kept | {fl.get('sha', '')}")
        return
    try:
        title = open(f"{ORCH}/tasks/{i}.md").readline().strip("# \n")[:80]
    except OSError:
        title = ""
    for p in review_dirs(i) + [clone] + [p for p in glob.glob(f"{ORCH}/tasks/{i}.*") if not p.endswith(".flow.lock")]:
        drop(p)
    slug = re.sub(r"[^A-Za-z0-9]", "-", ORCH)
    for d in glob.glob(os.path.expanduser(f"~/.claude/projects/{slug}-*-{i}")):
        drop(d)
    with open(ORCH + "/tasks/retired.list", "a") as f:
        f.write(f"{i} {fl.get('sha', '')} merged {datetime.date.today()} {title}\n")
    note(f"{i} | retired after the merge: {title} | {fl.get('sha', '')}")


def main():
    for p in glob.glob(ORCH + "/tasks/T-*.flow.json"):
        i = os.path.basename(p)[:-len(".flow.json")]
        with open(f"{ORCH}/tasks/{i}.flow.lock", "a") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fl = json.load(open(p))
            except (OSError, ValueError):
                continue   # held by the daemon or a command, or unreadable: next time
            if fl.get("stage") == "done":
                retire(i, fl)
            elif fl.get("stage") == "cancelled":
                for q in review_dirs(i) + glob.glob(f"{ORCH}/tasks/{i}.test-*.log"):
                    drop(q)


if __name__ == "__main__":
    bad = [a for a in sys.argv[1:] if a not in ("--dry-run", "--quiet")]
    if bad:
        sys.exit(__doc__)
    main()
