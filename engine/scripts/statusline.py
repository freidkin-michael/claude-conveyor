#!/usr/bin/env python3
"""The belt in Claude Code's status line: every stage, the tasks on it with their progress, what waits for you, the queue, pools, models.
usage: statusline.py               print it (stdin: Claude Code's JSON, passed on to the status line that was there before)
       statusline.py --board       print it once, plain use in a terminal (belt board)
       statusline.py --install     put it into settings.json of Claude Code; the earlier status line stays above it
       statusline.py --remove      put the earlier one back
STATUS_HEAD=own in config.env: the first line is folder, usage limits, model and context instead of the earlier status line.
Reads files of tasks/, models.conf and config.env only."""
import fcntl, functools, glob, json, os, re, shutil, subprocess, sys, time

ORCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOB = {"design": "design", "design_review": "design_review", "exec": "exec", "docrev": "docrev", "check": "test", "final": "final"}
TYPICAL = {"design": 180, "design_review": 120, "exec": 900, "docrev": 60, "test": 600, "final": 120}   # until there is history
SETTINGS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "settings.json")
SILENT = 180   # seconds without a finished test after which the row turns red
PREV = ORCH + "/tasks/statusline.prev.json"
C = {"dim": "2", "bad": "1;31", "run": "1;36", "b": "1", "go": "1;32", "you": "1;33"}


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


def tests(p):
    """(percent or None, tests done) of a pytest log. A line gets its [ NN%] only when it is full; the tests of the open line are
    counted with the share of the lines before it. Another runner that prints [ NN%]: the last one"""
    with open(p, "rb") as fh:
        text = fh.read(400000).decode("utf-8", "replace")
    n = pc = 0
    for m in re.finditer(r"(?m)^([.sxXFE]+) *\[ *(\d{1,3})%\]", text):
        n, pc = (n if int(m[2]) >= pc else 0) + len(m[1]), int(m[2])     # a lower percent: a second run in the same log
    last = text.rsplit("\n", 1)[-1]
    more = len(last) if re.fullmatch(r"[.sxXFE]+", last) else 0
    if more and pc == 100:
        n = pc = 0
    if n and pc:
        return (min(99, int(pc + more * pc / n)) if more else pc), n + more
    m = re.findall(r"\[ *(\d{1,3})%\]", text)
    return (int(m[-1]) if m and not more else None), more


def suite(f):
    """how far the running tests are, `name NN%`, from the newest test log of this commit ('' = the runner prints none)"""
    for stage, name in (("compiled", "full suite"), ("source", "fast tests")):
        try:
            pc = tests(f"{ORCH}/tasks/{f['id']}.test-{str(f.get('sha') or '')[:7]}.{stage}.log")[0]
        except OSError:
            continue
        if pc is not None:
            return f"{name} {pc}%"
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


def bar(pc):
    n = max(0, min(10, int(pc / 10)))
    return "[" + "#" * n + "-" * (10 - n) + f"] {pc:.0f}%"


def meta(i, key):
    """a field of the task file, '' = none"""
    try:
        with open(f"{ORCH}/tasks/{i}.md") as fh:
            return next((l.split(":", 1)[1].strip() for l in fh if l.lower().startswith(f"- {key.lower()}:")), "")
    except OSError:
        return ""


def setting(key, d=""):
    try:
        with open(ORCH + "/config.env") as fh:
            v = [l.split("=", 1)[1].split(" #")[0].strip().strip("'\"") for l in fh if l.startswith(key + "=")]
        return v[-1] if v else d
    except OSError:
        return d


def tag(i):
    """T-4![repo]: the task, ! = high risk, its repo when it names one"""
    r = meta(i, "Repo").split(" ")[0]
    return i + ("!" if meta(i, "Risk").lower().startswith("high") else "") + (f"[{r}]" if r else "")


def ago(t):
    return "" if not t else dur(max(0, time.time() - t))


def held(p):
    """does a program hold the lock on this file?"""
    try:
        with open(p) as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def gate(f, t0):
    """the executor's own test run (scripts/run_tests.sh): (percent or None, words, when its log changed); None when none is on"""
    q = f"{ORCH}/tasks/{f['id']}."
    logs = [(os.path.getmtime(p), p) for p in glob.glob(q + "selfgate-*.tests.log") + glob.glob(q + "quick.tests.log")]
    if not logs or max(logs)[0] < t0:
        return None
    at, p = max(logs); own = p.endswith(".quick.tests.log")
    if not held(q + "testrun"):
        done = p[:-len(".tests.log")] + ".json"     # the self-gate writes it at its end
        return None if own or os.path.exists(done) and os.path.getmtime(done) >= at else (100, "self-gate: acceptance commands", at)
    pc, n = tests(p); name = "own tests" if own else "self-gate tests"
    return pc, name if pc is not None else f"{name}: {n} done" if n else f"{name}: no output yet", at


