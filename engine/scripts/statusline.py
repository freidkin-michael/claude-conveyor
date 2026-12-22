#!/usr/bin/env python3
"""The belt in Claude Code's status line: every stage, the tasks on it, and the progress of each task.
usage: statusline.py               print it (stdin: Claude Code's JSON, passed on to the status line that was there before)
       statusline.py --board       print it once, plain use in a terminal (belt board)
       statusline.py --install     put it into settings.json of Claude Code; the earlier status line stays above it
       statusline.py --remove      put the earlier one back
Reads files of tasks/ only."""
import glob, json, os, re, shutil, subprocess, sys, time

ORCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAGES = (("wait", "waiting"), ("design", "plan"), ("design_review", "plan review"), ("exec", "code"), ("docrev", "docs"),
          ("check", "tests"), ("final", "review"), ("ready", "ready"), ("stop", "needs you"))
JOB = {"design": "design", "design_review": "design_review", "exec": "exec", "docrev": "docrev", "check": "test", "final": "final"}
TYPICAL = {"design": 180, "design_review": 120, "exec": 900, "docrev": 60, "test": 600, "final": 120}   # until there is history
SETTINGS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "settings.json")
PREV = ORCH + "/tasks/statusline.prev.json"
C = {"dim": "2", "ok": "32", "bad": "1;31", "run": "36", "b": "1"}


def col(k, s):
    return f"\033[{C[k]}m{s}\033[0m"