def again(f):
    """(pass, why, the first finding) of a stage that a task goes through once more; (1, "", "") the first time"""
    st = f["stage"]
    if st in ("design", "design_review"):
        n, open_ = f.get("design_round") or 1, f.get("open_design_blocking")
    else:
        n = sum(1 for x in f.get("timers") or [] if x.get("job") == "exec") + (st == "exec")
        open_ = f.get("open_blocking")
    if n < 2:
        return 1, "", ""
    if st == "exec" and f.get("test_loops"):
        return n, "red tests to fix", ""
    open_ = [x for x in open_ if isinstance(x, dict)] if isinstance(open_, list) else []
    if not open_:
        return n, "", ""
    k = f"{len(open_)} finding{'s' if len(open_) > 1 else ''}"
    first = "".join(c if c.isprintable() else " " for c in str(open_[0].get("issue") or ""))[:160]
    return n, k + (" to fix" if st in ("design", "exec") else " to check again"), first


def running(f, typ, usd):
    """one task at work: its id, time, the bar of its stage, what it does now"""
    i, st = f["id"], f["stage"]
    _all, el, t = progress(f, typ)
    if el is None:
        nb = f.get("not_before", 0) - time.time()
        n, why, _first = again(f)
        return tag(i) + " " + (f"pass {n}{': ' + why if why else ''}, " if n > 1 else "") + col("dim", f"retry in {dur(nb)}" if nb > 0 else f"queued {ago(f.get('since'))}")
    live = read(f"{ORCH}/tasks/{i}.live.json", {}) or {}
    t0, pc, what, log, test = time.time() - el, min(95, 100 * el / t) if t else 0, "", live.get("at"), None     # test: when one last ended
    if st == "check":
        what = suite(f); m = re.search(r"(\d+)%$", what); pc = int(m[1]) if m else pc
        what = re.sub(r" \d+%$", "", what) or "no test output yet"
        logs = [os.path.getmtime(p) for p in glob.glob(f"{ORCH}/tasks/{i}.test-*.log")]; log = max(logs) if logs else None
        test = log if m else None
    elif st in ("exec", "docrev"):
        g = gate(f, t0)
        if g and not live.get("done"):
            what, pc, log = g[1], g[0], None; test = g[2] if "acceptance" not in what else None
    if not what:
        what = {"design": "writes the plan", "design_review": "checks the plan", "exec": "writes the code", "docrev": "checks the docs", "final": "reviews"}.get(st, st)
    if el > t:
        what += f", longer than the usual {dur(t)}"
    quiet = time.time() - test if test else 0
    late = " " + col("bad", f"no test ended for {dur(quiet)}") if quiet > SILENT else ""
    n, why, first = again(f)
    if n > 1:
        what = f"pass {n}{': ' + why if why else ''}, {what}"
    bits = [f"last test {ago(test)} ago" if test and not late else f"log {ago(log)} ago" if log and not test else "", f"${usd[i]:.2f}" if usd.get(i) else ""]
    if st != "check" and not live.get("done"):
        bits.append(f"{live.get('model', '')} turn {live.get('turns', 0)}" + (f": {live['last']}" if live.get("last") else ""))
    if first:
        bits.append("| " + first)
    return f"{tag(i)} {dur(el)} " + col("go", (f"{bar(pc)} " if pc is not None else "") + what) + late + " " + col("dim", " ".join(b for b in bits if b))


def head(data):
    """folder, usage limits, model and context, from Claude Code's JSON; '' = nothing known"""
    try:
        d = json.loads(data)
    except ValueError:
        return ""
    get = lambda *k: functools.reduce(lambda a, x: a.get(x) if isinstance(a, dict) else None, k, d)
    cwd, home = get("workspace", "current_dir") or get("cwd") or "", os.path.expanduser("~")
    bits = ["~" + cwd[len(home):] if cwd == home or cwd.startswith(home + "/") else cwd]
    for name, k in (("5h", "five_hour"), ("7d", "seven_day")):
        v = get("rate_limits", k, "used_percentage")
        bits.append(f"{name} {bar(v)}" if isinstance(v, (int, float)) else "")
    bits.append(get("model", "display_name") or "")
    v = get("context_window", "used_percentage")
    bits.append(f"ctx {bar(v)}" if isinstance(v, (int, float)) else "")
    return " | ".join(b for b in bits if b)


def models():
    """the rows of models.conf in one line"""
    short = {"designer": "design", "design_reviewer": "d-rev", "executor": "exec", "executor_strong": "exec+", "executor_polish": "polish",
             "reviewer_interim": "rev", "reviewer_final": "rev-f", "docs_reviewer": "docs"}
    cut = {"sonnet": "son", "medium": "med", "fable": "fab", "haiku": "hai"}
    rows, off, instead = {}, set(), {}
    try:
        with open(ORCH + "/models.conf") as fh:
            conf = [w for w in (l.split("#")[0].split() for l in fh) if w]
    except OSError:
        return ""
    for w in conf:
        if w[0] == "unavailable":
            off.update(w[1:])
        elif w[0] == "fallback" and len(w) > 2:
            instead[w[1]] = w[2]
    for w in conf:
        if len(w) >= 3 and w[0] in short:
            m = instead.get(w[2], w[2]) if w[2] in off else w[2]
            rows.setdefault(w[0], []).append((w[1], "/".join(cut.get(x, x) for x in [m, *w[3:4]])))
    out = []
    for r, v in rows.items():
        base = next((m for k, m in v if k == "*"), v[0][1]); more = [f"{k}:{m}" for k, m in v if k != "*" and m != base]
        out.append(f"{short[r]} {base}" + (f"({' '.join(more)})" if more else ""))
    return " ".join(out)


ROWS = (("DESIGN", ("design", "design_review"), "design"), ("EXEC", ("exec", "docrev"), "exec"), ("TEST", ("check",), "test"), ("REVIEW", ("final",), "review"))


def fit(s, width):
    """at most `width` visible characters; the colours do not count"""
    out, n = "", 0
    for part in re.split(r"(\033\[[0-9;]*m)", s):
        if part.startswith("\033["):
            out += part
        else:
            out += part[:max(0, width - n)]; n += len(part)
    return out


def board(width=120, most=8):
    every = [f for f in (read(p) for p in glob.glob(ORCH + "/tasks/*.flow.json")) if isinstance(f, dict) and f.get("stage")]
    key = lambda f: int(re.sub(r"\D", "", f["id"]) or 0)
    act = sorted((f for f in every if f["stage"] not in ("done", "cancelled")), key=key)
    bad = daemon()
    if bad and not act:
        return []
    typ, usd = typical(every), costs()
    is_run = lambda f: "running" in (f.get("jobs") or {}).values() and f["stage"] in JOB
    top = col("b", time.strftime("%H:%M")) + "  load "
    load, cpus = os.getloadavg()[0], os.cpu_count() or 1
    top += col("go" if load < cpus else "bad", f"{load:.1f}/{cpus}")
    try:
        with open("/proc/pressure/io") as fh:
            top += "  io " + re.search(r"avg10=([\d.]+)", fh.read())[1] + "%"
    except (OSError, TypeError):
        pass
    out = [top + f"  tasks running {sum(map(is_run, act))}" + ("  " + col("bad", f"belt {bad}") if bad else "")]
    lim = read(ORCH + "/tasks/limit.json", {}) or {}
    if lim.get("until", 0) > time.time():
        out.append(col("bad", f"USAGE LIMIT  roles wait until {time.strftime('%H:%M', time.localtime(lim['until']))}"))
    for name, stages, _pool in ROWS:
        t = [f for f in act if f["stage"] in stages]
        for n, f in enumerate(t[:most]):
            out.append(col("run", f"{name if n == 0 else '':9} ") + running(f, typ, usd))
        if len(t) > most:
            out.append(f"{'':10} and {len(t) - most} more")
        if not t:
            out.append(col("run", f"{name:9} ") + col("dim", "-"))
    you = []
    for f in act:
        if f["stage"] in ("escalated", "hold"):
            try:
                with open(f"{ORCH}/tasks/{f['id']}.escalate.txt") as fh:
                    why = "".join(c if c.isprintable() else " " for c in fh.read(160)).strip()
            except OSError:
                why = f["stage"]
            you.append(f"{tag(f['id'])} {why}")
        elif f["stage"] == "ready":
            you.append(tag(f["id"]) + " ready: land")
    if you:
        out.append(col("you", "WAITING FOR YOU ") + " | ".join(you))
    q = [f"-> {tag(f['id'])}" + (" (waits for " + ", ".join(str(w.get("dep")) for w in f.get("waits") or [] if isinstance(w, dict)) + ")" if f.get("waits") else "")
         for f in act if f["stage"] == "wait"]
    known = {f["id"] for f in every}
    files = sorted(m[1] for m in (re.fullmatch(r"([A-Z]+-\d+)\.md", os.path.basename(p)) for p in glob.glob(ORCH + "/tasks/*.md")) if m)
    q += [f"{i} (not on the belt)" for i in files if i not in known]
    out.append(col("dim", f"{'QUEUE':9} ") + (" | ".join(q[:most]) + (f" | and {len(q) - most} more" if len(q) > most else "") if q else col("dim", "-")))
    pools = (read(ORCH + "/tasks/pools.json", {}) or {}).get("pools") or {}
    if pools:
        busy = lambda st: sum(1 for f in act if f["stage"] in st and is_run(f))
        out.append(col("dim", f"{'POOLS':9} ") + " | ".join(f"{p} {busy(st)}/{(pools.get(p) or {}).get('size', '?')}" for _n, st, p in ROWS))
    m = models()
    if m:
        out.append(col("dim", f"{'MODELS':9} ") + m)
    return [fit(l, width) for l in out]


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
    prev, mine = read(PREV), head(data) if setting("STATUS_HEAD") == "own" else ""
    if mine:
        print(mine)
    elif prev and prev.get("command"):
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