def read(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def dur(s):
    s = int(s)
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h{s % 3600 // 60:02d}m" if s < 86400 else f"{s // 86400}d"


def typical(flows):
    """median seconds of each job over the tasks on file"""
    h = {}
    for f in flows:
        for t in f.get("timers") or []:
            if t.get("secs", 0) > 5:
                h.setdefault(t.get("job"), []).append(t["secs"])
    return {k: sorted(h[k])[len(h[k]) // 2] if len(h.get(k, [])) >= 3 else v for k, v in TYPICAL.items()}


def progress(f, typ):
    """(0..100, seconds in the running job or None, its typical seconds): the share of the task's usual time that is behind it"""
    st = f["stage"]
    if st in ("ready", "done"):
        return 100, None, 0
    st = f.get("escalated_from") or st if st in ("escalated", "hold") else st
    path = [x for x in ("design", "design_review", "exec", "check", "final") if not (f.get("nodesign") and x.startswith("design"))]
    if st not in path:
        return 0, None, 0
    n = path.index(st); w = [typ[JOB[x]] for x in path]; j = JOB[st]
    el = time.time() - f.get("t0", {}).get(j, time.time()) if f.get("jobs", {}).get(j) == "running" else None
    part = min(0.95, el / w[n]) if el is not None else 0
    return int(100 * (sum(w[:n]) + part * w[n]) / sum(w)), el, w[n]


def suite(f):
    """how far the running tests are: the last [ NN%] of the newest test log of this commit ('' = the runner prints none)"""
    for stage, name in (("compiled", "full suite"), ("source", "fast tests")):
        try:
            with open(f"{ORCH}/tasks/{f['id']}.test-{str(f.get('sha') or '')[:7]}.{stage}.log", "rb") as fh:
                fh.seek(0, 2); fh.seek(max(0, fh.tell() - 20000))
                m = re.findall(rb"\[ *(\d{1,3})%\]", fh.read())
        except OSError:
            continue
        if m:
            return f"{name} {int(m[-1])}%"
    return ""


def costs():
    n = {}
    try:
        with open(ORCH + "/tasks/costs.jsonl") as fh:
            for l in fh:
                try:
                    d = json.loads(l); n[d["id"]] = n.get(d["id"], 0) + (d.get("usd") or 0)
                except (ValueError, KeyError):
                    pass
    except OSError:
        pass
    return n


def daemon():
    """'' = runs, else what is wrong"""
    try:
        import fcntl
        with open(ORCH + "/tasks/conveyor.lock") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return "not running"
            except OSError:
                pass
        with open(ORCH + "/tasks/conveyor.alive") as f:
            age = time.time() - int(f.read())
        return f"silent for {dur(age)}" if age > 300 else ""
    except OSError:
        return "not running"
    except ValueError:
        return ""


def board(width=120, most=8):
    every = [f for f in (read(p) for p in glob.glob(ORCH + "/tasks/*.flow.json")) if isinstance(f, dict) and f.get("stage")]
    key = lambda f: int(re.sub(r"\D", "", f["id"]) or 0)
    act = sorted((f for f in every if f["stage"] not in ("done", "cancelled")), key=key)
    bad = daemon()
    if bad and not act:
        return []
    typ, usd, on = typical(every), costs(), {}
    for f in act:
        on.setdefault("stop" if f["stage"] in ("escalated", "hold") else f["stage"], []).append(f)
    cells = []
    for k, name in STAGES:
        t = on.get(k, [])
        if k == "docrev" and not t:
            continue
        ids = ",".join(f["id"] for f in t[:4]) + (f"+{len(t) - 4}" if len(t) > 4 else "")
        cells.append(col("bad" if k == "stop" else "ok" if k == "ready" else "run", f"{name} {ids}") if t else col("dim", f"{name} 0"))
    out = [col("bad", f"belt {bad}") + " " + " › ".join(cells) if bad else col("b", "belt ") + " › ".join(cells)]
    lim = read(ORCH + "/tasks/limit.json", {}) or {}
    if lim.get("until", 0) > time.time():
        out.append(col("bad", f"  usage limit: roles wait until {time.strftime('%H:%M', time.localtime(lim['until']))}"))
    order = {"stop": 0, "ready": 2}
    name = dict(STAGES)
    rows = sorted(act, key=lambda f: (order.get("stop" if f["stage"] in ("escalated", "hold") else f["stage"], 1), key(f)))
    for f in rows[:most]:
        i, st = f["id"], "stop" if f["stage"] in ("escalated", "hold") else f["stage"]
        pc, el, t = progress(f, typ)
        n = pc // 10
        bits = []
        if st == "stop":
            try:
                with open(f"{ORCH}/tasks/{i}.escalate.txt") as fh:
                    bits.append("".join(c if c.isprintable() else " " for c in fh.read(200)).strip())
            except OSError:
                pass
        elif el is not None:
            bits.append(f"{dur(el)} of ~{dur(t)}")
            live = read(f"{ORCH}/tasks/{i}.live.json", {}) or {}
            if st == "check":
                bits.append(suite(f))
            elif not live.get("done"):
                bits.append(f"{live.get('model', '')}, step {live.get('turns', 0)}" + (f": {live['last']}" if live.get("last") else ""))
        elif st == "wait":
            bits.append("waits for " + ", ".join(str(w.get("dep")) for w in f.get("waits") or [] if isinstance(w, dict)))
        elif st != "ready":
            nb = f.get("not_before", 0) - time.time()
            bits.append(f"retry in {dur(nb)}" if nb > 0 else f"queued {dur(time.time() - f.get('since', time.time()))}")
        rounds = sum(1 for x in f.get("timers") or [] if x.get("job") == "exec") + (st == "exec" and el is not None)
        if rounds > 1:
            bits.append(f"pass {rounds}")
        if usd.get(i):
            bits.append(f"${usd[i]:.2f}")
        head = f"  {i:6} {'█' * n}{'░' * (10 - n)} {pc:3}% {name[st]}"
        tail = " · ".join(b for b in bits if b)
        room = max(10, width - len(head) - 3)
        out.append(col("bad" if st == "stop" else "ok" if st == "ready" else "run", head) + (" " + (tail if len(tail) <= room else tail[:room - 1] + "…") if tail else ""))
    if len(rows) > most:
        out.append(col("dim", f"  and {len(rows) - most} more: " + ", ".join(f["id"] for f in rows[most:most + 12])))
    return out


def settings(change):
    p = os.path.realpath(SETTINGS)
    s = {}
    if os.path.exists(p):
        with open(p) as f:
            s = json.load(f)   # a broken file raises: never overwritten
    old = json.dumps(s, sort_keys=True)
    msg = change(s)
    if json.dumps(s, sort_keys=True) != old:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".belt.tmp"
        with open(tmp, "w") as f:
            json.dump(s, f, indent=2, ensure_ascii=False); f.write("\n")
        if os.path.exists(p):
            shutil.copymode(p, tmp)
        os.replace(tmp, p)
    print(msg)


def install(s):
    cur = s.get("statusLine") or None
    mine = f"python3 '{os.path.abspath(__file__)}'"
    if cur and cur.get("command") == mine:
        return "status line: already there"
    if cur and "scripts/statusline.py'" in cur.get("command", ""):   # another belt's: take its earlier line over
        m = re.search(r"'(.*)/scripts/statusline\.py'", cur["command"]); cur = read(f"{m[1]}/tasks/statusline.prev.json") if m else None
    with open(PREV, "w") as f:
        json.dump(cur, f)
    s["statusLine"] = {"type": "command", "command": mine, "refreshInterval": 5}
    return "status line: the belt is shown under your own line (belt statusline --remove takes it out)"


def remove(s):
    if "scripts/statusline.py'" not in (s.get("statusLine") or {}).get("command", ""):
        return "status line: not the belt's, nothing changed"
    prev = read(PREV)
    if prev:
        s["statusLine"] = prev
    else:
        s.pop("statusLine")
    return "status line: the earlier one is back"


def main():
    a = sys.argv[1:]
    if a in (["--install"], ["--remove"]):
        try:
            return settings(install if a == ["--install"] else remove)
        except (OSError, ValueError) as e:
            sys.exit(f"status line not changed: {e}")
    if a == ["--board"]:
        return print("\n".join(board(shutil.get_terminal_size().columns, 100)) or "belt not running, no tasks")
    data = "" if sys.stdin.isatty() else sys.stdin.read()
    prev = read(PREV)
    if prev and prev.get("command"):
        try:
            o = subprocess.run(["bash", "-c", prev["command"]], input=data, capture_output=True, text=True, timeout=5).stdout.rstrip("\n")
            if o:
                print(o)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        for l in board(int(os.environ.get("COLUMNS") or 120) - 4):
            print(l)
    except Exception as e:   # a non-zero exit would blank the whole line
        print(f"belt: {type(e).__name__}: {e}"[:120])


if __name__ == "__main__":
    main()
