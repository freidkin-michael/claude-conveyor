#!/usr/bin/env python3
"""The conveyor: a task moves through stage workers, each stage hands it to the next.

  wait -> design -> design_review -> exec -> check (tester) -> final (the one review) -> ready -> ff.sh (the owner)
            ^________ red tests / blocking findings go back, no human needed ________|

usage: conveyor.py run              daemon (scripts/daemon.sh start); one process for ALL tasks
       conveyor.py add <ID> [--adopt] [--no-design] [--allow-history]   put tasks/<ID>.md on the belt
       conveyor.py lint <ID>   the checks of add alone
       conveyor.py status
       conveyor.py cost [<ID>]      dollars per task, or per role of one task
       conveyor.py landable <ID>    may ff.sh land it? prints the approved full sha, or says why not (exit 1)
       conveyor.py resume <ID>      after a decision: go on from the clone's HEAD (new commits are tested and reviewed)
       conveyor.py refix <ID> [--note "..."]   back to the executor
       conveyor.py retry <ID>       a paused role job runs at the next cycle
       conveyor.py reparse <ID>     take a rejected review reply that holds a valid verdict
       conveyor.py cancel <ID>      stop its processes and take it off the belt for good
       conveyor.py pools show | set <node> <n> | set <node> max <n> | set auto 0|1
       conveyor.py quarantine list | add <case> <owner task> <reason...> | rm <case>
Task fields: `- Depends: A, B@commit, C@ready` (default mode merged), `- Source: A`, `- Design: skip`.
The executor proves its commit with scripts/self_gate.sh (preflight + fast tests); the full suite runs once, in the
tester. A red test that is red on the base commit too, or is quarantined, does not send the task back.
Humans are called only through tasks/<ID>.escalate.txt and tasks/<ID>.ready (also in tasks/conveyor.events).
Never merges, never touches the live repo."""
import contextlib, fcntl, glob, hashlib, json, os, re, shutil, signal, subprocess, sys, threading, time

# the orchestration dir is the parent of scripts/; CONVEYOR_ORCH overrides it (dry runs on fake data)
ORCH = os.environ.get("CONVEYOR_ORCH") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_cfg():
    """KEY=value lines of config.env; quotes stripped, $ORCH_DIR / ${ORCH_DIR} expanded to ORCH"""
    out = {}
    for l in open(ORCH + "/config.env"):
        l = l.strip()
        if re.match(r"^[A-Z_]+=", l):
            k, v = l.split("=", 1)
            v = v.strip()
            if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            out[k] = v.replace("${ORCH_DIR}", ORCH).replace("$ORCH_DIR", ORCH)
    return out


cfg = read_cfg()
WT = cfg.get("WT_DIR") or ORCH + "/wt"
ID_RE = r"^[A-Za-z0-9_-]+$"   # a task id


def repo_of(i):
    """(name, mirror path, main branch) from the task's repo profile (profiles/<name>.sh via repo_env.sh)"""
    r = subprocess.run(["bash", "-c", f'source "{ORCH}/config.env"; source "{ORCH}/scripts/repo_env.sh"; '
                        f'load_repo "{i}" && echo "$REPO_NAME|$REPO|$MAIN_BRANCH"'], capture_output=True, text=True,
                       timeout=60)
    if r.returncode != 0 or r.stdout.count("|") != 2:
        raise KeyError(r.stderr.strip() or "no repo profile")
    return tuple(r.stdout.strip().split("|"))


EV = ORCH + "/tasks/conveyor.events"
# default pool sizes: the first tasks/pools.json is written from them; after that the file rules
REVIEW_POOL = 1
TEST_POOL = int(cfg.get("TEST_SLOTS", "1"))   # tester slots (test.lock.<n>, also used by run_tests.sh)
DESIGN_POOL = 1       # designers + design reviewers: headless, read-only, light on this host
EXEC_POOL = 1         # executors (each start also needs host headroom, guard())
DESIGN_ROUNDS = 3     # design review rounds (and executor design objections) before a human is called;
                      # a repeat at the same place (decide_design) calls the human sooner
TIMEOUT_RETRIES = int(cfg.get("ROLE_TIMEOUT_RETRIES", "2"))
DOCS_CHECK = cfg.get("DOCS_CHECK", "0") == "1"
AUTO_RECOVER = int(cfg.get("AUTO_RECOVER", "2"))   # stops the belt works out by itself, per task, before the human is called
POLISH_PASS = cfg.get("POLISH_PASS", "0") == "1"   # 0: nits are fixed together with blocking findings, else listed at READY
DESIGN_FOR = cfg.get("DESIGN_FOR", "med high").split()                 # risks that get a design stage ("Design: yes|skip" wins)
DESIGN_REVIEW_FOR = cfg.get("DESIGN_REVIEW_FOR", "med high").split()   # risks whose design is reviewed
TASK_BUDGET = float(cfg.get("TASK_BUDGET_USD") or 0)   # 0 = none
TEST_SLOW_MIN = int(cfg.get("TEST_SLOW_MIN", "10"))    # a test stage longer than this is named in the journal and the ready file
STUCK_MIN = int(cfg.get("STUCK_MIN", "60"))            # nothing runs for a task for so long: the human hears of it
NOTIFY_REPEAT_H = float(cfg.get("NOTIFY_REPEAT_H", "6"))
TERMINAL = ("ready", "escalated", "hold", "done", "cancelled")   # stages the loop does not step
FEATURES = ("dep-modes", "pools", "timeout-retry", "usage-limit")   # tasks/conveyor.features: what the running daemon knows
lock = threading.Lock()
results = {}          # (id, job) -> result of a finished thread
running = {}          # (id, job) -> thread
reload_pending = False   # conveyor.py changed: start() starts nothing until the running jobs end, then re-exec


def now():
    return time.strftime("%Y-%m-%d %H:%M")


def tpath(i):
    return f"{ORCH}/tasks/{i}.md"


def fpath(i):
    return f"{ORCH}/tasks/{i}.flow.json"


def journal(i, what, why=""):
    with open(ORCH + "/journal.md", "a") as f:
        f.write(f"{now()} | {i} | {what} | {why}\n")


def event(i, text):
    with open(EV, "a") as f:
        f.write(f"{now()} {i} {text}\n")


def field(i, key):
    try:
        for l in open(tpath(i)):
            if l.lower().startswith(f"- {key.lower()}:"):
                return l.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


def risk(i):
    """the task's risk level, read like scripts/pick_model.sh does: `High`, `high (why)` -> high"""
    m = re.match(r"[a-z]+", field(i, "Risk").lower())
    return m.group(0) if m else ""


def write_atomic(p, text):
    """a reader never sees a half-written file (temp file in the same dir, then rename)"""
    tmp = f"{p}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, p)


def setfield(i, key, val):
    """set `- <key>: <val>` in the task file; a missing line is added at the end of its ## Meta section
    (or of the file), so a computed Base is never lost silently"""
    s = open(tpath(i)).read()
    line = f"- {key}: {val}"
    s2, n = re.subn(rf"^- {re.escape(key)}:.*$", lambda m: line, s, flags=re.M | re.I)
    if not n:
        m = re.search(r"^## Meta[^\n]*\n(?:- [^\n]*\n)*", s, flags=re.M)
        if m:
            s2 = s[:m.end()] + line + "\n" + s[m.end():]
        else:
            s2 = s + ("" if s.endswith("\n") or not s else "\n") + line + "\n"
    write_atomic(tpath(i), s2)


def load(i):
    with open(fpath(i)) as f:
        return json.load(f)


def save(fl):
    """atomic: a reader (the daemon loop, a CLI command, the status line) never sees a half-written flow.
    Writers hold flow_lock(id) around load..save (the daemon for its whole step, CLI commands for theirs)."""
    sig = f"{fl.get('stage')} {json.dumps(fl.get('jobs', {}), sort_keys=True)}"
    if fl.get("sig") != sig:   # since when the task is where it is (the status line, watch())
        fl["sig"], fl["since"] = sig, time.time()
    write_atomic(fpath(fl["id"]), json.dumps(fl, indent=1))


@contextlib.contextmanager
def flow_lock(i, who=""):
    """the one writer of tasks/<ID>.flow.json at a time: the daemon's step of the task or one CLI command.
    A CLI command that finds the daemon inside a (possibly slow) step of this task says so and waits."""
    with open(f"{ORCH}/tasks/{i}.flow.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if who:
                print(f"{i}: waiting for the daemon to finish its step on this task ({who})", file=sys.stderr)
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def descendants(pid):
    """pid and all its descendants (collected before any kill: a killed parent loses its children to init)"""
    kids = {}
    for l in subprocess.run(["ps", "-e", "-o", "pid=,ppid="], capture_output=True, text=True).stdout.splitlines():
        try:
            a, b = map(int, l.split())
        except ValueError:
            continue
        kids.setdefault(b, []).append(a)
    tree, stack = [], [pid]
    while stack:
        p = stack.pop()
        tree.append(p)
        stack += kids.get(p, [])
    return tree


def sh(args, env=None, timeout=None):
    """run a command. With a timeout (every call from the main loop: ssh, docker, a slow mirror must never
    stop the whole belt) the command and all its descendants are killed and rc 124 is returned."""
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ORCH,
                         env=dict(os.environ, **{k: str(v) for k, v in (env or {}).items() if v is not None}))
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        for q in descendants(p.pid):
            try:
                os.kill(q, signal.SIGKILL)
            except OSError:
                pass
        try:
            out, err = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return subprocess.CompletedProcess(args, 124, out or "", (err or "") + f"\n(timeout after {timeout} s)")
    return subprocess.CompletedProcess(args, p.returncode, out, err)


def guard():
    load1 = os.getloadavg()[0]
    try:
        io = float(re.search(r"avg10=([\d.]+)", open("/proc/pressure/io").read()).group(1))
    except Exception:
        io = 0.0
    return load1 < 0.7 * (os.cpu_count() or 1) and io < 10


NOTIFY_FILE = ORCH + "/tasks/notify.json"   # {task: time of the last message about it}
TOLD_FILE = ORCH + "/tasks/notify.open.json"   # {task: [kind, time]}: a message the human may still see (NOTIFY_SETTLED=1)
_notify_lock = threading.Lock()   # one NOTIFY_CMD at a time: a "settled" never overtakes the message it takes back
_settling = {}                    # task -> when its "settled" was last tried


def told_open():
    try:
        d = json.load(open(TOLD_FILE))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def notify_cmd(i, kind, text):
    """run NOTIFY_CMD -> what went wrong, "" when nothing did"""
    try:
        r = subprocess.run(["bash", "-c", cfg.get("NOTIFY_CMD")], input=text[:1500] + "\n", text=True, capture_output=True, timeout=60,
                           cwd=ORCH, env=dict(os.environ, BELT_TASK=i, BELT_KIND=kind))
        return (r.stderr.strip()[:200] or f"exit {r.returncode}") if r.returncode else ""
    except Exception as e:
        return str(e)[:200] or type(e).__name__


def settle():
    """NOTIFY_SETTLED=1: a message that asks for nothing any more (the task landed, was cancelled, runs again) is taken back:
    NOTIFY_CMD with the kind "settled" and no text, tried again each minute until it works"""
    if cfg.get("NOTIFY_SETTLED") != "1" or not cfg.get("NOTIFY_CMD"):
        return
    for i, was in told_open().items():
        fl = producer(i)
        if fl and (fl.get("stage") in ("escalated", "hold", "ready") or fl.get("env_wait") or (was[0] == "login" and fl.get("login_note"))):
            continue
        if fl and was[0] == "stuck" and fl.get("stage") not in ("done", "cancelled") and (fl.get("since") or 0) <= was[1]:
            continue   # still where it was
        if time.time() - _settling.get(i, 0) < 60:
            continue
        _settling[i] = time.time()

        def w(i=i, was=was):
            with _notify_lock:
                if told_open().get(i) != was:
                    return   # a newer message took its place
                if not notify_cmd(i, "settled", ""):
                    d = told_open(); d.pop(i, None)
                    write_atomic(TOLD_FILE, json.dumps(d)); _settling.pop(i, None)
        threading.Thread(target=w).start()


def notify(i, kind, text):
    """tell the human through NOTIFY_CMD (config.env): the text on stdin, BELT_TASK and BELT_KIND in the environment"""
    try:
        seen = json.load(open(NOTIFY_FILE))
    except (OSError, ValueError):
        seen = {}
    seen[i] = time.time()
    write_atomic(NOTIFY_FILE, json.dumps(seen))
    if not cfg.get("NOTIFY_CMD"):
        return

    def w():
        with _notify_lock:
            if cfg.get("NOTIFY_SETTLED") == "1":
                write_atomic(TOLD_FILE, json.dumps({**told_open(), i: [kind, time.time()]}))
            err = notify_cmd(i, kind, text)
        if err:
            journal(i, f"notification failed ({kind})", err)
    t = threading.Thread(target=w)   # not a daemon thread: a CLI command waits for its message
    t.start()


def watch(fl):
    """the silent cases: a stopped task is told again every NOTIFY_REPEAT_H; a task for which nothing runs (or one job runs
    for hours) is told once per NOTIFY_REPEAT_H. It never kills: roles and tests have their own limits."""
    i, st = fl["id"], fl["stage"]
    try:
        last = json.load(open(NOTIFY_FILE)).get(i, 0)
    except (OSError, ValueError):
        last = 0
    try:   # the hours of a usage limit are nobody's silence
        over = float(json.load(open(LIMIT_FILE)).get("until") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        over = 0
    idle = (time.time() - max(fl.get("since") or time.time(), over if over <= time.time() else 0)) / 60
    if time.time() - last < NOTIFY_REPEAT_H * 3600:
        return
    if st in ("escalated", "hold"):
        try:
            why = open(f"{ORCH}/tasks/{i}.escalate.txt").read()
        except OSError:
            why = st
        return notify(i, "reminder", f"{i} still waits for you: {why}")
    if st in TERMINAL or limit_until():
        return
    busy_ = "running" in fl.get("jobs", {}).values()
    if idle > (180 if busy_ else 720 if st == "wait" else STUCK_MIN):
        why = "one job runs very long" if busy_ else fl.get("wait_said") or "nothing runs for it (queue, load of the host, environment)"
        journal(i, "no progress", f"{st} for {int(idle)} min")
        event(i, f"HOLD no progress: {st} for {int(idle)} min")   # wakes `belt wait`
        notify(i, "stuck", f"{i}: {st} for {int(idle)} min, {why}")


def task_cost(i=None):
    """dollars of the role calls of a task (tasks/costs.jsonl, written by run_role.py)"""
    n = 0.0
    try:
        for l in open(ORCH + "/tasks/costs.jsonl"):
            try:
                d = json.loads(l)
            except ValueError:
                continue
            if i in (None, d.get("id")):
                n += d.get("usd") or 0
    except OSError:
        pass
    return n


def over_budget(fl):
    if not TASK_BUDGET or fl["stage"] == "check" or fl.get("jobs", {}).get(fl["stage"]) != "pending":
        return False
    n = task_cost(fl["id"]) - fl.get("budget_from", 0)
    if n < TASK_BUDGET:
        return False
    escalate(fl, f"the task has cost ${n:.2f}, the limit is ${TASK_BUDGET:.2f} (TASK_BUDGET_USD). Split it, or give it the same "
                 f"again: conveyor.py resume {fl['id']}")
    return True


STAGE_JOB = {"design": "design", "design_review": "design_review", "exec": "exec", "docrev": "docrev", "check": "test", "final": "final"}


def recover(fl, reason, fix):
    """a stop the belt can work out alone, at most AUTO_RECOVER times per task:
    retry = the same job again in 5 min; exec = a fresh executor session on the strong model with the reason;
    go = on to the code with the open design findings (never at high risk)"""
    i, st = fl["id"], fl.get("stage")
    if not fix or st not in STAGE_JOB or fl.get("auto", 0) >= AUTO_RECOVER or fl.get("adopt") or (fix == "go" and risk(i) == "high"):
        return False
    fl["auto"] = fl.get("auto", 0) + 1
    for k in ("timeouts", "retries", "noop_ref", "cr_noblock", "dr_noblock", "not_before", "test_loops", "flaky_retests", "infra_retest"):
        fl.pop(k, None)
    if st == "exec" or fix != "retry":
        fl["strong"] = True
        if fl.get("exec_session"):
            fl["exec_session"]["calls"] = EXEC_SESSION_CALLS   # a fresh session, with the summary
    if fix == "retry":
        fl["jobs"][STAGE_JOB[st]] = "pending"
        fl["not_before"] = time.time() + int(cfg.get("AUTO_RECOVER_WAIT", "300"))
        if st == "exec":
            setfield(i, "Round", str(max(0, int(field(i, "Round") or 1) - 1)))
        if st == "check":
            fl["test"] = None; fl["need_full"] = True; fl["no_memo"] = True
        save(fl)
    elif fix == "go":
        with open(f"{ORCH}/tasks/{i}.design.md", "a") as f:
            f.write("\n\n## Findings of the design review still open (settle each one in the code)\n" + reason + "\n")
        fl.pop("open_design_blocking", None)
        fl.update(stage="exec", jobs={"exec": "pending"}, adopt=False); save(fl)
    else:
        fl["selfgate_loops"] = fl["preflight_loops"] = 1; fl["repeat_blocking"] = 1
        fl["review_fail"] = min(fl.get("review_fail", 0), MAX_BLOCKING_ROUNDS - 1)
        back_to_exec(fl, "The earlier attempts did not settle this, so do not repeat them: find the root cause first, then fix the whole "
                         "class. A finding you can prove wrong: say so with the proof in deviations and make the code or its comment "
                         "show it. What is open: " + reason[:3000], True, "review")
    journal(i, f"the belt goes on by itself ({fix}, {fl['auto']}/{AUTO_RECOVER})", reason[:300])
    event(i, f"RECOVER {fix}: {reason[:120]}")
    return True


def escalate(fl, reason, code="escalated", fix=""):
    """fix: how the belt may go on without the human (recover); empty = only the human can decide"""
    if recover(fl, reason, fix):
        return
    fl["escalated_from"] = fl.get("stage")   # `resume` of a task stopped while waiting goes back to waiting
    fl["stage"] = code
    save(fl)
    open(f"{ORCH}/tasks/{fl['id']}.escalate.txt", "w").write(reason + "\n")
    journal(fl["id"], "CONVEYOR STOP, human needed", reason[:300])
    event(fl["id"], "ESCALATE " + reason[:200])
    notify(fl["id"], "escalate", f"{fl['id']} needs you: {reason}")


LIMIT_FILE = ORCH + "/tasks/limit.json"   # {"until": ts, "by": "<ID> <job>", "announced": ts}: the usage limit of all roles
LIMIT_GRACE, LIMIT_DEFAULT = 120, 1800   # retry 2 min after the reset; no readable reset time = 30 min
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def parse_reset(txt, ref):
    """epoch of "resets 12:30pm (Europe/London)" / "resets 4pm" / "resets Dec 1, 4pm": the first such time at or
    after ref (the reply's mtime), in the named zone (else local); None if the text names no time"""
    m = re.search(r"resets\s+(?:([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(?:at\s+)?)?(\d{1,2})(?::(\d\d))?\s*([ap]m)?"
                  r"(?:\s*\(([A-Za-z_]+(?:/[A-Za-z_+-]+)*)\))?", txt, re.I)
    if not m or not (m.group(4) or m.group(5)):
        return None
    import datetime, zoneinfo
    try:
        tz = zoneinfo.ZoneInfo(m.group(6)) if m.group(6) else None
    except Exception:
        tz = None
    h = int(m.group(3))
    if m.group(5):
        h = h % 12 + (12 if m.group(5).lower() == "pm" else 0)
    base = datetime.datetime.fromtimestamp(ref, tz) if tz else datetime.datetime.fromtimestamp(ref)
    try:
        d = base.replace(hour=h, minute=int(m.group(4) or 0), second=0, microsecond=0)
        if m.group(1) and m.group(1).lower()[:3] in MONTHS:
            d = d.replace(month=MONTHS.index(m.group(1).lower()[:3]) + 1, day=int(m.group(2)))
    except ValueError:
        return None
    ts = d.timestamp()
    while ts < ref - 60:   # a time of day already past is tomorrow's (a dated one next year's)
        ts += 86400 if not m.group(1) else 365 * 86400
    return ts


def limit_of_raw(path):
    """the reset epoch (unparseable: mtime + 30 min) if this role reply was refused by the usage limit, else None"""
    try:
        d = json.load(open(path))
        ref = os.path.getmtime(path)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    txt = str(d.get("result", ""))
    if not (d.get("api_error_status") == 429 or d.get("api_error") == "usage_limit_reached"
            or re.search(r"hit your [\w -]{0,20}limit", txt, re.I)):
        return None
    return parse_reset(txt, ref) or ref + LIMIT_DEFAULT


def limit_reset(i, fresh=900):
    """retry time (reset + 2 min) if a role reply of the task written in the last 15 min hit the usage limit"""
    fs = sorted(glob.glob(f"{ORCH}/tasks/{i}.*.raw.json"), key=os.path.getmtime)
    for f in reversed(fs[-3:]):
        if os.path.getmtime(f) < time.time() - fresh:   # an old limit reply (an earlier round) is no news
            continue
        r = limit_of_raw(f)
        if r:
            return r + LIMIT_GRACE
    return None


def login_lost(i, fresh=900):
    """the words of the newest role reply of the task (last 15 min) when the login of Claude Code has ended, else an empty text"""
    fs = [f for f in glob.glob(f"{ORCH}/tasks/{i}.*.raw.json") if os.path.getmtime(f) > time.time() - fresh]
    try:
        d = json.load(open(max(fs, key=os.path.getmtime)))
        txt = str(d.get("result", "")) if d.get("is_error") else ""
    except (OSError, ValueError, AttributeError):
        return ""
    return txt[:200] if re.search(r"failed to authenticate|run /login|not logged in|auth login|invalid api key", txt, re.I) else ""


def limit_state():
    try:
        d = json.load(open(LIMIT_FILE))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def limit_until(t=None):
    """the retry time of the active usage limit, 0 if none: no role job (design, exec, review) starts before it"""
    u = limit_state().get("until", 0)
    return u if u > (t or time.time()) else 0


def set_limit(until, who):
    d = limit_state()
    if until > d.get("until", 0):
        d.update(until=until, by=who, at=now())
        write_atomic(LIMIT_FILE, json.dumps(d) + "\n")
        journal(who.split()[0], "usage limit: role jobs wait", f"until {time.strftime('%H:%M', time.localtime(until))}")


def announce_limit(flows):
    """ONE event line per limit: LIMIT until HH:MM: N jobs parked (pending or running role jobs of the belt)"""
    d = limit_state()
    u = limit_until()
    if not u or d.get("announced") == u:
        return
    n = sum(1 for fl in flows if fl.get("stage") not in TERMINAL
            for j, s in (fl.get("jobs") or {}).items() if s in ("pending", "running") and JOB_NODE.get(j, "test") != "test")
    d["announced"] = u
    write_atomic(LIMIT_FILE, json.dumps(d) + "\n")
    event("-", f"LIMIT until {time.strftime('%H:%M', time.localtime(u))}: {n} jobs parked")


def pause(fl, job, reason, timeout=False):
    """limit/timeout/bad reply: not a human decision; retry the same job. A role timeout (router exit 124)
    retries at once with the work kept (the executor's clone is never reset) up to TIMEOUT_RETRIES times in
    a row; an API limit waits for its reset time; anything else waits 15 min."""
    until = limit_reset(fl["id"])
    if until:
        return park_limit(fl, job, until)
    if timeout and not until:
        i = fl["id"]
        fl["timeouts"] = fl.get("timeouts", 0) + 1
        if fl["timeouts"] > TIMEOUT_RETRIES:
            return escalate(fl, f"{job} timed out {fl['timeouts']} times in a row (ROLE_TIMEOUT "
                                f"{cfg.get('ROLE_TIMEOUT', '?')} s), retried at once {TIMEOUT_RETRIES} times with "
                                f"the work kept. Split the task or raise ROLE_TIMEOUT, then: conveyor.py resume {i}", fix="retry")
        fl["jobs"][job] = "pending"
        fl.pop("not_before", None)
        if job == "exec":
            fl["adopt"] = False
            setfield(i, "Round", str(max(0, int(field(i, "Round") or 1) - 1)))   # the same round again
            fl["resume_note"] = (f"The previous run of this round timed out ({fl['timeouts']}/{TIMEOUT_RETRIES}). "
                                 "Your uncommitted work is still in the clone: continue from it, do not start over.")
        save(fl)
        journal(i, f"{job} timed out, retried at once with the work kept", f"{fl['timeouts']}/{TIMEOUT_RETRIES}")
        return event(i, f"RETRY {job}: timed out, again at once ({fl['timeouts']}/{TIMEOUT_RETRIES})")
    lost = login_lost(fl["id"])
    if lost:   # nobody's fault and no try is spent: told once, then tried every 5 min until the human has signed in
        if not fl.get("login_note"):
            notify(fl["id"], "login", f"Claude is signed out on this host, {fl['id']} waits. Sign in (claude auth login); it goes on by itself.")
            event(fl["id"], f"HOLD signed out: {lost[:120]}")
        fl["login_note"] = True
    else:
        fl.pop("login_note", None)
        fl["retries"] = fl.get("retries", 0) + 1   # a limit wait counts too: a limit that never lifts ends at a human
    if fl.get("retries", 0) > 6:
        return escalate(fl, f"{job} keeps failing ({reason}); retried 6 times")
    fl["jobs"][job] = "pending"
    fl["not_before"] = until or time.time() + (int(cfg.get("LOGIN_RETRY", "300")) if lost else {1: 60, 2: 300}.get(fl["retries"], 900))
    if job == "exec":
        fl["adopt"] = False
        setfield(fl["id"], "Round", str(max(0, int(field(fl["id"], "Round") or 1) - 1)))
    save(fl)
    journal(fl["id"], f"{job} failed, auto-retry at {time.strftime('%H:%M', time.localtime(fl['not_before']))}", reason[:160])
    event(fl["id"], f"PAUSED {job}: {reason[:120]}")


def park_limit(fl, job, until):
    """the usage limit is nobody's fault: the job waits for reset + 2 min (as `retry` at that time), every other
    role job waits too (limit_until), no PAUSED event, no retry count; 12 parks in a row go to the human"""
    i = fl["id"]
    fl["limit_parks"] = fl.get("limit_parks", 0) + 1
    if fl["limit_parks"] > 12:
        return escalate(fl, f"{job} hit the usage limit {fl['limit_parks'] - 1} times in a row; check the account")
    set_limit(until, f"{i} {job}")
    fl["jobs"][job] = "pending"
    fl["not_before"] = until
    fl["limit_note"] = f"limit until {time.strftime('%H:%M', time.localtime(until))}"
    if job == "exec":
        fl["adopt"] = False
        setfield(i, "Round", str(max(0, int(field(i, "Round") or 1) - 1)))   # the same round again
    save(fl)
    journal(i, f"{job} parked by the usage limit, auto-retry at {time.strftime('%H:%M', time.localtime(until))}", fl["limit_note"])


# belt has nothing else running right now: nothing to protect by waiting out the full 900 s


def effective_not_before(fl):
    """when the parked job may run again (pause: 1, 5, then 15 min; a usage limit: its reset)"""
    return fl.get("not_before", 0)


def blocking(v):
    return "; ".join(f"[{f.get('file')}:{f.get('line')}] {str(f.get('issue'))[:300]}"
                     for f in (v or {}).get("findings", []) if f.get("severity") == "blocking")


def findings_text(i, v):
    """every finding of a verdict (any severity) and its decisions for the human (field decisions_for_human,
    or an older decisions_for_<name>): the reason of a requirement-level escalation must not be empty when
    the reviewer marked nothing as blocking"""
    v = v or {}
    out = []
    for f in v.get("findings", []) or []:
        if isinstance(f, dict):
            hint = f" (fix: {f.get('fix_hint')})" if f.get("fix_hint") else ""
            out.append(f"- [{f.get('severity')}] [{f.get('file')}:{f.get('line')}] {f.get('issue')}{hint}")
        else:
            out.append(f"- {f}")
    for k in ("design_fixes",):
        out += [f"- [design fix] {x}" for x in v.get(k, []) or []]
    d = v.get("decisions_for_human") or next(
        (v[k] for k in sorted(v) if k.startswith("decisions_for_") and v[k]), None)
    if d:
        out.append("Decisions for the human:")
        out += [f"- {x}" for x in (d if isinstance(d, list) else [d])]
    for k in ("summary", "question", "reason"):
        if v.get(k) and isinstance(v.get(k), str):
            out.append(f"{k}: {v[k]}")
    if not out:
        out.append(f"(the verdict names no finding; read tasks/{i}.review-*.json and tasks/{i}.design-review-*.json)")
    return "\n".join(out)


def git(i, *a):
    return sh(["git", "-C", f"{WT}/exec-{i}", *a], timeout=120).stdout.strip()


def tree_of(i, sha):
    return git(i, "rev-parse", "--verify", "-q", f"{sha}^{{tree}}") if sha else ""


def msg_hash(i, sha):
    return hashlib.sha1(git(i, "log", "-1", "--format=%B", sha).encode()).hexdigest()[:12] if sha else ""


def cur_tree(fl):
    """tree of the task's current sha (cached in the flow per sha)"""
    if fl.get("tree_sha") != fl.get("sha") or not fl.get("tree"):
        fl["tree"], fl["tree_sha"] = tree_of(fl["id"], fl.get("sha")), fl.get("sha")
    return fl["tree"]


def repo_name(fl):
    if not fl.get("repo"):
        fl["repo"] = repo_of(fl["id"])[0]
    return fl["repo"]


def fresh_behind(i, sha, t):
    """(behind, conflicts) of main against the commit, right now (falls back to the test report)"""
    r = sh(["bash", ORCH + "/scripts/behind_main.sh", i, sha], timeout=180)
    if r.returncode == 0 and r.stdout.strip():
        b, _, c = r.stdout.strip("\n").partition(" ")
        if b.isdigit():
            return int(b), c.split()
    return t.get("behind_main"), t.get("rebase_conflicts")


def kill_tree(pid):
    """SIGTERM a process and all its descendants (timeout(1) children have their own process group, so a
    process-group kill misses them), SIGKILL the survivors after 10 s"""
    tree = descendants(pid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for p in tree:
            try:
                os.kill(p, sig)
            except OSError:
                pass
        time.sleep(10)


def clean_baseline():
    """a killed tester leaves its baseline checkout (tasks/baseline/src-<sha>-<pid>) and lock files behind"""
    d = ORCH + "/tasks/baseline"
    for p in glob.glob(d + "/src-*"):
        pid = p.rsplit("-", 1)[-1]
        if pid.isdigit() and not os.path.exists(f"/proc/{pid}"):
            shutil.rmtree(p, ignore_errors=True)
    for p in glob.glob(d + "/*.lock"):
        try:
            with open(p) as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)   # held = a live baseline run: keep it
                os.remove(p)
        except OSError:
            pass


def kill_tester(pid):
    kill_tree(pid)
    clean_baseline()


def tester_pids(i, sha=None):
    pat = f"^bash (\\S*/)?scripts/tester.sh {i} " + (f"{sha}$" if sha else "")
    return [int(x) for x in sh(["pgrep", "-f", pat], timeout=30).stdout.split() if x.isdigit()]


# ---- environment holds (per repo profile) ------------------------------------------------
ENV_RECHECK = 120     # seconds between environment checks while a repo is held
env_bad = {}          # repo -> time of the next check


def env_header(repo):
    return f"ENV {repo}:"


def env_files(repo):
    out = []
    for f in glob.glob(f"{ORCH}/tasks/*.escalate.txt"):
        try:
            if open(f).read().startswith(env_header(repo)):
                out.append(f)
        except OSError:
            pass
    return out


def env_hold(fl, msg):
    """the tester says the host cannot run this repo's tests: no executor round, hold the test stage of the
    repo, ONE escalation for the human, retry by itself (env_gate)"""
    i = fl["id"]
    repo = repo_name(fl)
    fl["jobs"]["test"] = "pending"; fl["test"] = None; fl["env_wait"] = repo
    env_bad[repo] = time.time() + ENV_RECHECK
    if not env_files(repo):
        open(f"{ORCH}/tasks/{i}.escalate.txt", "w").write(
            f"{env_header(repo)} the tests of {repo} cannot run on this host. This is NOT a code problem: no executor "
            f"round is spent.\n{msg}\nThe conveyor holds the test stage of every {repo} task and restarts the tester by "
            f"itself once `scripts/env_check.sh {i}` passes (checked every {ENV_RECHECK} s). Fix the host; no resume needed.\n")
        journal(i, "CONVEYOR HOLD (environment), human needed", msg[:300])
        event(i, f"ESCALATE ENV-HOLD {repo}: {msg[:160]}")
        notify(i, "escalate", f"the tests of {repo} cannot run on this host: {msg}")
    else:
        journal(i, "tester waits for the environment", f"{repo}: {msg[:160]}")
    save(fl)


def env_gate(fl):
    """may the tester of this task start now? (False while its repo's environment is held)"""
    if not fl.get("env_wait") and not env_bad:
        return True
    repo = repo_name(fl)
    if not fl.get("env_wait") and repo not in env_bad:
        return True
    if time.time() < env_bad.get(repo, 0):
        return False
    r = sh(["bash", ORCH + "/scripts/env_check.sh", fl["id"]], timeout=120)
    if r.returncode in (1, 124):   # broken, or the check itself hangs (e.g. docker): keep holding
        env_bad[repo] = time.time() + ENV_RECHECK
        return False
    env_bad.pop(repo, None)   # ok (or cannot tell: the tester checks again itself)
    for f in env_files(repo):
        try:
            os.remove(f)
        except OSError:
            pass
        event(os.path.basename(f).split(".escalate")[0], f"ENV OK {repo}: held testers restart")
    if fl.pop("env_wait", None):
        journal(fl["id"], "environment ok again, tester restarts", repo)
    return True


# ---- memo by tree ---------------------------------------------------------------------------
def memo_test(fl):
    """a test report of another commit of this task with the same tree AND the same test version
    (scripts/test_version.sh: tester code, profile, quarantine, flaky list): reuse it for the current sha
    (written as tasks/<ID>.test-<sha>.json with memo_of; behind_main recomputed). An impact (not full)
    report only while a full run is not due."""
    i, sha, tree = fl["id"], fl["sha"], cur_tree(fl)
    ver = test_version(i)
    if not tree or not ver:
        return None
    best = None
    for p in glob.glob(f"{ORCH}/tasks/{i}.test-*.json"):
        if not re.match(r"^.*\.test-[0-9a-f]{7,40}\.json$", p):
            continue
        try:
            t = json.load(open(p))
        except (OSError, ValueError):
            continue
        if t.get("tree") != tree or (t.get("commit") == sha and not fl.get("polish")) or t.get("env_error") \
                or t.get("type") != "test_report":
            continue
        if unnamed_red(t, i):
            continue   # a red run that names no case is infra: never carried over to another commit
        if not version_ok(i, t.get("test_version"), ver, clean_green(t)):
            continue   # tester code, profile, quarantine or flaky list changed since: a stale verdict
        if t.get("commit") == sha and not t.get("green"):
            continue
        if fl.get("need_full") and t.get("full") is False:
            continue
        if t.get("trailer_policy") not in (None, "allow") and msg_hash(i, t.get("commit")) != msg_hash(i, sha):
            continue   # the trailer gate reads the message: a new message needs a new run
        if best is None or os.path.getmtime(p) > best[0]:
            best = (os.path.getmtime(p), t)
    if not best:
        return None
    t = dict(best[1], commit=sha, memo_of=best[1]["commit"])
    t["behind_main"], t["rebase_conflicts"] = fresh_behind(i, sha, t)
    json.dump(t, open(f"{ORCH}/tasks/{i}.test-{sha}.json", "w"), indent=1, ensure_ascii=False)
    journal(i, "tester skipped: same tree already tested", f"{sha} = {t['memo_of']} ({'green' if t.get('green') else 'red'})")
    return t


def test_version(i):
    r = sh(["bash", ORCH + "/scripts/test_version.sh", i], timeout=120)
    return r.stdout.strip() if r.returncode == 0 else ""


def version_ok(i, rec_ver, ver, clean):
    """a test verdict of version rec_ver still stands at version ver: the same version, or (clean = green with no
    flaky-passed, quarantined or baseline-red case) the same RUN version (tasks/test_versions.map): a change of
    test_cases.py, the quarantine or the flaky list only judges red cases, so it cannot touch a clean green run"""
    if rec_ver and rec_ver == ver:
        return True
    if not clean or not rec_ver or not ver:
        return False
    m = {}
    try:
        for l in open(f"{ORCH}/tasks/test_versions.map"):
            a = l.split()
            if len(a) == 2:
                m[a[0]] = a[1]
    except OSError:
        return False
    return bool(m.get(rec_ver)) and m.get(rec_ver) == m.get(ver)


def clean_green(t):
    """a green test report that leaned on no judgement of a red case"""
    if not t.get("green"):
        return False
    parts = [t] + [t.get(k) or {} for k in ("source", "compiled")]
    return not any(x.get(k) for x in parts for k in ("flaky_passed", "flaky_passed_alone", "quarantined", "baseline_red"))


def review_key(fl):
    """memo key of an interim approve; "" (no memo) when git cannot name the tree or the message"""
    t, m = cur_tree(fl), msg_hash(fl["id"], fl.get("sha"))
    return f"{t}:{m}" if t and m else ""


def red_named(t):
    """red with failed cases named (not an environment or a trailer-only red)"""
    return bool(t) and not t.get("green") and not t.get("env_error") and any(
        (t.get(k) or {}).get("failed") or (t.get(k) or {}).get("unexplained") for k in ("source", "compiled"))


def request(i, text):
    s = open(tpath(i)).read()
    s = re.sub(r"## Round[^\n]*request[^\n]*\n.*?\n\n(?=## Meta)", "", s, flags=re.S)
    s = s.replace("## Meta", f"## Round request (conveyor)\n{text}\n\n## Meta", 1)
    write_atomic(tpath(i), s)


NO_DEPS = {"none", "no", "n/a", "-", "nothing"}


DEP_MODES = ("merged", "commit", "ready")
PAST_PREFLIGHT = ("check", "final", "hold", "ready", "done")   # stages whose flow sha passed the preflight


def id_list(i, key):
    """the entries of a `- <key>:` list field (comma/space separated; text in parentheses is a comment)"""
    v = re.sub(r"\([^)]*\)", " ", field(i, key))
    return [x for x in re.split(r"[\s,;]+", v) if x and x.lower() not in NO_DEPS]


def dep_entries(i):
    """[(id, mode)]: `- Depends:` entries `ID` or `ID@merged|commit|ready` (no mode = merged), then every
    `- Source:` id the Depends line does not name, as ID@commit (a source needs a commit to copy from)"""
    out = []
    for x in id_list(i, "Depends"):
        d, _, m = x.partition("@")
        out.append((d, m.lower() or "merged"))
    for s in id_list(i, "Source"):
        if s not in [d for d, _ in out]:
            out.append((s, "commit"))
    return out


def depends(i):
    """the task ids this task waits for (Depends and Source)"""
    return [d for d, _ in dep_entries(i)]


def producer(d):
    """the flow of task d; {} when it is not on the belt"""
    try:
        return load(d)
    except (OSError, ValueError):
        return {}


def dep_cycle(i):
    """[i, ..., i] when the Depends/Source edges of the task files lead from i back to i, else []"""
    path, seen = [], set()

    def walk(t):
        if t == i and path:
            return True
        if t in seen or not known_task(t):
            return False
        seen.add(t); path.append(t)
        for d, _ in dep_entries(t):
            if walk(d):
                return True
        path.pop()
        return False
    return path + [i] if walk(i) else []


def dep_check(d, mode):
    """("ok" | "wait" | "dead", producer state text) of one dependency entry"""
    p = producer(d)
    st = p.get("stage")
    desc = f"{st} {p.get('sha', '')}".strip() if p else "not on the belt"
    if not p and retired(d) and mode != "merged":
        return "ok", "retired (merged)"   # commit/ready: that milestone already passed before it retired
    if st == "cancelled":
        return "dead", desc
    if mode == "commit":
        return ("ok" if p.get("sha") and st in PAST_PREFLIGHT else "wait"), desc
    if mode == "ready":
        return ("ok" if st in ("ready", "done") else "wait"), desc
    s = dep_state(d)
    return ("ok" if s == "merged" else "wait"), desc + (", merged? cannot tell" if s == "unknown" else "")


def deps_gate(fl):
    """may the task start (leave wait) or start its executor? Unknown ids, bad modes, cycles and a cancelled
    producer escalate once (the flow leaves the belt: no spin); a producer that is not there yet is waited
    for, with fl["waits"] for the status line and one journal line (an event for an escalated producer or
    an unknown merge state)."""
    i = fl["id"]
    ents = dep_entries(i)
    bad = [d for d, _ in ents if not known_task(d)]
    badm = [f"{d}@{m}" for d, m in ents if m not in DEP_MODES]
    cyc = [] if bad else dep_cycle(i)
    why = ""
    if bad:
        why = f"Depends/Source of {i} names no known task: {', '.join(bad)} (no tasks/<ID>.md)"
    elif badm:
        why = f"Depends of {i} has an unknown mode: {', '.join(badm)} (modes: {', '.join(DEP_MODES)})"
    elif cyc:
        why = f"dependency cycle: {' -> '.join(cyc)}"
    waits, dead = [], []
    if not why:
        for d, m in ents:
            if m == "merged" and d in fl.get("deps_merged", []):
                continue   # merged stays merged
            s, desc = dep_check(d, m)
            if s == "dead":
                dead.append(f"{d} ({desc})")
            elif s == "wait":
                waits.append({"dep": d, "mode": m, "state": desc})
            elif m == "merged":
                fl.setdefault("deps_merged", []).append(d)
        if dead:
            why = f"producer left the belt for good: {', '.join(dead)}; {i} cannot get its input"
    if why:
        fl["dep_escalation"] = True
        escalate(fl, why + f". Fix '- Depends:'/'- Source:' in tasks/{i}.md (or the producer), then: conveyor.py resume {i}")
        return False
    if waits:
        said = set(fl.get("wait_said", []))
        for w in waits:
            k = f"{w['dep']}@{w['mode']}"
            loud = w["state"].startswith(("escalated", "not on the belt")) or "cannot tell" in w["state"]
            if (k + "!" if loud else k) not in said:
                journal(i, f"waits for {k}", w["state"])
                if loud:
                    event(i, f"WAIT {k}: producer {w['state']}; still waiting")
                said.add(k + "!" if loud else k)
        fl["wait_said"] = sorted(said)
        if fl.get("waits") != waits:
            fl["waits"] = waits
            save(fl)
        return False
    if fl.pop("waits", None) is not None:
        fl.pop("wait_said", None)
        save(fl)
    return True


# ---- inputs from other tasks (`- Source:`) ------------------------------------------------------
REVIEW_DIR = cfg.get("REVIEW_DIR") or ORCH + "/review"
INPUTS_HDR = "## Inputs from other tasks (conveyor)"


def inputs_now(i):
    """{producer: entry} for every `- Source:` producer that has a commit now"""
    out = {}
    for s in id_list(i, "Source"):
        p = producer(s)
        if re.match(ID_RE, s) and p.get("sha"):
            repo = p.get("repo") or (field(s, "Repo").split() or [""])[0]
            out[s] = {"task": s, "sha": p["sha"], "repo": repo, "branch": field(s, "Branch") or f"exec/{s}",
                      "clone": f"{WT}/exec-{s}"}
    return out


def export_input(i, e):
    """a read-only copy of the files the producer's commit changed (Base..sha), at that sha, under
    REVIEW_DIR/inputs-<consumer>/<producer>-<sha>/ (the producer's clone may already hold newer edits).
    Returns (dir, changed files, deleted files); dir "" when git cannot tell (logged)."""
    s, sha, clone = e["task"], e["sha"], e["clone"]
    d = f"{REVIEW_DIR}/inputs-{i}/{s}-{sha}"
    g = lambda *a: sh(["git", "-C", clone, *a], timeout=120)
    base = field(s, "Base")
    if not re.match(r"^[0-9a-f]{7,40}$", base):
        base = sha + "~1"
    r = g("diff", "--name-status", "--no-renames", base, sha)
    if r.returncode:
        journal(i, "input of a producer cannot be read", f"{s} {sha}: {r.stderr.strip()[:200]}")
        return "", [], []
    rows = [l.split("\t", 1) for l in r.stdout.splitlines() if "\t" in l]
    changed = [f for st, f in rows if not st.startswith("D")]
    deleted = [f for st, f in rows if st.startswith("D")]
    if not os.path.isdir(d):
        tmp = d + f".tmp-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        if changed:
            a = subprocess.Popen(["git", "-C", clone, "archive", sha, "--", *changed], stdout=subprocess.PIPE)
            t = subprocess.run(["tar", "-x", "-C", tmp], stdin=a.stdout)
            a.wait()
            if a.returncode or t.returncode:
                shutil.rmtree(tmp, ignore_errors=True)
                journal(i, "input of a producer cannot be exported", f"{s} {sha}")
                return "", changed, deleted
        os.replace(tmp, d)
        for old in glob.glob(f"{REVIEW_DIR}/inputs-{i}/{s}-*"):
            if old != d and ".tmp-" not in old:
                shutil.rmtree(old, ignore_errors=True)   # an older sha of the same producer
    return d, changed, deleted


def inputs_stale(fl):
    """producers whose sha moved since the consumer got its inputs: ["P old->new", ...]"""
    have, now_ = fl.get("inputs") or {}, inputs_now(fl["id"])
    return [f"{s} {e['sha']}->{now_[s]['sha']}" for s, e in have.items() if s in now_ and now_[s]["sha"] != e["sha"]]


def take_inputs(fl):
    """record the producers' current shas, export their files and (re)write the generated section of the
    task file; returns the extra environment of the role (assign message fields, readable dirs)"""
    i = fl["id"]
    ins = inputs_now(i)
    for s, e in ins.items():
        e["files"], e["changed"], e["deleted"] = export_input(i, e)
    if ins or fl.get("inputs"):
        if fl.get("inputs") != ins:
            journal(i, "inputs from other tasks taken", ", ".join(f"{s}@{e['sha']}" for s, e in ins.items()) or "none")
        fl["inputs"] = ins
        lines = [INPUTS_HDR,
                 "Generated by the conveyor at each start of the designer/executor; read-only copies of the files the",
                 "producer's commit changed are under `files` (the producer's clone may already hold newer edits)."]
        for s, e in ins.items():
            lines.append(f"- {s}: sha {e['sha']}, repo {e['repo']}, branch {e['branch']}, clone {e['clone']}, "
                         f"files {e['files'] or '(export failed)'}; changed: {' '.join(e['changed']) or '-'}"
                         + (f"; deleted: {' '.join(e['deleted'])}" if e["deleted"] else ""))
        sec = "\n".join(lines) + "\n\n"
        t = open(tpath(i)).read()
        t = re.sub(r"^" + re.escape(INPUTS_HDR) + r"\n.*?\n\n(?=## )", "", t, flags=re.S | re.M)
        m = re.search(r"^## Round[^\n]*request", t, flags=re.M) or re.search(r"^## Meta", t, flags=re.M)
        t = t[:m.start()] + sec + t[m.start():] if m else t.rstrip("\n") + "\n\n" + sec
        write_atomic(tpath(i), t)
    env = {}
    if ins:
        env["ROUTER_EXTRA_JSON"] = json.dumps({"inputs": list(ins.values())})
        env["ROLE_ADD_DIRS"] = ":".join(e["files"] for e in ins.values() if e["files"])
    return env




def retired(d):
    """a task purged by scripts/janitor.py after its merge: only its journal lines and one retired.list row remain"""
    try:
        return any(l.split(" ", 1)[0] == d for l in open(ORCH + "/tasks/retired.list"))
    except OSError:
        return False


def known_task(d):
    return bool(re.match(ID_RE, d)) and (os.path.exists(tpath(d)) or os.path.exists(fpath(d)) or retired(d))


def dep_state(d):
    """is the change of dependency d in main? "merged", "open" or "unknown" (cannot tell now = not merged).
    A task that left the belt through `conveyor.py merged` (stage done) is merged; one still on the belt
    before ready is open; otherwise the repo profile decides (scripts/merged.sh, hook profile_merged)."""
    if retired(d):
        return "merged"
    if os.path.exists(fpath(d)):
        st = load(d).get("stage")
        if st == "done":
            return "merged"
        if st != "ready":
            return "open"
    r = sh(["bash", ORCH + "/scripts/merged.sh", d], timeout=300)
    return {0: "merged", 1: "open"}.get(r.returncode, "unknown")


# ---- jobs (each runs in its own thread; results are read by the loop) -----------------
def timed_out(r):
    """the router says the role ran out of ROLE_TIMEOUT (exit 124): retry at once, the work is kept"""
    return r is not None and r.returncode == 124


EXEC_SESSION_CALLS = int(cfg.get("EXEC_SESSION_CALLS", "6"))          # calls of one executor session before a fresh one
EXEC_SESSION_TOKENS = int(cfg.get("EXEC_SESSION_TOKENS", "150000"))  # input tokens (usage of claude -p) before a fresh one


def exec_summary(fl):
    """tasks/<ID>.exec-summary.md: what a fresh executor session needs to continue the task (renewal, fallback,
    another model): the task file, the open blocking findings, the nits, the commits so far and the last report"""
    i = fl["id"]
    base = field(i, "Base")
    try:
        log = git(i, "log", "--format=%h %s", f"{base}..HEAD") if re.match(r"^[0-9a-f]{7,40}$", base) else ""
    except Exception:
        log = ""
    last = ""
    for k in range(int(field(i, "Round") or 0), 0, -1):
        try:
            last = open(f"{ORCH}/tasks/{i}.assign-{k}.json").read()[:3000]; break
        except OSError:
            continue
    txt = [f"# {i}: where the task stands (a fresh executor session continues the earlier ones)", "",
           f"- Task file: {ORCH}/tasks/{i}.md (read it whole; its Round request is the current request)",
           f"- Nits: {nits_path(i)}", "", "## Open blocking findings",
           json.dumps(fl.get("open_blocking", []), indent=1, ensure_ascii=False)[:4000], "",
           "## Commits so far (Base..HEAD of the clone)", log or "(none)", "", "## The last report", last or "(none)", ""]
    p = f"{ORCH}/tasks/{i}.exec-summary.md"
    write_atomic(p, "\n".join(txt))
    return p


def exec_session_env(fl, env):
    """ONE executor session per task: resume it (EXEC_RESUME) while it is under the call/token limits and runs on the
    model of this call; otherwise a fresh session whose message points to the summary. EXEC_SUMMARY is always set
    (router.sh falls back to a fresh session with it when the resume fails)."""
    i = fl["id"]
    s_ = fl.get("exec_session") or {}
    env = dict(env or {})
    env["EXEC_SUMMARY"] = exec_summary(fl)
    model = sh(["bash", ORCH + "/scripts/pick_model.sh", "executor", tpath(i)], env if env.get("POLISH") or env.get("EXEC_STRONG") else None,
               timeout=60).stdout.strip()
    why = ""
    if not s_.get("id"):
        return env   # the first call of the task: a fresh session, recorded when it replies
    try:
        head = git(i, "rev-parse", "HEAD")
    except Exception:
        head = ""
    if s_.get("model") and model and s_["model"] != model:
        why = f"model {s_['model']} -> {model}"
    elif s_.get("head") and head and head != s_["head"]:
        why = "HEAD changed outside the session (rebase, a new clone)"
    elif s_.get("base") and s_["base"] != field(i, "Base"):
        why = "Base changed outside the session"
    elif s_.get("timeouts", 0) >= 2:
        why = f"{s_['timeouts']} resumed calls timed out"
    elif s_.get("calls", 0) >= EXEC_SESSION_CALLS:
        why = f"{s_['calls']} calls"
    elif s_.get("tokens", 0) >= EXEC_SESSION_TOKENS:
        why = f"{s_['tokens']} input tokens"
    if why:
        x = json.loads(env.get("ROUTER_EXTRA_JSON") or "{}")
        x["summary_file"] = env["EXEC_SUMMARY"]
        env["ROUTER_EXTRA_JSON"] = json.dumps(x)
        journal(i, "executor session renewed", f"{why}: a fresh session with tasks/{i}.exec-summary.md")
    else:
        env["EXEC_RESUME"] = s_["id"]
    return env


def exec_session_of(i, prev):
    """the session record after an executor call (session_id, usage, model of the claude -p output, HEAD and Base);
    any error keeps the previous record"""
    try:
        return _exec_session_of(i, prev)
    except Exception as e:
        journal(i, "executor session record kept (could not read the reply)", f"{type(e).__name__}: {str(e)[:120]}")
        return prev


def _exec_session_of(i, prev):
    try:
        d = json.load(open(f"{ORCH}/tasks/{i}.assign-{field(i, 'Round')}.raw.json"))
    except (OSError, ValueError):
        return prev
    sid = d.get("session_id") or ""
    if not sid:
        return prev
    u = d.get("usage") or {}
    # the context the session gained in this call (cache_read repeats the context every turn, so it is not counted)
    tok = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens"))
    model = next(iter((d.get("modelUsage") or {}).keys()), "") or (prev or {}).get("model", "")
    same = (prev or {}).get("id") == sid
    return {"id": sid, "calls": ((prev or {}).get("calls", 0) + 1) if same else 1,
            "tokens": tok + ((prev or {}).get("tokens", 0) if same else 0),
            "model": (prev or {}).get("model") if same and (prev or {}).get("model") else pick_short(model),
            "head": git(i, "rev-parse", "HEAD"), "base": field(i, "Base"), "timeouts": 0}


def pick_short(model):
    """claude's model id -> the models.conf name (opus, sonnet, haiku, fable)"""
    for n in ("fable", "opus", "sonnet", "haiku"):
        if n in (model or "").lower():
            return n
    return model or ""


def job_exec(fl, env=None):
    i, r = fl["id"], None
    if fl.get("adopt"):
        while sh(["pgrep", "-f", f"^bash (\\S*/)?scripts/router.sh assign {i}$"]).returncode == 0:
            time.sleep(15)
    else:
        r = sh([ORCH + "/scripts/router.sh", "assign", i], env)
    out = f"{ORCH}/tasks/{i}.assign-{field(i, 'Round')}.json"
    if not os.path.exists(out):
        return {"error": "no executor reply file (router failed: " + ("timeout" if timed_out(r) else "limit/bad reply") + ")",
                "retry": True, "timeout": timed_out(r)}
    m = json.load(open(out))
    if m.get("type") == "blocked":
        # the question is the executor's text: it never decides a retry (it goes to the human or the designer).
        # Also record the clone's HEAD as of this blocked attempt: a plain task never pins its Base in the
        # Meta, so resume()'s "HEAD vs Base" check would otherwise have nothing to compare against and would
        # mistake a HEAD that is really just main for "the work"
        fl["exec_entry_head"] = git(i, "rev-parse", "HEAD")
        return {"error": "executor blocked: " + str(m.get("question"))[:400], "design_issue": bool(m.get("design_issue")),
                "retry": False}
    sha = (m.get("commit") or "")[:7]
    if not re.match(r"^[0-9a-f]{7}$", sha):
        return {"error": "executor report without a commit sha"}
    return {"sha": sha, "self_review": m.get("self_review"),
            "session": None if fl.get("adopt") else exec_session_of(i, fl.get("exec_session"))}


def job_design(fl, env=None):
    i, rnd = fl["id"], fl.get("design_round", 1)
    q = f"{ORCH}/tasks/{i}.design-{rnd}.json"
    if os.path.exists(q):   # the same for a design reply of this round left by an earlier run
        os.replace(q, q + ".prev")
    r = sh([ORCH + "/scripts/router.sh", "design", i], dict(env or {}, DESIGN_ROUND=str(rnd)))
    if not os.path.exists(f"{ORCH}/tasks/{i}.design-{rnd}.json") or not os.path.exists(f"{ORCH}/tasks/{i}.design.md"):
        return {"error": "no design reply (limit, timeout or bad reply)", "retry": True, "timeout": timed_out(r)}
    return {"ok": True}


def job_design_review(fl):
    i, rnd = fl["id"], fl.get("design_round", 1)
    p = f"{ORCH}/tasks/{i}.design-review-{rnd}.json"
    if os.path.exists(p):   # a run that died on the usage limit must not be read as the old verdict of this round
        os.replace(p, p + ".prev")
    r = sh([ORCH + "/scripts/router.sh", "design_review", i], {"DESIGN_ROUND": str(rnd)})
    return json.load(open(p)) if os.path.exists(p) else {"error": "no design verdict (limit, timeout or bad reply)",
                                                         "retry": True, "timeout": timed_out(r)}


def job_test(fl, env=None):
    i, sha = fl["id"], fl["sha"]
    p = f"{ORCH}/tasks/{i}.test-{sha}.json"
    t0, why = time.time(), ""
    clone = f"{WT}/exec-{i}"
    head = sh(["git", "-C", clone, "rev-parse", "HEAD"]).stdout.strip()
    # a clone that fell BACK behind the accepted commit is moved forward to it; one with other commits is left alone
    # (they may be hand work): the tester refuses a wrong HEAD and the human decides
    if head and not head.startswith(sha) and not sh(["git", "-C", clone, "status", "--porcelain"]).stdout.strip() \
            and sh(["git", "-C", clone, "merge-base", "--is-ancestor", head, sha]).returncode == 0:
        sh(["git", "-C", clone, "reset", "--hard", sha])
        journal(i, "clone HEAD was behind the accepted sha, moved to it", f"{head[:9]} -> {sha}")
    if tester_pids(i):  # adopt after a daemon restart: it writes its report after t0
        while tester_pids(i):
            time.sleep(10)
    else:
        try:   # an old report of this sha must not pass for this run (a tester that exits 3 writes none)
            os.remove(p)
        except OSError:
            pass
        r = sh([ORCH + "/scripts/tester.sh", i, sha], env)
        why = f" (rc {r.returncode}: {((r.stdout + r.stderr).strip().splitlines() or [''])[-1][:300]})"
    if not os.path.exists(p) or os.path.getmtime(p) < t0:
        return {"error": f"tester produced no report for {sha}{why}: dirty clone, no clone, wrong HEAD, bad Base "
                         "or no tests configured"}
    t = json.load(open(p))
    return {"env_error": t["env_error"]} if t.get("env_error") else t


def autosquash(fl):
    """fold the executor's fixup!/squash! commits (it may not rewrite history) before the gates and tests,
    then run the self-gate on the new HEAD. True = the task was escalated; on success fl["sha"] is the new HEAD."""
    i, base, c = fl["id"], field(fl["id"], "Base"), f"{WT}/exec-{fl['id']}"
    g = lambda *a, env=None: sh(["git", "-C", c, *a], env, timeout=300)
    if not re.match(r"^[0-9a-f]{7,40}$", base):
        return False
    fix = lambda: [s for s in g("log", "--format=%s", f"{base}..HEAD").stdout.splitlines()
                   if s.startswith(("fixup!", "squash!", "amend!"))]
    n0 = len(fix())
    if not n0:
        return False
    if not g("rev-parse", "HEAD").stdout.startswith(fl["sha"]) or g("status", "--porcelain", "-uno").stdout.strip():
        journal(i, "autosquash skipped: clone HEAD is not the reported sha or the clone is dirty", fl["sha"])
        return False
    r = g("rebase", "-q", "-i", "--autosquash", base, env={"GIT_SEQUENCE_EDITOR": "true", "GIT_EDITOR": "true"})
    if r.returncode:
        g("rebase", "--abort")
        escalate(fl, f"autosquash of {n0} fixup!/squash! commits onto Base {base[:9]} failed (rc {r.returncode}): "
                     + " ".join(l for l in (r.stdout + r.stderr).splitlines() if not l.startswith("hint:"))[-300:]
                     + f"; fold them by hand in wt/exec-{i}, then resume")
        return True
    new = g("rev-parse", "--short=7", "HEAD").stdout.strip()
    n = n0 - len(fix())
    journal(i, f"autosquashed {n} fixups", f"{fl['sha']}->{new}")
    event(i, f"autosquashed {n} fixups ({fl['sha']}->{new})")
    # the gate of the new commit: preflight + static run again, the suites skip the tree they passed
    gr = sh(["bash", "-c", 'cd "$1" && exec bash "$2"', "_", c, ORCH + "/scripts/self_gate.sh"], timeout=300)   # the loop waits here: the squash keeps the tree, so its tests are skipped
    new = g("rev-parse", "--short=7", "HEAD").stdout.strip()
    journal(i, f"self-gate after the autosquash rc {gr.returncode}", new)
    fl["sha"] = new; save(fl)
    return False


def to_check(fl):
    """the commit passed the hand-off checks: the tests (one review follows green tests; a polish result has none)"""
    i = fl["id"]
    fl.pop("selfgate_loops", None); fl.pop("preflight_loops", None)   # this round's preflight passed
    fl["stage"] = "check"; fl["jobs"] = {"exec": "done", "test": "pending"}
    fl["test"] = None; fl.pop("interim", None)
    journal(i, "executor done, on the belt: tests" + (" (polish pass: no review)" if fl.get("polish") else ", then one review"),
            fl["sha"]); save(fl)


def docs_touched(i, sha):
    """does base..sha add or change a docs/ markdown line or a comment line (preflight.py's comment rules)?"""
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location("preflight_rules", ORCH + "/scripts/preflight.py")
        pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
    except Exception:
        return False
    base = field(i, "Base")
    if not re.match(r"^[0-9a-f]{7,40}$", base):
        return False
    path = None
    for raw in git(i, "diff", "-U0", "--no-color", "--no-ext-diff", base, sha).splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("+") and path:
            if path.startswith("docs/") and path.endswith(".md"):
                return True
            k = pf.comment_kind(path)
            if k and (pf.is_comment(k, raw[1:]) or pf.trailing_comment(k, raw[1:])):
                return True
    return False


def job_docreview(fl, env=None):
    i, sha = fl["id"], fl["sha"]
    sh([ORCH + "/scripts/router.sh", "docreview", i, sha], {"DOCREVIEW_TIMEOUT": cfg.get("DOCREVIEW_TIMEOUT", "600")})
    p = f"{ORCH}/tasks/{i}.docreview-{field(i, 'Round')}.json"
    if not os.path.exists(p):
        return {"error": "docs-vs-code check produced no verdict (limit, timeout or bad reply)"}
    v = json.load(open(p))
    os.replace(p, f"{ORCH}/tasks/{i}.docreview-{sha}.json")
    return v


def decide_docrev(fl, v):
    """false or incomplete docs/comment sentences go back to the executor like a self-gate refusal (no round burned,
    counted in selfgate_loops: the third refusal in a row escalates); an approve sends the commit to the tester"""
    i, sha = fl["id"], fl["sha"]
    allf = [f for f in v.get("findings", []) or [] if isinstance(f, dict)]
    finds = [f for f in allf if is_blocking(f)]   # false statements return; a missing severity counts as blocking
    if len(finds) < len(allf):
        record_nits(i, [f for f in allf if not is_blocking(f)], "docrev")
    if finds or v.get("verdict") == "approve":
        fl.pop("dr_noblock", None)
    if not finds and v.get("verdict") not in (None, "approve"):
        fl["dr_noblock"] = fl.get("dr_noblock", 0) + 1
        if fl["dr_noblock"] > 1:
            return escalate(fl, "the docs check says changes_requested again without a blocking finding:\n" + findings_text(i, v), fix="exec")
        finds = allf or [{"file": "?", "line": 0, "issue": "changes_requested without a finding", "severity": "blocking"}]
    if not finds:
        journal(i, "docs-vs-code check approved" + (" (nits recorded)" if allf else ""), sha)
        return to_check(fl)
    txt = "; ".join(f"[{f.get('file')}:{f.get('line')}] {str(f.get('issue'))[:300]}"
                    + (f" (true: {str(f.get('fix_hint'))[:200]})" if f.get("fix_hint") else "") for f in finds[:20]) \
        or findings_text(i, v)
    fl["selfgate_loops"] = fl.get("selfgate_loops", 0) + 1   # counted like a self-gate refusal
    if fl["selfgate_loops"] > SELFGATE_LOOPS:
        return escalate(fl, f"docs-vs-code check refused {sha} again: " + txt[:400], fix="exec")
    event(i, f"DOCS CHECK REFUSED {sha}: {len(finds)} sentence(s)")
    back_to_exec(fl, f"Hand-off refused, docs-vs-code check of {sha} (tasks/{i}.docreview-{sha}.json): false or "
                     f"incomplete sentences, fix ALL of them: " + txt, True, "selfgate")


def job_review(fl, final):
    i, sha = fl["id"], fl["sha"]
    prev = fl.get("reviewed_sha") or ""   # an old flow has none: a full review, never None
    if prev == sha:
        prev = ""
    if prev:   # round 2+: the delta of the round and the earlier blocking findings only (launch_role.sh writes the diff)
        json.dump(fl.get("open_blocking", []), open(f"{ORCH}/tasks/{i}.open-findings.json", "w"), indent=1)
    # REVIEW_STAGE: scripts/pick_model.sh takes the model of role reviewer_final / reviewer_interim from models.conf
    r = sh([ORCH + "/scripts/router.sh", "review", i, sha], {"REVIEW_STAGE": "final" if final else "interim", "REVIEW_PREV": prev})
    p = f"{ORCH}/tasks/{i}.review-{field(i, 'Round')}.json"
    if not os.path.exists(p):
        return {"error": "review produced no verdict (limit, timeout or bad reply)", "retry": True,
                "timeout": timed_out(r)}
    v = json.load(open(p))
    if not final:
        os.replace(p, p.replace(".json", ".interim.json"))
    return v


def start(fl, job, fn, *a):
    key = (fl["id"], job)
    if reload_pending:   # a new conveyor.py waits for the running jobs: no new one starts, the job stays pending
        return

    def w():
        try:
            results[key] = fn(fl, *a)
        except Exception as e:
            results[key] = {"error": f"{job} crashed: {e}", "retry": False}
    t = threading.Thread(target=w, daemon=True)
    running[key] = t
    t.start()
    fl.setdefault("jobs", {})[job] = "running"
    fl.setdefault("t0", {})[job] = time.time()
    waited = int(time.time() - pend_since.pop(key, time.time()))   # time in its node's queue
    fl.setdefault("tq", {})[job] = waited
    node = JOB_NODE.get(job)
    if node:
        wait_hist[node] = (wait_hist.get(node) or [])[-19:] + [waited]


def finished(fl, job):
    key = (fl["id"], job)
    if fl.get("jobs", {}).get(job) == "running" and key in running and not running[key].is_alive():
        del running[key]
        r = results.pop(key)
        t0 = fl.get("t0", {}).pop(job, None)
        q = fl.get("tq", {}).pop(job, None)
        if t0:   # stage timers: how long each job took (and waited in its queue before), per sha
            e = {"job": job, "sha": fl.get("sha", ""), "at": now(), "secs": int(time.time() - t0)}
            if q is not None:
                e["queued_secs"] = q
            if isinstance(r, dict) and r.get("stage_seconds"):
                e["stages"] = r["stage_seconds"]
            fl["timers"] = (fl.get("timers") or [])[-60:] + [e]
        if isinstance(r, dict) and "error" not in r:
            fl.pop("timeouts", None)   # a reply came: the timeout streak ends
            fl.pop("limit_parks", None); fl.pop("login_note", None)
        return r
    return None


def busy(fl, job):
    """a thread of this job is still alive (e.g. a flushed tester being killed): do not start another"""
    k = (fl["id"], job)
    return k in running and running[k].is_alive()


# ---- pools: sizes in tasks/pools.json (re-read every cycle), live state in tasks/pools.state.json ----
POOLS_FILE = ORCH + "/tasks/pools.json"
POOLS_STATE = ORCH + "/tasks/pools.state.json"
POOL_JOBS = {"design": ("design", "design_review"), "exec": ("exec",), "review": ("interim", "final", "docrev"),
             "test": ("test",)}
JOB_NODE = {j: n for n, js in POOL_JOBS.items() for j in js}
STAGE_JOBS = {"design": ("design",), "design_review": ("design_review",), "exec": ("exec",),
              "check": ("test",), "final": ("final",), "docrev": ("docrev",)}


def pool_defaults():
    """today's sizes; a model-backed pool (one model call per job) may grow by 1 only (cost comes right after
    quality), the test pool up to the tester slots"""
    return {"auto": 0, "shrink_after": 30, "raise_every": 6,
            "pools": {"design": {"size": DESIGN_POOL, "max": DESIGN_POOL},
                      "exec": {"size": EXEC_POOL, "max": EXEC_POOL},
                      "review": {"size": REVIEW_POOL, "max": REVIEW_POOL},
                      "test": {"size": TEST_POOL, "max": TEST_POOL}}}


pool_conf = pool_defaults()
pool_err = ""          # the last pools.json problem (journaled once)
pool_cur = {}          # node -> current size (autoscaled)
pool_seen = {}         # node -> size of the file last cycle (a changed size resets the current one)
pool_empty = {}        # node -> cycles in a row with an empty queue
pool_raised = {}       # node -> cycle of the last raise
pend_since = {}        # (id, job) -> first cycle time the job was seen pending and startable
wait_hist = {}         # node -> the last 20 queue waits (seconds)
cycle = 0


def check_pools(c):
    """a valid pools.json: {"auto":0|1, "shrink_after":N, "raise_every":N, "pools":{node:{size, max}}}"""
    for n in POOL_JOBS:
        s, m = int(c["pools"][n]["size"]), int(c["pools"][n]["max"])
        if s < 0 or m < s:
            raise ValueError(f"{n}: size {s} max {m} (need 0 <= size <= max)")
    int(c.get("shrink_after", 30)); int(c.get("raise_every", 6))
    return c


def load_pools():
    global pool_conf, pool_err
    if not os.path.exists(POOLS_FILE):
        write_atomic(POOLS_FILE, json.dumps(pool_defaults(), indent=1) + "\n")
    try:
        pool_conf = check_pools(json.load(open(POOLS_FILE)))
        pool_err = ""
    except Exception as e:
        if pool_err != str(e):
            pool_err = str(e)
            journal("-", "tasks/pools.json not valid, the last good sizes stay", pool_err[:200])


def limit(node):
    return pool_cur.get(node, int(pool_conf["pools"][node]["size"]))


def in_use(node):
    return sum(1 for k in running if k[1] in POOL_JOBS[node])


def free(node):
    """a slot of the pool is free; a model-backed pool (all but test) has none while the usage limit lasts;
    no pool has one while a land hold is active (asked before the inputs and the session of a job are prepared)"""
    return in_use(node) < limit(node) and (node == "test" or not limit_until())


def queued(fl):
    """jobs of this flow that wait for a pool slot only (not for a pause, a dependency, the environment or a land hold)"""
    if fl.get("stage") in TERMINAL or time.time() < effective_not_before(fl) or fl.get("waits"):
        return []
    js, lim = fl.get("jobs", {}), limit_until()   # a role job parked by the usage limit is not queued (no autoscale)
    return [j for j in STAGE_JOBS.get(fl.get("stage"), ()) if js.get(j) == "pending"
            and not (j == "test" and fl.get("env_wait")) and not (lim and j != "test")]


def autoscale(qnow, headroom=None):
    """one cycle: per node, a waiting queue on a full pool raises it by 1 (up to max, at most once per
    raise_every cycles, only with host headroom); an empty queue for shrink_after cycles lowers it by 1
    towards its size, never below the jobs running. Writes tasks/pools.state.json for the status line."""
    global cycle
    cycle += 1
    c, t, out = pool_conf, time.time(), {}
    for n in POOL_JOBS:
        size, mx = int(c["pools"][n]["size"]), int(c["pools"][n]["max"])
        if n == "test":
            mx = min(mx, TEST_POOL)   # never more testers than slots
        size = min(size, mx)
        use, q = in_use(n), [k for k in qnow if JOB_NODE.get(k[1]) == n]
        if pool_seen.get(n) != size:   # a new size in the file (or `pools set`): it rules from now
            pool_seen[n] = size; pool_cur[n] = size; pool_empty[n] = 0
        cur = min(max(pool_cur.get(n, size), size), max(mx, size))
        if not int(c.get("auto", 1)):
            cur = size
        elif q:
            pool_empty[n] = 0
            if use >= cur and cur < mx and cycle - pool_raised.get(n, -10 ** 9) >= int(c.get("raise_every", 6)):
                if headroom is None:
                    headroom = guard()
                if headroom:
                    cur += 1; pool_raised[n] = cycle
                    journal("-", f"pool {n} {cur - 1}->{cur}", f"queue {len(q)}, running {use}, host has headroom")
        else:
            pool_empty[n] = pool_empty.get(n, 0) + 1
            if cur > size and pool_empty[n] >= int(c.get("shrink_after", 30)):
                new = max(size, use, cur - 1)
                if new < cur:
                    journal("-", f"pool {n} {cur}->{new}", f"queue empty for {pool_empty[n]} cycles")
                    cur = new
                pool_empty[n] = 0
        pool_cur[n] = cur   # the autoscaler never goes below the running jobs; a human's lower size may
        waits = [int(t - pend_since.get(k, t)) for k in q]
        h = wait_hist.get(n) or []
        out[n] = {"size": size, "max": mx, "cur": cur, "running": use, "queue": len(q),
                  "wait_oldest": max(waits, default=0), "wait_avg": int(sum(h) / len(h)) if h else 0,
                  "empty_cycles": pool_empty.get(n, 0)}
    try:
        write_atomic(POOLS_STATE, json.dumps({"at": int(t), "auto": int(c.get("auto", 1)), "pools": out}, indent=1))
    except OSError:
        pass
    return out


def track_queue(qnow):
    """remember since when each startable job waits; forget jobs that started or left"""
    for k in qnow:
        pend_since.setdefault(k, time.time())
    for k in list(pend_since):
        if k not in qnow:
            pend_since.pop(k, None)


# ---- the belt --------------------------------------------------------------------------
def step(fl):
    i, st, jobs = fl["id"], fl["stage"], fl.setdefault("jobs", {})
    if time.time() < effective_not_before(fl):
        return
    if fl.get("limit_note") and not limit_until():   # the reset time passed: the parked job starts as after `retry`
        journal(i, "usage limit over, the parked job runs again", fl.pop("limit_note"))
        save(fl)
    if st != "wait" and producer_changed(fl):
        return
    if over_budget(fl):
        return
    if st == "wait":
        if not deps_gate(fl):
            return
        fl.pop("dep_unknown", None)
        first = "exec" if fl.get("nodesign") else "design"   # --no-design / "Design: skip" also after a wait
        fl["stage"] = first; jobs[first] = "pending"; fl["design_round"] = 1; save(fl)
    elif st == "design":
        r = finished(fl, "design")
        if r is not None:
            if "error" in r:
                if r.get("retry") is True:
                    return pause(fl, "design", r["error"], r.get("timeout"))
                return escalate(fl, r["error"], fix="" if "design_issue" in r else "retry")
            fl["retries"] = 0; jobs["design"] = "done"
            if (risk(i) or "med") not in DESIGN_REVIEW_FOR:
                fl.update(stage="exec", jobs={"exec": "pending"}, adopt=False); save(fl)
                return journal(i, "design written, no design review at this risk: executor next", risk(i))
            fl["stage"] = "design_review"; jobs["design_review"] = "pending"
            journal(i, "design written, design review queued", f"round {fl['design_round']}"); save(fl)
        elif jobs.get("design") == "pending" and free("design"):
            start(fl, "design", job_design, take_inputs(fl)); save(fl)
    elif st == "design_review":
        r = finished(fl, "design_review")
        if r is not None:
            if "error" in r:
                if r.get("retry") is True:
                    return pause(fl, "design_review", r["error"], r.get("timeout"))
                return escalate(fl, r["error"], fix="" if "design_issue" in r else "retry")
            jobs["design_review"] = "done"
            decide_design(fl, r)
        elif jobs.get("design_review") == "pending" and free("design"):
            start(fl, "design_review", job_design_review); save(fl)
    elif st == "exec":
        r = finished(fl, "exec")
        if r is not None:
            if r.get("design_issue"):
                return back_to_design(fl, r["error"])
            if "error" in r:
                if r.get("retry") is True:
                    if r.get("timeout") and (fl.get("exec_session") or {}).get("id"):   # a resumed call timed out
                        fl["exec_session"]["timeouts"] = fl["exec_session"].get("timeouts", 0) + 1
                    return pause(fl, "exec", r["error"], r.get("timeout"))
                return escalate(fl, r["error"], fix="" if "design_issue" in r else "retry")
            fl["retries"] = 0; fl.pop("resume_note", None)
            if r.get("session"):
                fl["exec_session"] = r["session"]
            req, prev = fl.get("last_request"), fl.get("sha")
            if req == "selfgate":   # a self-gate bounce asks for the gate only: judge against the request before it
                req, prev = (fl.get("noop_ref") or [None, None])
            if req == "polish":   # nothing left to polish is a valid answer
                req = None
            if prev and req:
                same = r["sha"] == prev
                if not same:
                    nt, pt = tree_of(i, r["sha"]), tree_of(i, prev)
                    same = bool(nt) and nt == pt and (req == "tests" or msg_hash(i, r["sha"]) == msg_hash(i, prev))
                if same:
                    fl["sha"] = r["sha"]; fl.pop("noop_ref", None)
                    what = "the same commit" if r["sha"] == prev else f"a commit with the same tree as {prev}"
                    return escalate(fl, f"no-op fix: after the round request ({req}) the executor returned {r['sha']}, "
                                        f"{what}. Nothing changed, so re-testing/re-reviewing gives the same result. "
                                        f"The request is in tasks/{i}.md (Round request); the executor reply is "
                                        f"tasks/{i}.assign-{field(i, 'Round')}.json. Decide: refix with guidance, quarantine, or close.", fix="exec")
            fl["noop_ref"] = [req, prev] if req else None   # kept while the self-gate bounces this reply
            adopted = bool(fl.get("adopt"))
            fl["sha"] = r["sha"]; fl["adopt"] = False; jobs["exec"] = "done"; fl["need_full"] = False; fl.pop("last_request", None)
            fl.pop("skip_final", None)   # new code: whatever a rebase proved about the old commit is void
            if not re.match(r"^[0-9a-f]{7,40}$", field(i, "Base")):
                # the branch's start, not HEAD~1: a task with several commits would get a Base inside its own series
                #; the exec branch's first reflog entry is where it began
                parent = sh(["bash", "-c", f"git -C {WT}/exec-{i} reflog show --format=%H exec/{i} | tail -1"]).stdout.strip() \
                    or sh(["git", "-C", f"{WT}/exec-{i}", "rev-parse", r["sha"] + "~1"]).stdout.strip()
                if parent:
                    setfield(i, "Base", parent)
            if autosquash(fl):
                return
            if self_gate_refused(fl, r, adopted):
                return
            fl.pop("noop_ref", None)
            if preflight_red(fl):
                return
            if DOCS_CHECK and not fl.get("polish") and docs_touched(i, fl["sha"]):   # a cheap docs-vs-code role before the tests
                fl["stage"] = "docrev"; fl["jobs"] = {"docrev": "pending"}
                journal(i, "executor done, docs-vs-code check first", fl["sha"]); save(fl)
                return
            to_check(fl)
        elif jobs.get("exec") == "pending":
            if fl.get("adopt"):
                start(fl, "exec", job_exec); save(fl)
            elif deps_gate(fl) and free("exec") and (guard() or time.time() - fl.get("since", time.time()) > 1800):
                env = take_inputs(fl)
                if fl.get("polish"):
                    env["POLISH"] = "1"   # scripts/pick_model.sh: role executor_polish (models.conf)
                elif fl.get("strong"):
                    env["EXEC_STRONG"] = "1"   # role executor_strong
                env = exec_session_env(fl, env)   # resume the task's executor session, or a fresh one with a summary
                fl.pop("inputs_refresh", None)
                if fl.get("resume_note"):
                    x = json.loads(env.get("ROUTER_EXTRA_JSON") or "{}")
                    x["note"] = fl["resume_note"]
                    env["ROUTER_EXTRA_JSON"] = json.dumps(x)
                start(fl, "exec", job_exec, env); save(fl)
    elif st == "check":
        r = finished(fl, "test")
        if r is not None:
            if "env_error" in r:
                env_hold(fl, r["env_error"])
            elif "error" in r:
                return escalate(fl, r["error"], fix="" if "design_issue" in r else "retry")
            else:
                jobs["test"] = "done"; fl["test"] = r; fl.pop("no_memo", None)
                if r.get("full", True):
                    fl["last_full"] = fl["sha"]
                save(fl)
        r = finished(fl, "interim")
        if r is not None:   # an interim review started by an older daemon: there is one review now, after the tests
            jobs.pop("interim", None); fl.pop("interim", None)
            journal(i, "interim review result dropped: one review runs after green tests", fl["sha"]); save(fl)
        if jobs.get("interim") in ("pending", "cancelled", "done"):
            jobs.pop("interim", None)
        if jobs.get("test") == "pending" and not busy(fl, "test") and env_gate(fl):
            t = None if fl.get("no_memo") else memo_test(fl)
            if t is not None:
                jobs["test"] = "done"; fl["test"] = t
                if t.get("full", True):
                    fl["last_full"] = fl["sha"]
            elif free("test"):
                env = {}
                if fl.get("need_full"):
                    env["TEST_FULL"] = "1"
                elif fl.get("last_full") and fl["last_full"] != fl["sha"]:
                    env["TEST_PREV_SHA"] = fl["last_full"]
                start(fl, "test", job_test, env)
        save(fl)
        if jobs.get("test") == "done":
            decide_check(fl)
    elif st == "docrev":
        r = finished(fl, "docrev")
        if r is not None:
            jobs["docrev"] = "done"
            if "error" in r:   # the check could not run (limit, timeout, bad reply): it never holds the belt
                u = limit_reset(i)
                if u:   # the other role jobs still wait for the reset
                    set_limit(u, f"{i} docrev")
                journal(i, "docs-vs-code check skipped, the tester goes on", r["error"][:160])
                return to_check(fl)
            decide_docrev(fl, r)
        elif jobs.get("docrev") == "pending" and free("review"):
            start(fl, "docrev", job_docreview); save(fl)
    elif st == "final":
        r = finished(fl, "final")
        if r is not None:
            if "error" in r:
                return pause(fl, "final", r["error"], r.get("timeout"))
            jobs["final"] = "done"
            decide_final(fl, r)
        elif jobs.get("final") == "pending" and free("review"):
            start(fl, "final", job_review, True); save(fl)


def producer_changed(fl):
    """a consumer with a commit whose producer's sha moved since it took its inputs: ONE escalation (the flow
    leaves the belt). Not while a job of the flow runs (checked when it is back), not after the human's
    refix (the executor takes the new inputs)."""
    if not fl.get("inputs") or not fl.get("sha") or fl.get("inputs_refresh") or \
            any(s == "running" for s in fl.get("jobs", {}).values()):
        return False
    st = inputs_stale(fl)
    if not st:
        return False
    i = fl["id"]
    try:   # it must not be landed on the old input; `resume` (keep it) puts the ready text back
        fl["ready_txt"] = open(f"{ORCH}/tasks/{i}.ready").read()
        os.remove(f"{ORCH}/tasks/{i}.ready")
    except OSError:
        pass
    fl["dep_escalation"] = True
    escalate(fl, f"producer changed: {', '.join(st)} after {i} copied from it (its commit {fl['sha']} was made "
                 f"from the old input). Rebuild on the new input: conveyor.py refix {i}; keep it as is: "
                 f"conveyor.py resume {i}")
    return True


PREFLIGHT_LOOPS = 3
SELFGATE_LOOPS = 2
SELF_REVIEW_KEYS = ("docs_vs_code", "commit_msg_vs_diff", "reviewer_checklist")


def self_gate_problems(i, sha, rev, adopted):
    """why the hand-off of <sha> is refused ([] = accepted): tasks/<ID>.selfgate-<sha>.json of scripts/self_gate.sh
    must name this exact commit and be green; a router executor also reports self_review (roles/executor.md)
    with an answer for every static checklist item. By-hand work (adopt) may skip the suites."""
    p = f"{ORCH}/tasks/{i}.selfgate-{sha}.json"
    try:
        g = json.load(open(p))
    except (OSError, ValueError):
        return [f"no self-gate for {sha} (tasks/{i}.selfgate-{sha}.json): run ORCH_DIR/scripts/self_gate.sh in the "
                "clone after the LAST amend and report only when it is green"]
    full = git(i, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    if not full or g.get("commit") != full:
        return [f"self-gate is for {str(g.get('commit'))[:12]}, the report names {sha} ({full[:12] or 'unknown'}): "
                "run scripts/self_gate.sh again on the reported commit"]
    out = []
    if g.get("preflight", {}).get("rc") != 0:
        out.append("self-gate preflight red: " + "; ".join(g.get("preflight", {}).get("findings", [])[:10]))
    t = g.get("tests", {})
    sr = rev if isinstance(rev, dict) else {}
    reason = str(sr.get("tests_red_reason") or "").strip()
    if t.get("skipped") and not adopted:
        out.append("self-gate ran without the tests (SELF_GATE_TESTS=0 is for by-hand work only)")
    elif not t.get("skipped") and t.get("rc") != 0 and not (t.get("rc") == 1 and reason):
        out.append(f"self-gate tests rc {t.get('rc')} (tasks/{i}.selfgate-{sha}.tests.log): " +
                   ("they could not run (environment): report blocked with the reason" if t.get("rc") not in (0, 1) else
                    "fix them, or say in self_review.tests_red_reason why the failure is not caused by this change"))
    if not out and t.get("rc") == 0 and g.get("accept", {}).get("rc", 1) != 0:
        out.append("the acceptance commands of the task did not pass (scripts/accept.sh)")
    if not out and not g.get("green") and not (t.get("rc") == 1 and reason):
        out.append("self-gate is not green")
    if adopted:
        return out
    miss = [k for k in SELF_REVIEW_KEYS if not sr.get(k)]
    if miss:
        out.append(f"the report has no self_review {miss} (roles/executor.md, 'Self-review')")
    return out


def self_gate_refused(fl, r, adopted):
    """the conveyor's check of the executor's self-gate: a refusal goes back to the executor (no round burned),
    the third refusal in a row (SELFGATE_LOOPS + 1) and any refusal of by-hand work go to the human"""
    i, sha = fl["id"], fl["sha"]
    probs = self_gate_problems(i, sha, r.get("self_review"), adopted)
    if not probs:
        journal(i, "self-gate accepted", f"{sha} (tasks/{i}.selfgate-{sha}.json)")
        return False
    fl["selfgate_loops"] = fl.get("selfgate_loops", 0) + 1
    if fl["selfgate_loops"] > SELFGATE_LOOPS or adopted:
        escalate(fl, f"self-gate refused the hand-off of {sha}{' (by hand)' if adopted else ''}: " + "; ".join(probs)[:400], fix="" if adopted else "exec")
        return True
    event(i, f"SELF-GATE REFUSED {sha}: {len(probs)} problem(s)")
    back_to_exec(fl, f"Hand-off refused, self-gate of {sha}: " + " | ".join(probs), True, "selfgate")
    return True


def preflight_red(fl):
    """deterministic checks of the new commit (scripts/preflight.sh, rules from the repo profile) before
    the tester: findings go back to the executor like red tests (no round burned). A broken check is
    logged and does not stop the belt."""
    i, sha = fl["id"], fl["sha"]
    try:
        r = sh(["bash", ORCH + "/scripts/preflight.sh", i, sha], timeout=60)
    except Exception as e:
        r = subprocess.CompletedProcess([], 3, "", str(e))
    try:   # style findings of the preflight (comment length, wraps) are nits, never a return
        pn = json.load(open(f"{ORCH}/tasks/{i}.preflight-{sha}.json")).get("nits") or []
        if pn:
            record_nits(i, pn, "preflight")
    except (OSError, ValueError):
        pass
    if r.returncode == 0:
        return False
    if r.returncode != 1:   # the checks are OFF for this commit: say so where the human looks
        why = (r.stderr or r.stdout).strip()[:200]
        journal(i, "preflight could not check, tester goes on", why)
        event(i, f"PREFLIGHT SKIPPED {sha} (rc {r.returncode}, checks did not run): {why[:120]}")
        return False
    try:
        findings = json.load(open(f"{ORCH}/tasks/{i}.preflight-{sha}.json")).get("findings", [])
    except (OSError, ValueError):
        findings = [r.stdout.strip()[:500]]
    fl["preflight_loops"] = fl.get("preflight_loops", 0) + 1
    if fl["preflight_loops"] > PREFLIGHT_LOOPS:
        escalate(fl, f"preflight still red after {PREFLIGHT_LOOPS} loops on {sha}: " + "; ".join(findings)[:300], fix="exec")
        return True
    event(i, f"PREFLIGHT RED {sha}: {len(findings)} finding(s)")
    back_to_exec(fl, f"Preflight failed on {sha} (tasks/{i}.preflight-{sha}.json): " + "; ".join(findings[:20]), True, "preflight")
    return True


def excused(t):
    """quarantined / base-red cases of a test report, for the ready file"""
    s = ""
    if t.get("quarantined"):
        s += f"quarantined (non-blocking, tasks/quarantine.json): {t['quarantined']}\n"
    if t.get("baseline_red"):
        s += f"red on the base {str(t.get('baseline_base'))[:12]} too (not this task): {t['baseline_red']}\n"
    slow = {k: v for k, v in (t.get("stage_seconds") or {}).items() if v > TEST_SLOW_MIN * 60}
    if slow:
        s += "slow tests: " + ", ".join(f"{'full suite' if k == 'compiled' else 'fast stage'} {v // 60} min" for k, v in slow.items()) \
             + f" (TEST_SLOW_MIN={TEST_SLOW_MIN}; the test log names the slowest)\n"
    return s


def back_to_exec(fl, text, red, kind="review"):
    """kind: what the request is about (tests / review / preflight): a same-tree reply to a "tests"
    request is a no-op fix even with a new commit message"""
    i = fl["id"]
    fl["last_request"] = kind
    fl.pop("skip_final", None)   # the executor changes the code: the final review is due again
    if kind != "polish":   # only a polish reply green on its FIRST try skips the docs check and the review
        fl.pop("polish", None)
    request(i, text + " Fix, amend into one commit (no new commit), report the new sha.")
    if red:  # a red run burns no review round
        setfield(i, "Round", str(max(0, int(field(i, "Round") or 1) - 1)))
    fl["stage"] = "exec"; fl["jobs"] = {"exec": "pending"}; fl["adopt"] = False; save(fl)
    journal(i, "back to executor by the conveyor", text[:200])


def design_findings(v):
    fx = "; ".join(str(x)[:300] for x in (v or {}).get("design_fixes", []))
    return "; ".join(x for x in (blocking(v), fx) if x)


def decide_design(fl, v):
    """design review verdict: as decide_final, a human is called only on a requirement-level issue, the
    same blocking finding coming back at the same place, or at DESIGN_ROUNDS -- not on round count alone,
    so a fresh concrete finding each round keeps refixing itself without a human."""
    i = fl["id"]
    if v.get("requirement_level_issue"):
        return escalate(fl, "design reviewer: the task requirement is unclear or wrong:\n" + findings_text(i, v))
    blocking = [f for f in v.get("findings", []) if is_blocking(f)]
    if v.get("verdict") == "approve" or not blocking:
        # only approach/behaviour blocks a design; wording and comment points reach the
        # executor as notes appended to the design, without another design round
        notes = [f"- {f.get('file', '')}:{f.get('line', '')}: {f.get('issue', '')} (fix: {f.get('fix_hint', '')})"
                 for f in v.get("findings", []) if f.get("severity") == "nit"] + [f"- {x}" for x in v.get("design_fixes", [])]
        if notes:
            with open(f"{ORCH}/tasks/{i}.design.md", "a") as f:
                f.write("\n\n## Design review notes (fix them while implementing; not a new design round)\n" + "\n".join(notes) + "\n")
        fl["stage"] = "exec"; fl["jobs"] = {"exec": "pending"}; fl["adopt"] = False
        fl.pop("open_design_blocking", None)
        save(fl)
        journal(i, "design approved, executor next", f"round {fl['design_round']}" + (f", {len(notes)} note(s) for the executor" if notes else ""))
        return event(i, "DESIGN APPROVED")
    again = [f for f in blocking if any(same_place(f, g) for g in fl.get("open_design_blocking", []))]
    if again:
        return escalate(fl, f"the same design finding came back after a fix round ({len(again)} at the same place): "
                            + design_findings(v)[:3000], fix="go")
    if fl["design_round"] >= DESIGN_ROUNDS:
        return escalate(fl, f"design review failed in round {fl['design_round']}: " + design_findings(v)[:3000], fix="go")
    fl["open_design_blocking"] = blocking[:30]
    fl["design_round"] += 1
    fl["stage"] = "design"; fl["jobs"] = {"design": "pending"}; save(fl)
    journal(i, "design changes requested, designer again", design_findings(v)[:200])


def back_to_design(fl, why):
    """the executor says the design is wrong: one more design round, or a human after DESIGN_ROUNDS"""
    i = fl["id"]
    if fl.get("design_round", 1) >= DESIGN_ROUNDS:
        return escalate(fl, "executor objects to the design again: " + why[:300], fix="go")
    fl["design_round"] = fl.get("design_round", 1) + 1
    with open(f"{ORCH}/tasks/{i}.design-review-{fl['design_round'] - 1}.json", "w") as f:
        json.dump({"type": "verdict", "verdict": "changes_requested", "design_fixes": ["executor objection: " + why[:600]]}, f)
    setfield(i, "Round", str(max(0, int(field(i, "Round") or 1) - 1)))
    fl["stage"] = "design"; fl["jobs"] = {"design": "pending"}; fl["adopt"] = False; save(fl)
    journal(i, "executor objects to the design, designer again", why[:200])


INFRA_RETESTS = 1   # per sha


NO_CASE = re.compile(r"^rc \d+(?: and the log names no failed case|, not classified)$")
# runner lines (make, docker, the shell, the compiler and linker), never test output: the host failed, whatever
# the code does. A kill (capped.sh timeout or log cap, "Killed") is NOT here: the change itself may hang or flood.
HOST_MARK = re.compile(r"^(?:docker: )?Cannot connect to the Docker daemon|^docker: Error response from daemon|"
                       r"^(?:make(?:\[\d+\])?|docker|bash|/bin/sh|sh|tar|cp|mkdir|mv|tee|cc1\w*|collect2|as|ld|"
                       r"\S*-?(?:gcc|g\+\+|ld)(?:-\d+)?|/\S*/(?:ld|as|collect2)): .*No space left on device|"
                       r"^(?:bash|/bin/sh|sh): .*fork: (?:retry: )?Resource temporarily unavailable", re.M)


def unnamed_red(t, i=None):
    """an INFRA red: no failed case named, every unexplained line is the generic 'rc N ... names no failed case'
    (a named make target or a "!" line of the profile stays the executor's), and each such stage log has a host
    failure on a runner line (HOST_MARK). Returns those lines, "" otherwise (the red then goes to the executor
    with the log tail)."""
    if not t or t.get("green") or t.get("env_error"):
        return ""
    i = i or t.get("task")
    st = {k: t.get(k) or {} for k in ("source", "compiled")}
    if any(s_.get("failed") for s_ in st.values()):
        return ""
    red = {k: s_.get("unexplained") or [] for k, s_ in st.items() if s_.get("unexplained")}
    if not red or not all(NO_CASE.match(u) for us in red.values() for u in us):
        return ""
    sha = t.get("memo_of") or t.get("commit") or ""
    for k in red:
        try:
            tail = open(f"{ORCH}/tasks/{i}.test-{sha}.{k}.log", errors="replace").read()[-20000:]
        except OSError:
            return ""
        if not HOST_MARK.search(tail):
            return ""
    return "; ".join(f"{k}: {u}" for k, us in red.items() for u in us)


def log_tail(i, sha, n=15):
    """last lines of the red stage logs of a test run, for an INFRA escalation"""
    out = []
    for k in ("source", "compiled"):
        p = f"{ORCH}/tasks/{i}.test-{sha}.{k}.log"
        try:
            lines = open(p, errors="replace").read().splitlines()[-n:]
        except OSError:
            continue
        if lines:
            out.append(f"--- {os.path.basename(p)}\n" + "\n".join(x[:200] for x in lines))
    return "\n".join(out) or "(no stage log)"


def decide_check(fl):
    """the tests of the sha are done: red -> back to the executor; green -> the one review (or READY after a polish)"""
    i, t = fl["id"], fl.get("test")
    if t and "error" in t:
        return escalate(fl, t["error"], fix="retry")
    red = bool(t) and not t.get("green")
    blk = ""
    if red and not blk and t.get("compiled", {}).get("failed") and not (t["compiled"].get("unexplained") or t["source"].get("failed") or t["source"].get("unexplained")):
        # only timing-flaky suites of the profile's list are red (after the tester's own retries): not the
        # executor's work; test again (twice), then ask a human, never burn an executor round on it
        pats = set(l.strip() for l in open(ORCH + "/tests-known-flaky.txt") if l.strip() and not l.startswith("#")) \
            if os.path.exists(ORCH + "/tests-known-flaky.txt") else set()
        if pats and all(c in pats for c in t["compiled"]["failed"]):
            fl["flaky_retests"] = fl.get("flaky_retests", 0) + 1
            if fl["flaky_retests"] > 2:
                return escalate(fl, f"flaky suite(s) {t['compiled']['failed']} red again after retests: environment, not the task", fix="retry")
            fl["test"] = None; fl["jobs"]["test"] = "pending"; save(fl)
            journal(i, "tests red only on flaky suites: tester again, executor not involved", f"{t['compiled']['failed']} #{fl['flaky_retests']}")
            return
    if red and unnamed_red(t, i):
        # infra (unnamed_red: no case named, the environment failed): nothing for the executor to fix. Test again
        # once, then the human gets the log tail; blocking review findings still go back to the executor
        if blk:
            red = False
        elif fl.get("infra_retest", {}).get(fl["sha"], 0) < INFRA_RETESTS:
            n = fl.setdefault("infra_retest", {})[fl["sha"]] = fl.get("infra_retest", {}).get(fl["sha"], 0) + 1
            fl["test"] = None; fl["jobs"]["test"] = "pending"; fl["need_full"] = True; fl["no_memo"] = True
            save(fl)
            return journal(i, "tests red, no failed case named, environment failure in the log: infra, tester again (executor not involved)",
                           f"{fl['sha']} #{n}: {unnamed_red(t, i)[:200]}")
        else:
            return escalate(fl, f"INFRA: tests red with no failed case named and an environment failure in the log on {fl['sha']}, again after "
                                f"{INFRA_RETESTS} re-run(s); not sent to the executor (nothing to fix). "
                                f"{unnamed_red(t, i)[:200]}\nLog tail:\n{log_tail(i, fl['sha'])}", fix="retry")
    if red or blk:
        parts = []
        if red:
            fl["test_loops"] = fl.get("test_loops", 0) + 1
            if fl["test_loops"] > 3:
                return escalate(fl, f"tests still red after 3 loops, see tasks/{i}.test-{fl['sha']}.json", fix="exec")
            def named(k):
                s = t.get(k) or {}
                return (s.get("failed") or []) + (s.get("unexplained") or [])
            parts.append(f"Tests failed on {fl['sha']}: see tasks/{i}.test-{fl['sha']}.json "
                         f"(source stage: {named('source')}; compiled stage: {named('compiled')}). "
                         "Run the named tests with scripts/run_tests.sh <file>, then the self-gate.")
            if not any((t.get(k) or {}).get("failed") for k in ("source", "compiled")):
                parts.append("No case is named; the end of the log:\n" + log_tail(i, fl["sha"]))
        return back_to_exec(fl, " ".join(parts), red and not blk, "tests" if red and red_named(t) else "review")
    # tests are green here (the red/blk branch above always returns): test_loops and flaky_retests counted
    # failures across the task's WHOLE life, never reset, so a long task could hit "still red after N loops"
    # on its 3rd unrelated red of three different rounds, long after each one was fixed
    fl.pop("test_loops", None); fl.pop("flaky_retests", None)
    if t is None:   # cannot happen: decide_check runs when the test job is done
        return escalate(fl, "conveyor: check stage without a test report", fix="retry")
    if t.get("full") is False:   # an impact run passed: the full run is due before the final review
        fl["need_full"] = True; fl["jobs"]["test"] = "pending"; fl["test"] = None; save(fl)
        return journal(i, "impact run green, full test run before the final review", fl["sha"])
    skip = fl.pop("skip_final", None)
    if skip and skip == fl["sha"]:   # a mechanical rebase of a FINAL-approved commit (patch-id proven): tests only
        fl["final_ok_sha"] = fl["sha"]   # the proof carries the final approve to this commit
        return ready(fl, t, f"{i} rebased onto main after its final approve (patch unchanged); tests green on {fl['sha']}",
                     "READY for ff (rebased, tests green)")
    if fl.get("polish"):   # the polish pass: gates green; no new review only if it touched what the nits name
        fl.pop("polish", None); fl["polished"] = fl["sha"]
        bad = polish_overreach(i, fl.get("reviewed_sha"), fl["sha"])
        if bad:
            journal(i, "polish changed more than comments, docs and the nit lines: the review of its delta", bad[:200])
            fl["stage"] = "final"; fl["jobs"]["final"] = "pending"; save(fl)
            return
        fl["final_ok_sha"] = fl["sha"]
        n = close_nits(i, fl["sha"])
        return ready(fl, t, f"{i} polish pass applied ({n} nit(s)) on {fl['sha']}; self-gate and preflight green, tests green, "
                            "no new review", "READY for ff (polish pass, tests green)")
    fl["stage"] = "final"; fl["jobs"]["final"] = "pending"; save(fl)
    journal(i, "tests green: the review queued", fl["sha"])


MAX_BLOCKING_ROUNDS = 3   # the human is called AT the 3rd review round with blocking findings (a repeat comes first)


def finding_sig(f):
    """a finding's place: file basename and line (repeats are matched by place, within +-10 lines, not by wording)"""
    return (os.path.basename(str(f.get("file", ""))), int(f.get("line") or 0))


STOP_WORDS = {"the", "and", "that", "this", "with", "from", "into", "when", "which", "still", "does", "only", "line",
              "file", "code", "should", "would", "must", "than", "then", "there", "their", "here", "have", "been"}


def key_words(f):
    return {w for w in re.findall(r"[a-z_][a-z0-9_]{3,}", str(f.get("issue", "")).lower()) if w not in STOP_WORDS}


def same_place(f, g, slack=10):
    """the same finding again: same file, a line within +-slack (a line 0 never matches a whole file) AND at least two
    of the same key words of the issue; a NEW defect at a fixed spot is not a repeat"""
    a_, b_ = finding_sig(f), finding_sig(g)
    if a_[0] != b_[0] or not a_[1] or not b_[1] or abs(a_[1] - b_[1]) > slack:
        return False
    return len(key_words(f) & key_words(g)) >= 2


def is_blocking(f):
    """every finding is blocking unless it says nit (a missing or unknown severity is blocking)"""
    return str(f.get("severity", "")).strip().lower() != "nit"


def delta_lines(i, prev, sha):
    """{path: set(new line numbers)} that prev..sha changed (the delta a later review round looks at), +-3 lines"""
    out, path = {}, None
    for raw in git(i, "diff", "-U0", "--no-color", "--no-ext-diff", prev, sha).splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,(\d+))?", raw)
            if m and path:
                st, cnt = int(m.group(1)), int(m.group(2) or 1)
                out.setdefault(path, set()).update(range(max(1, st - 3), st + max(cnt, 1) + 3))
    return out


def split_findings(i, fl, v):
    """(blocking, nits, out_of_scope) of a verdict. A blocking finding is never turned into a nit. From round 2 a
    blocking finding that is not on the round's delta, does not repeat an earlier one (place +-10 lines, or the
    reviewer's own "prior: ... still open"), and names no caused_by_delta is out of the round's scope: it stays
    blocking and is listed apart (the human decides when only such findings remain)."""
    finds = [f for f in v.get("findings", []) or [] if isinstance(f, dict)]
    blk = [f for f in finds if is_blocking(f)]
    nits = [f for f in finds if not is_blocking(f)]
    out = []
    prev = fl.get("reviewed_sha")
    if prev and prev != fl["sha"] and blk:
        try:
            dl = delta_lines(i, prev, fl["sha"])
        except Exception:
            dl = None
        if dl is not None:
            old = fl.get("open_blocking", [])
            scope = set((fl.get("review_scope") or {}).get("files", []))
            for f in blk:
                path = str(f.get("file", ""))
                on_delta = any((path == p or p.endswith("/" + path) or path.endswith("/" + p))
                               and (not f.get("line") or int(f.get("line") or 0) in dl[p]) for p in dl)
                if not (on_delta or any(same_place(f, g) for g in old) or str(f.get("caused_by_delta") or "").strip()):
                    f = dict(f, out_of_scope=True, in_round1_scope=any(path == x or x.endswith("/" + path) for x in scope))
                    out.append(f)
    return blk, nits, out


def prior_still_open(v):
    """the reviewer's own re-check entries: "prior: ..." with result "still open" """
    return [c for c in v.get("checks_run", []) or [] if isinstance(c, dict)
            and str(c.get("cmd", "")).lower().startswith("prior:") and "still open" in str(c.get("result", "")).lower()]


def decide_final(fl, v):
    """the one review: blocking findings go back; nits go to tasks/<ID>.nits.md; no blocking -> READY, after one polish
    pass when nits are open. The human is called when a blocking finding comes back at the same place (or the
    reviewer marks a prior one still open), when only out-of-scope blocking findings remain, or at MAX rounds."""
    i, t = fl["id"], fl["test"]
    if "error" in v:
        return escalate(fl, v["error"], fix="retry")
    if v.get("requirement_level_issue"):
        return escalate(fl, "reviewer: requirement-level issue:\n" + findings_text(i, v))
    blk, nits, out = split_findings(i, fl, v)
    if not fl.get("review_scope"):   # round 1: what the full review covered (later rounds look at the delta only)
        base = field(i, "Base")
        files = git(i, "diff", "--name-only", base, fl["sha"]).split() if re.match(r"^[0-9a-f]{7,40}$", base) else []
        fl["review_scope"] = {"sha": fl["sha"], "files": files}
    fl["reviewed_sha"] = fl["sha"]
    if nits:
        record_nits(i, nits, "review")
    if blk or v.get("verdict") == "approve":
        fl.pop("cr_noblock", None)   # the "back once" count is for consecutive changes_requested without a finding
    if not blk and v.get("verdict") not in (None, "approve"):
        # changes_requested with no blocking finding: back once with all findings, then the human
        fl["cr_noblock"] = fl.get("cr_noblock", 0) + 1
        if fl["cr_noblock"] > 1:
            return escalate(fl, "the review says changes_requested again without a blocking finding:\n" + findings_text(i, v), fix="exec")
        return back_to_exec(fl, "The review asks for changes without a finding marked blocking; all findings:\n"
                            + findings_text(i, v), False)
    if not blk:
        fl["final_ok_sha"] = fl["sha"]   # only this sha may later skip the review after a proven rebase
        fl.pop("open_blocking", None); fl.pop("repeat_blocking", None)
        if fl.pop("nits_sent", None):   # they went to the executor with the blocking findings
            close_nits(i, fl["sha"])
        if POLISH_PASS and open_nits(i) and not fl.get("polished"):
            return start_polish(fl)
        return ready(fl, t, f"{i} approved by the review on {fl['sha']}; tests green",
                     "READY for ff (review approve + tests green)")
    txt = "; ".join(f"[{f.get('file')}:{f.get('line')}] {str(f.get('issue'))[:300]}"
                    + (" (outside the round's delta)" if f.get("out_of_scope") else "")
                    + (f" (fix: {str(f.get('fix_hint'))[:200]})" if f.get("fix_hint") else "") for f in blk[:20])
    again = [f for f in blk if any(same_place(f, g) for g in fl.get("open_blocking", []))]
    still = prior_still_open(v)
    fl["review_fail"] = fl.get("review_fail", 0) + 1
    if again or still:
        # finish it alone. A finding that comes back once is a fix that missed (another place, a
        # wording left in one of several files): back to the executor with the repeat named; the human is called
        # only when it comes back a second time
        fl["repeat_blocking"] = fl.get("repeat_blocking", 0) + 1
        if fl["repeat_blocking"] >= 2:
            return escalate(fl, f"the same blocking finding came back twice after fix rounds ({len(again)} at the same place, "
                                f"{len(still)} prior marked still open): " + txt[:3000], fix="exec")
        fl["open_blocking"] = blk[:30]
        return back_to_exec(fl, "REPEAT: this blocking finding came back after your fix, so the fix missed a place. Re-read the "
                            "finding in full (tasks/" + i + ".review-*.json), grep the whole tree and the commit body for every "
                            "place that says the same thing, fix them ALL, and list them in the report with file:line. "
                            "Findings: " + txt, False)
    if out and len(out) == len(blk):
        return escalate(fl, "OPEN BLOCKING (out of round scope): the review raised only blocking findings outside "
                            "the round's delta; decide refix (conveyor.py refix) or drop: " + txt[:3000], fix="exec")
    if fl["review_fail"] >= MAX_BLOCKING_ROUNDS:
        return escalate(fl, f"{MAX_BLOCKING_ROUNDS} review rounds with blocking findings: " + txt[:3000], fix="exec")
    fl["open_blocking"] = blk[:30]
    fl["nits_sent"] = not POLISH_PASS and bool(open_nits(i))
    back_to_exec(fl, "Review findings (blocking; " + (f"the open nits of tasks/{i}.nits.md: fix them in the same amend" if not POLISH_PASS
                 else f"nits are in tasks/{i}.nits.md for the polish pass") + "): " + txt, False)


def nit_places(i):
    """(path, line) of the open nits: the polish pass may change code only on these exact lines"""
    out = []
    for l in open_nits(i):
        m = re.search(r"([\w./-]+\.\w+):(\d+)", l)
        if m:
            out.append((m.group(1).lstrip("./"), int(m.group(2))))
    return out


def polish_overreach(i, prev, sha):
    """'' when prev..sha changes only docs, comment lines (preflight rules) or the exact line of an open nit (full
    path); else the first hunk that does more (the polish result then goes to the review of its delta)"""
    if not prev or prev == sha:
        return ""
    import importlib.util
    spec = importlib.util.spec_from_file_location("preflight_rules", ORCH + "/scripts/preflight.py")
    pf = importlib.util.module_from_spec(spec); spec.loader.exec_module(pf)
    places = nit_places(i)
    path = None

    def judge(h):
        if not h["path"] or h["path"].startswith("docs/") or h["path"].endswith(".md"):
            return True
        k = pf.comment_kind(h["path"])
        if all((not t.strip()) or (k and pf.is_comment(k, t)) for t in h["lines"]):
            return True
        return any((h["path"] == pth or h["path"].endswith("/" + pth)) and h["start"] <= n <= max(h["end"], h["start"])
                   for pth, n in places)

    hunks = []
    for raw in git(i, "diff", "-U0", "--no-color", "--no-ext-diff", prev, sha).splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("--- "):
            continue
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,(\d+))?", raw)
            st = int(m.group(1)) if m else 0
            hunks.append({"path": path, "start": st, "end": st + max(int(m.group(2) or 1), 1) - 1 if m else st, "lines": [], "head": raw})
        elif raw[:1] in "+-" and hunks:
            hunks[-1]["lines"].append(raw[1:])
    for h in hunks:
        if not judge(h):
            return f"{h['path']} {h['head']}"
    return ""


def nits_path(i):
    return f"{ORCH}/tasks/{i}.nits.md"


def _nit_key(line):
    return re.sub(r"\s+", " ", re.sub(r"^- \[[ x]\] \S+ ", "", line).lower())[:120]


def record_nits(i, items, source):
    """append nits (dicts of a verdict, or preflight strings) to tasks/<ID>.nits.md, de-duplicated across rounds"""
    p = nits_path(i)
    try:
        have = open(p).read().splitlines()
    except OSError:
        have = [f"# Nits of {i} (fixed in ONE polish pass when the task is otherwise ready; no new review)", ""]
    keys = {_nit_key(l) for l in have if l.startswith("- [")}
    added = 0
    for it in items:
        if isinstance(it, dict):
            txt = f"{it.get('file')}:{it.get('line')} {str(it.get('issue'))[:300]}" + \
                (f" (fix: {str(it.get('fix_hint'))[:200]})" if it.get("fix_hint") else "")
        else:
            txt = str(it)[:400]
        line = f"- [ ] {source} {txt}"
        if _nit_key(line) not in keys:
            keys.add(_nit_key(line)); have.append(line); added += 1
    if added:
        write_atomic(p, "\n".join(have) + "\n")
        journal(i, f"{added} nit(s) recorded for the polish pass", f"{source} -> tasks/{i}.nits.md")
    return added


def open_nits(i):
    try:
        return [l for l in open(nits_path(i)).read().splitlines() if l.startswith("- [ ]")]
    except OSError:
        return []


def close_nits(i, sha):
    """after the polish pass: a preflight nit closes ([x]) only if the preflight of <sha> no longer reports it; a review
    or docs-check nit is marked [~] (fixed by the polish pass, not verified mechanically); returns the closed count"""
    try:
        s_ = open(nits_path(i)).read()
    except OSError:
        return 0
    try:
        now_ = [_nit_key("- [ ] preflight " + x) for x in json.load(open(f"{ORCH}/tasks/{i}.preflight-{sha}.json")).get("nits", [])]
    except (OSError, ValueError):
        now_ = None
    out, n = [], 0
    for l in s_.splitlines():
        if l.startswith("- [ ] preflight "):
            if now_ is not None and _nit_key(l) not in now_:
                l = "- [x]" + l[5:]; n += 1
        elif l.startswith("- [ ] "):
            l = "- [~]" + l[5:]; n += 1
        out.append(l)
    write_atomic(nits_path(i), "\n".join(out) + f"\n(polish pass on {sha})\n")
    return n


def nits_text(i):
    """the nits still open or unverified after the polish pass, for the ready file"""
    try:
        ls = [l for l in open(nits_path(i)).read().splitlines() if l.startswith(("- [ ]", "- [~]"))]
    except OSError:
        return ""
    if not ls:
        return ""
    return f"Nits still open ([ ]) or fixed but not verified ([~]) in tasks/{i}.nits.md:\n" + "\n".join(ls[:30]) + "\n"


def start_polish(fl):
    """ONE polish pass: the executor (cheap model) fixes every open nit in one amend; the gates run, no new review"""
    i = fl["id"]
    n = len(open_nits(i))
    fl["polish"] = True
    event(i, f"POLISH {fl['sha']}: {n} nit(s)")
    back_to_exec(fl, f"Polish pass (no new review): fix ALL {n} open items of tasks/{i}.nits.md in ONE amend, change "
                     "nothing else, run the self-gate and report. An item you judge wrong: leave it and say why in "
                     "deviations.", True, "polish")


def ready(fl, t, head, what):
    """the ff line for the human, with behind_main recomputed now (the test report may be stale)"""
    i = fl["id"]
    if not t:   # e.g. a final review started by `resume`: the report is on disk
        try:
            t = json.load(open(f"{ORCH}/tasks/{i}.test-{fl['sha']}.json"))
        except (OSError, ValueError):
            t = None
    if t and t.get("green") is True and t.get("full") is False and t.get("commit") in (None, fl["sha"]) \
            and fl.get("full_retry") != fl["sha"]:
        # an impact-only green report is not a defect: run the full tester once by itself instead of stopping
        fl["full_retry"] = fl["sha"]
        fl["need_full"] = True; fl["no_memo"] = True
        fl.update(stage="check", jobs={"test": "pending", "interim": "done"}, test=None)
        save(fl)
        journal(i, "full test run queued by itself", "the green report of " + fl["sha"] + " was impact-only")
        return
    if not t or t.get("green") is not True or t.get("full") is False or t.get("commit") not in (None, fl["sha"]):
        return escalate(fl, f"conveyor: no green full test report of {fl['sha']} at the ready step "
                            f"(tasks/{i}.test-{fl['sha']}.json); `conveyor.py resume {i}` re-tests")
    behind, conflicts = fresh_behind(i, fl["sha"], t)
    txt = head + f" (behind_main={behind}, conflicts={conflicts}).\n"
    if behind:
        txt += (f"MAIN MOVED: {behind} commit(s) since the test; " + (f"conflicting files: {' '.join(conflicts)}; " if conflicts else
                "no conflicts; ") + f"rebase first: {ORCH}/scripts/rebase_task.sh {i}\n")
    txt += f"ff (on the owner's word): {ORCH}/scripts/ff.sh {i}\n"
    txt += excused(t)
    if t.get("flaky_passed_alone"):
        txt += f"flaky-listed cases that failed in the run and passed alone: {t['flaky_passed_alone']}\n"
    txt += nits_text(i)
    open(f"{ORCH}/tasks/{i}.ready", "w").write(txt)
    fl["stage"] = "ready"; save(fl)
    journal(i, what, f"{fl['sha']} behind_main={behind}")
    event(i, "READY " + fl["sha"])
    notify(i, "ready", f"{i} is ready to land, ${task_cost(i):.2f}: {head}")


# git history ops the executor may not run (no remote in its clone, history is the human's job): (word, regex)
HISTORY_OPS = (("git pull", r"\bgit\s+pull\b"), ("git am", r"\bgit\s+am\b"), ("cherry-pick", r"\bcherry-?pick(s|ing)?\b"),
               ("rebase", r"\brebas(e|es|ing)\b"), ("fetch", r"\bfetch(es|ing)?\b"), ("git merge", r"\bgit\s+merge\b"),
               ("reset --hard", r"\breset\s+--hard\b"))
NOT_ASKED = r"\b(do not|don't|never|not|no|without|may not|must not|already|is done|are done|by the human)\b"


def history_lint(path):
    """'' or the refusal: the Goal/Scope of a task file tell the executor to run a git history op. A clause that
    negates it or says it is done ("do not rebase", "fetched by the human") passes; Meta and quotes
    (other sections) are not read."""
    sec, text = "", []
    for l in open(path, encoding="utf-8"):
        if l.startswith("## "):
            sec = l[3:].strip().lower()
        elif sec.startswith(("goal", "scope")) and not l.lstrip().startswith(">"):
            text.append(l)
    for clause in re.split(r"[.;:()\n]|\s-\s", "".join(text)):
        hits = sorted((m.start(), w) for w, rx in HISTORY_OPS for m in [re.search(rx, clause, re.I)] if m)
        if hits and not re.search(NOT_ASKED, clause, re.I):
            return f"task asks the executor for a git history op ({hits[0][1]}): the human does it in " \
                   "wt/exec-<ID> before add; then say in Scope that it is done"
    return ""


def task_shape(i):
    """'' or why the task file cannot run: the belt writes its requests above ## Meta and counts rounds in it, so a
    file without them loses every request silently. Missing Round/Base lines are added here."""
    s = open(tpath(i), encoding="utf-8").read()
    for h in ("Goal", "Acceptance", "Meta"):
        if not re.search(rf"^## {h}\b", s, flags=re.M):
            return f"tasks/{i}.md has no '## {h}' section (see tasks/TEMPLATE.md)"
    acc = re.search(r"^## Acceptance[^\n]*\n(.*?)(?=^## )", s, flags=re.S | re.M)
    if not acc or "`" not in acc.group(1) or "<command>" in acc.group(1):
        return "'## Acceptance' names no runnable `command`"
    if risk(i) not in ("low", "med", "high"):
        return "'- Risk:' must be low, med or high"
    if not field(i, "Round").isdigit():
        setfield(i, "Round", "0")
    if not re.search(r"^- Base:", s, flags=re.M):
        setfield(i, "Base", "")
    return ""


def add(i, adopt, nodesign=False, allow_history=False):
    if not re.match(r"^T-[0-9]+$", i):
        sys.exit(f"bad task id {i}: use T-<number>")
    if not os.path.exists(tpath(i)):
        sys.exit(f"no task file {tpath(i)} (copy tasks/TEMPLATE.md)")
    err = task_shape(i)
    if err:
        sys.exit(f"{i}: not added: {err}")
    if os.path.exists(fpath(i)):
        old_stage = json.load(open(fpath(i))).get("stage")
        if old_stage not in ("done", "cancelled"):
            return print("already on the belt")
        os.remove(fpath(i))   # a new round of an id whose last round ended (done/cancelled): start fresh
    try:
        repo_of(i)
    except KeyError as e:   # only repos that have a profile in profiles/
        sys.exit(f"task {i}: {e}; set '- Repo:' in tasks/{i}.md to a profile in profiles/")
    err = "" if allow_history else history_lint(tpath(i))
    if err:   # a false positive: conveyor.py add <ID> --allow-history
        sys.exit(f"{i}: not added: " + err.replace("<ID>", i) + " (false positive: add --allow-history)")
    if (id_list(i, "Source") or any("@" in x for x in id_list(i, "Depends"))) and not daemon_knows("dep-modes"):
        # a daemon of an older version would read `ID@mode` as an unknown task and escalate it at once
        open(f"{ORCH}/tasks/{i}.add-pending", "w").write(now() + "\n")
        journal(i, "put on the belt at the next daemon start", "the running daemon predates dependency modes")
        return print(f"{i}: the running daemon predates dependency modes; it goes on the belt when the daemon "
                     "restarts (tasks/" + i + ".add-pending)")
    # a task starts at its design (adopt: the executor already runs, no design stage)
    if not field(i, "Design").lower().startswith("yes") and (risk(i) or "med") not in DESIGN_FOR:
        nodesign = True
    stage = "wait" if (depends(i) and not adopt) else ("exec" if (adopt or nodesign) else "design")   # Depends wins over --no-design   # nodesign: a small fix, the executor starts at once
    fl = {"id": i, "stage": stage, "adopt": adopt, "nodesign": nodesign, "jobs": {}, "test_loops": 0, "review_fail": 0, "design_round": 1}
    if stage in ("exec", "design"):
        fl["jobs"][stage] = "pending"
    save(fl)
    journal(i, "put on the conveyor belt", "adopt running executor" if adopt else "stage " + fl["stage"] + (" (no design)" if nodesign else ""))


def rebase_proof(i, old, new):
    """(same, why, new base): did the rebase keep the patch? patch-id (-U0, so moved context does not count)
    of Base..old against the same number of commits below new. Anything unprovable = not the same."""
    if not old or not new:
        return False, "no old or new commit", ""
    if git(i, "rev-parse", "--verify", "-q", old + "^{commit}") == "":
        return False, f"old commit {old} is gone from the clone", ""
    ob = field(i, "Base")
    if not re.match(r"^[0-9a-f]{7,40}$", ob) or sh(["git", "-C", f"{WT}/exec-{i}", "merge-base", "--is-ancestor", ob, old]).returncode:
        return False, f"Base {ob!r} is not an ancestor of {old}", ""
    n = git(i, "rev-list", "--count", f"{ob}..{old}")
    nb = git(i, "rev-parse", "--verify", "-q", f"{new}~{n}") if n.isdigit() else ""
    if not nb:
        return False, f"cannot find the base of {new} ({n} commits)", ""

    def pid(a, b):
        d = sh(["git", "-C", f"{WT}/exec-{i}", "diff", "-U0", "--no-color", a, b]).stdout
        r = subprocess.run(["git", "patch-id", "--stable"], input=d, capture_output=True, text=True)
        return (r.stdout.split() or [""])[0]
    po, pn = pid(ob, old), pid(nb, new)
    if not po or not pn:
        return False, "empty patch on one side", nb
    if po != pn:
        return False, f"patch-id differs ({po[:12]} vs {pn[:12]}): the rebase changed the patch", nb
    return True, f"patch-id {po[:12]} kept", nb


def landable(i):
    """(full sha, "") when the task is READY and its clone HEAD is the very commit that was tested in full and
    approved; else ("", why). ff.sh lands exactly this sha."""
    try:
        fl = load(i)
    except (OSError, ValueError):
        return "", "it is not on the belt"
    sha = fl.get("sha") or ""
    if fl.get("stage") != "ready":
        return "", f"its stage is {fl.get('stage')}, not ready"
    full = git(i, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}") if sha else ""
    if not full or git(i, "rev-parse", "HEAD") != full:
        return "", f"the clone HEAD is not the approved commit {sha}"
    if git(i, "status", "--porcelain"):
        return "", "the clone is dirty"
    if fl.get("final_ok_sha") != sha:
        return "", f"{sha} has no review approve"
    try:
        t = json.load(open(f"{ORCH}/tasks/{i}.test-{sha}.json"))
    except (OSError, ValueError):
        t = {}
    if t.get("green") is not True or t.get("full") is False or t.get("tree") != tree_of(i, sha):
        return "", f"no green full test report of {sha}"
    return full, ""


def daemon_pid():
    """the pid the daemon wrote into tasks/conveyor.lock, if that process lives"""
    try:
        p = int(open(ORCH + "/tasks/conveyor.lock").read().split()[0])
        os.kill(p, 0)
        return p
    except (OSError, ValueError, IndexError):
        return None


def daemon_knows(feature):
    """does the running daemon have this feature? (no daemon: the next one is this code, so yes)"""
    p = daemon_pid()
    if p is None:
        return True
    try:
        w = open(ORCH + "/tasks/conveyor.features").read().split()
        return w[0] == str(p) and feature in w[1:]
    except (OSError, IndexError):
        return False


def reap():
    """a flow reset from outside (rebased, restored) leaves a finished thread in `running`: it would hold a pool slot forever"""
    for key in list(running):
        if not running[key].is_alive():
            try:
                f = load(key[0])
                state = f.get("jobs", {}).get(key[1])
                if f.get("stage") in TERMINAL:
                    state = None   # left the belt with a job still marked running: its slot must free up
            except Exception:
                state = None
            if state != "running":
                del running[key]
                results.pop(key, None)


last_err = {}   # flow file -> last error text (the journal gets each error once, not every 10 s)


CRASH_LIMIT = 6   # identical crashes of one flow (one per loop, 10 s) before the human hears of it
crash_n = {}


def crashed(f, fl, e):
    """an exception in the loop (a transient error, an unreadable flow): logged once, tried again next loop.
    One that ate a finished job's result is caught by lost_jobs() on the next loop."""
    i = fl["id"] if isinstance(fl, dict) and fl.get("id") else f.split(".flow")[0]
    msg = f"{type(e).__name__}: {e}"
    if last_err.get(f) != msg:
        last_err[f] = msg; crash_n[f] = 1
        journal(i, "conveyor error", msg[:200])
        return
    crash_n[f] = crash_n.get(f, 1) + 1
    if crash_n[f] == CRASH_LIMIT and isinstance(fl, dict) and fl.get("id"):   # a step that raises every loop
        try:   # never the half-changed flow of the crashed step: load it fresh under the lock
            with flow_lock(i):
                escalate(load(i), f"conveyor: the step of {i} raised the same error {CRASH_LIMIT} loops in a row: {msg[:300]}", fix="retry")
        except Exception as e2:
            journal(i, "conveyor error", f"could not escalate after {CRASH_LIMIT} crashes: {e2}"[:200])


def lost_jobs(fl, f):
    """jobs the flow on disk marks running with no thread behind them (run() resets them at start, so this
    only happens when an exception right after finished() lost the job's result): the task would hang
    silently, so it goes to the human."""
    lost = [j for j, s in fl.get("jobs", {}).items() if s == "running" and (fl["id"], j) not in running]
    if lost:
        escalate(fl, f"conveyor: the result of job {'/'.join(lost)} on {fl.get('sha', '')} is lost "
                     f"(error: {last_err.get(f, 'unknown')[:300]}). Fix the cause, then: conveyor.py resume {fl['id']}", fix="retry")
    return bool(lost)


def janitor():
    """scripts/janitor.py: clones, review dirs and bulky logs of tasks that left the belt (disk use at the minimum)"""
    try:
        r = subprocess.run(["python3", "-I", ORCH + "/scripts/janitor.py", "--quiet"], capture_output=True, text=True, timeout=300)
        if r.stdout.strip():
            journal("-", "janitor", r.stdout.strip().splitlines()[-1][:200])
    except Exception as e:
        journal("-", "janitor failed", str(e)[:200])


_CODE_MTIME = os.path.getmtime(os.path.abspath(__file__))
if len(sys.argv) > 1 and sys.argv[1] == "run":   # the status line warns while the daemon runs older code than the file
    try:
        open(os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + "/tasks/conveyor.code", "w").write(str(_CODE_MTIME))
    except OSError:
        pass


def reload_if_changed():
    """a new conveyor.py takes over at the end of a loop: jobs are threads of this daemon, so it first stops
    starting jobs (reload_pending) and re-execs once every job's result was taken by step(); the wait is one
    job, not a belt that is always busy. A file that does not compile is ignored."""
    global reload_pending
    me = os.path.abspath(__file__)
    try:
        if os.path.getmtime(me) == _CODE_MTIME:
            reload_pending = False
            return
        compile(open(me).read(), me, "exec")
    except (OSError, SyntaxError):
        reload_pending = False   # half-written or broken: the jobs start again
        return
    if running:   # an entry leaves only when step() took the job's result (finished) or reap() dropped it
        if not reload_pending:
            journal("-", "conveyor daemon reload pending", f"conveyor.py changed, no new job starts until "
                    f"{len(running)} running job(s) end: {' '.join('/'.join(k) for k in running)}"[:300])
        reload_pending = True
        return
    journal("-", "conveyor daemon reloads its code", "conveyor.py changed, no job running")
    os.execv(sys.executable, [sys.executable, me, "run"])


def beat(state=""):
    """tasks/conveyor.alive for the status line; the systemd watchdog restarts a loop that hangs"""
    write_atomic(ORCH + "/tasks/conveyor.alive", str(int(time.time())))
    a = os.environ.get("NOTIFY_SOCKET")
    if a:
        import socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as k:
            try:
                k.sendto((state + "WATCHDOG=1").encode(), "\0" + a[1:] if a[0] == "@" else a)
            except OSError:
                pass


def run():
    beat("READY=1\n")
    load_pools()
    ps = ", ".join(f"{n} x{limit(n)} (max {pool_conf['pools'][n]['max']})" for n in POOL_JOBS)
    journal("-", "conveyor daemon started", f"pools (tasks/pools.json, auto {pool_conf.get('auto', 1)}): {ps}")
    write_atomic(ORCH + "/tasks/conveyor.features", f"{os.getpid()} {' '.join(FEATURES)}\n")
    for p in sorted(glob.glob(ORCH + "/tasks/*.add-pending")):   # adds that waited for this daemon version
        i = os.path.basename(p)[:-len(".add-pending")]
        os.remove(p)
        try:
            with flow_lock(i):
                add(i, False, allow_history=True)   # linted when the human added it
        except SystemExit as e:
            journal(i, "conveyor error: pending add failed", str(e)[:200])
    # a restart loses threads: reset running jobs to pending (the executor is adopted if its router still runs)
    for f in os.listdir(ORCH + "/tasks"):
        if f.endswith(".flow.json"):
            with flow_lock(f[:-len(".flow.json")]):
                try:
                    fl = json.load(open(f"{ORCH}/tasks/{f}"))
                except (OSError, ValueError) as e:
                    journal(f.split(".flow")[0], "conveyor error: unreadable flow at start", str(e)[:200])
                    continue
                for j, s in list(fl.get("jobs", {}).items()):
                    if s == "running":
                        fl["jobs"][j] = "pending"
                        if j == "exec":
                            fl["adopt"] = True
                save(fl)
    last_janitor = 0
    while True:
        beat()
        reap()
        load_pools()
        if time.time() - last_janitor > 600:
            last_janitor = time.time(); janitor()
        qnow = []
        for f in sorted(os.listdir(ORCH + "/tasks")):
            if not f.endswith(".flow.json"):
                continue
            fl = None
            try:
                # one writer: a CLI command (resume, refix, rebased, ...) waits for this step and is never
                # overwritten by a flow this loop read before the command
                with flow_lock(f[:-len(".flow.json")]):
                    beat()
                    fl = json.load(open(f"{ORCH}/tasks/{f}"))
                    watch(fl)
                    if fl["stage"] in ("ready", "hold"):
                        producer_changed(fl)   # a waiting consumer must not be landed on an old input
                        continue
                    if fl["stage"] in TERMINAL or lost_jobs(fl, f):
                        continue
                    step(fl)
                    qnow += [(fl["id"], j) for j in queued(fl)]
                last_err.pop(f, None)
            except Exception as e:
                crashed(f, fl, e)
        try:
            if limit_until():
                fls = []
                for f in glob.glob(ORCH + "/tasks/*.flow.json"):
                    try:
                        fls.append(json.load(open(f)))
                    except (OSError, ValueError):
                        pass
                announce_limit(fls)
        except Exception as e:
            crashed("limit", None, e)
        try:
            settle()
        except Exception as e:
            crashed("notices", None, e)
        try:
            track_queue(qnow)
            autoscale(qnow)
        except Exception as e:
            crashed("pools", None, e)
        reload_if_changed()
        time.sleep(int(cfg.get("LOOP_SECS", "10")))


def cli(cmd):
    """the human's commands on one task; the caller holds flow_lock(<ID>) (one writer of the flow)"""
    if cmd == "add":
        nodesign = "--no-design" in sys.argv or field(sys.argv[2], "Design").lower().startswith("skip")
        return add(sys.argv[2], "--adopt" in sys.argv, nodesign, "--allow-history" in sys.argv)
    if cmd in ("resume", "refix"):   # the human decided: a fresh budget and fresh recoveries
        fl = load(sys.argv[2]); fl["budget_from"] = task_cost(sys.argv[2]); fl.pop("auto", None)
        fl.pop("open_design_blocking", None); save(fl)   # a design written after the decision is a new one: nothing in it is a repeat
    if cmd == "resume":  # after a human decision: continue a held/escalated task from its stage
        i = sys.argv[2]
        fl = load(i)
        # the final review needs a GREEN test JSON of this exact sha; without one the task goes back to the tester
        # stopped before any executor commit at the design stage; an executor blocked in exec goes back to exec
        design_only = not fl.get("sha") and fl.get("escalated_from") != "exec"
        head = git(i, "rev-parse", "HEAD") if fl.get("sha") else ""
        if head and not head.startswith(fl["sha"]):   # commits made by hand while it was stopped: they are the work now
            if git(i, "status", "--porcelain"):
                sys.exit(f"{i}: the clone is dirty; commit or drop the changes, then resume")
            journal(i, "resume takes the clone HEAD", f"{fl['sha']} -> {head[:7]}: tested and reviewed again")
            fl["sha"] = head[:7]; fl.pop("skip_final", None)
        if fl.pop("dep_escalation", None):   # the human fixed the dependency or accepts the producer's new sha
            take_inputs(fl)
            st0 = fl.get("escalated_from") or "wait"
            if st0 in ("ready", "hold") and fl.get("sha"):
                fl["stage"] = st0
                if st0 == "ready" and fl.get("ready_txt"):
                    open(f"{ORCH}/tasks/{i}.ready", "w").write(fl["ready_txt"])
            elif st0 in ("wait", "design", "design_review", "exec"):   # check/final: as any resume below
                fl.update(stage=st0, jobs={} if st0 == "wait" else {st0: "pending"}, retries=0)
                fl.pop("waits", None); fl.pop("wait_said", None)
            fl.pop("ready_txt", None)
            if fl.get("stage") != "escalated":
                fl.pop("not_before", None); fl.pop("escalated_from", None)
                try: os.remove(f"{ORCH}/tasks/{i}.escalate.txt")
                except OSError: pass
                save(fl)
                journal(i, "resume by the human", f"dependency settled, back to {fl['stage']}")
                sys.exit(0)
        if design_only and fl.get("escalated_from") == "wait":   # e.g. a fixed Depends line: wait again
            fl.update(stage="wait", jobs={}, retries=0)
            fl.pop("not_before", None); fl.pop("escalated_from", None)
            try: os.remove(f"{ORCH}/tasks/{i}.escalate.txt")
            except OSError: pass
            save(fl)
            journal(i, "resume by the human", "waits for its Depends again")
            sys.exit(0)
        if design_only:
            fl.update(stage="design", jobs={"design": "pending"}, design_round=1, retries=0)
            fl.pop("not_before", None)
            try: os.remove(f"{ORCH}/tasks/{i}.escalate.txt")
            except OSError: pass
            save(fl)
            journal(i, "resume by the human", "design stage again")
            sys.exit(0)
        if not fl.get("sha"):   # an executor blocked in exec: its commits above Base are the work, none -> exec again
            head = git(i, "rev-parse", "HEAD")
            start = {git(i, "rev-parse", r) for r in (field(i, "Base"),) if r}
            if fl.get("exec_entry_head"):   # job_exec's own record of the clone HEAD right before the blocked
                # attempt started: the one case Base cannot cover (a plain task never pins it in
                # the Meta, so `start` above is otherwise empty and HEAD always reads as "new work", even when the
                # blocked executor committed nothing at all)
                start.add(fl["exec_entry_head"])
            if head and head not in start:
                fl["sha"] = head[:7]   # the executor reports, the tester and the self-gate name files by the 7-char sha
                journal(i, "resume: sha taken from the clone HEAD", head[:9])
            else:
                fl.update(stage="exec", jobs={"exec": "pending"}, retries=0)
                fl.pop("not_before", None); fl.pop("escalated_from", None)
                try: os.remove(f"{ORCH}/tasks/{i}.escalate.txt")
                except OSError: pass
                save(fl)
                journal(i, "resume by the human", "no commit yet: executor again")
                sys.exit(0)
        green, _t, stale = False, None, ""
        try:
            _t = json.load(open(f"{ORCH}/tasks/{i}.test-{fl.get('sha', '')}.json"))
            green = _t.get("green") is True and _t.get("full") is not False   # an impact run is not enough
        except (OSError, ValueError):
            pass
        if green:   # a report of another tree, or of an older tester/profile/quarantine, is not this run's verdict
            ver, tree = test_version(i), tree_of(i, fl["sha"])
            if not tree or _t.get("tree") != tree:
                green, stale = False, "tree differs"
            elif not version_ok(i, _t.get("test_version"), ver, clean_green(_t)):
                green, stale = False, "test version changed"
        # a green but PARTIAL report (full is False) is the one case ready() always rejects: without
        # need_full the next tester run repeats the same impact-scoped diff and loops forever
        if not green and _t is not None and _t.get("green") is True and _t.get("full") is False:
            fl["need_full"] = True
        fl.pop("skip_final", None); fl.pop("selfgate_loops", None); fl.pop("noop_ref", None); fl.pop("polish", None)
        if green:
            # decide_check picks the next step
            fl.update(stage="check", jobs={"test": "done"}, test=_t)
            if _t.get("full", True):
                fl["last_full"] = fl["sha"]
        else:
            # a resume means "test again": a red report of this tree (any sha spelling) would be carried over
            # by the tree memo and send the task straight back to the executor
            tree = tree_of(i, fl["sha"])
            for p in glob.glob(f"{ORCH}/tasks/{i}.test-*.json"):
                try:
                    t = json.load(open(p))
                except (OSError, ValueError):
                    continue
                if tree and t.get("tree") == tree and not t.get("green"):
                    os.replace(p, p + ".red-prev")
                    journal(i, "resume: red test report set aside", os.path.basename(p))
            ok = isinstance(fl.get("interim"), dict) and fl["interim"].get("verdict") == "approve"
            fl.update(stage="check", jobs={"test": "pending", "interim": "done" if ok else "pending"}, test=None)
            if not ok:
                fl["interim"] = None
        try: os.remove(f"{ORCH}/tasks/{i}.escalate.txt")
        except OSError: pass
        save(fl)
        journal(i, "resume by the human", "tests confirmed green: check stage decides next" if green else
                f"no green current test JSON{' (' + stale + ')' if stale else ''}: tester again")
    elif cmd == "rebased":  # the human rebased the clone: re-test; no new review ONLY if the patch is proven unchanged
        i = sys.argv[2]
        fl = load(i)
        old, prev_stage = fl.get("sha", ""), fl.get("stage")
        new = git(i, "rev-parse", "--short=7", "HEAD")
        same, why, newbase = rebase_proof(i, old, new)
        resolved = "--resolved" in sys.argv
        if same and resolved:   # patch-id -U0 cannot see a script-resolved hunk's new context
            same, why = False, why + "; conflicts were resolved by a script: full review"
        interim_ok = isinstance(fl.get("interim"), dict) and fl["interim"].get("verdict") == "approve"
        # the final review is skipped only for the very commit the final review approved (stage ready)
        final_ok = same and prev_stage == "ready" and bool(old) and fl.get("final_ok_sha") == old
        fl["sha"] = new
        fl.pop("skip_final", None); fl.pop("need_full", None); fl.pop("last_request", None)
        fl.pop("not_before", None)   # a re-test by hand clears the back-off of a killed or failed role job
        if newbase:
            setfield(i, "Base", newbase)   # tester baseline, trailer range and the reviewer diff follow the new base
        if same and (final_ok or interim_ok):   # interim approve carried; final skipped only when final_ok
            fl.update(stage="check", jobs={"test": "pending", "interim": "done"},
                      test=None, interim={"verdict": "approve", "memo_of": old, "findings": []})
            if final_ok:
                fl["skip_final"] = new
            else:
                why += f"; {old} had no final approve (stage {prev_stage}): the final review runs"
        else:
            fl.update(stage="check", jobs={"test": "pending", "interim": "pending"}, test=None, interim=None)
            same = False
        for ext in (".ready", ".escalate.txt"):
            try: os.remove(f"{ORCH}/tasks/{i}{ext}")
            except OSError: pass
        save(fl)
        journal(i, "rebased by human: re-test on the belt" + ("" if same else ", FULL review (patch changed)"), f"{old}->{new}: {why}")
    elif cmd == "refix":  # a human decision extended the budget: the executor works again, one more review round allowed
        i = sys.argv[2]
        fl = load(i)
        fl.update(stage="exec", jobs={"exec": "pending"}, adopt=False, retries=0, test_loops=0)
        fl.pop("polish", None)   # a human refix is real work: docs check and review again
        fl.pop("skip_final", None); fl.pop("dep_escalation", None); fl.pop("timeouts", None)
        fl.pop("selfgate_loops", None); fl.pop("noop_ref", None)
        if fl.get("inputs"):
            fl["inputs_refresh"] = True   # the executor takes the producers' current shas
        fl["last_request"] = "refix"   # a reply with the same commit (or tree and message) is a no-op
        # the old Round request (an earlier refusal or finding) must not outlive the human's decision: replace it
        note = sys.argv[sys.argv.index("--note") + 1] if "--note" in sys.argv[:-1] else ""
        rnd = field(i, "Round") or "0"
        request(i, f"Human refix (round {int(rnd) + 1}): " + (note.strip() or
                f"read the task file sections added since round {rnd}; they replace every earlier request."))
        fl.pop("not_before", None)
        for ext in (".ready", ".escalate.txt"):
            try: os.remove(f"{ORCH}/tasks/{i}{ext}")
            except OSError: pass
        save(fl)
        journal(i, "back to the executor (refix) by the human's decision", "")
    elif cmd == "retry":  # a paused role job (limit, bad reply, no reply) runs at the next cycle, not at not_before
        i = sys.argv[2]
        fl = load(i)
        if not fl.get("not_before"):
            sys.exit(f"{i}: nothing waits for a retry time (stage {fl.get('stage')})")
        fl.pop("not_before", None); save(fl)
        journal(i, "retry now by the human", f"stage {fl.get('stage')}, jobs {fl.get('jobs')}")
    elif cmd == "reparse":  # the router rejected a review reply that holds a valid verdict: take it, no new review
        i = sys.argv[2]
        fl = load(i)
        job = {"check": "interim", "final": "final"}.get(fl.get("stage"))
        if not job or fl.get("jobs", {}).get(job) != "pending":
            sys.exit(f"{i}: no pending review job to re-parse (stage {fl.get('stage')}, jobs {fl.get('jobs')})")
        rnd = field(i, "Round")
        raw = f"{ORCH}/tasks/{i}.review-{rnd}.raw.json"
        runs = [x for x in fl.get("timers", []) if x.get("job") == job and x.get("sha") == fl.get("sha")]
        if not runs or not os.path.exists(raw):
            sys.exit(f"{i}: no {job} reply of {fl.get('sha')} on file ({os.path.basename(raw)})")
        started = time.mktime(time.strptime(runs[-1]["at"], "%Y-%m-%d %H:%M")) - int(runs[-1].get("secs") or 0) - 60
        if os.path.getmtime(raw) < started:   # an older reply (another sha) must not pass for this commit
            sys.exit(f"{i}: {os.path.basename(raw)} is older than the last {job} run of {fl.get('sha')}")
        out = f"{ORCH}/tasks/{i}.review-{rnd}.json"
        r = sh(["python3", "-I", ORCH + "/scripts/parse_reply.py", raw, out, "verdict"], timeout=60)
        if r.returncode != 0:
            sys.exit(f"{i}: still no valid verdict: {(r.stderr or r.stdout).strip()[:200]}")
        v = json.load(open(out))
        fl["retries"] = 0; fl.pop("not_before", None)
        journal(i, f"{job} verdict re-parsed from the raw reply by the human", f"{fl['sha']} {v.get('verdict')}")
        if job == "interim":
            os.replace(out, out.replace(".json", ".interim.json"))
            fl["jobs"]["interim"] = "done"; fl["interim"] = v
            if v.get("verdict") == "approve" and not v.get("requirement_level_issue") and review_key(fl):
                fl.setdefault("approved", {})[review_key(fl)] = fl["sha"]
            save(fl)
            if fl["jobs"].get("test") == "done":
                decide_check(fl)
        else:
            fl["jobs"]["final"] = "done"; save(fl)
            decide_final(fl, v)
    elif cmd == "cancel":  # the human drops the task for good: it leaves the belt, its dependents escalate once
        i = sys.argv[2]
        fl = load(i); fl["stage"] = "cancelled"; fl["jobs"] = {}; save(fl)
        r = sh(["bash", ORCH + "/scripts/kill_task.sh", i], timeout=60)   # a role left running would go on in the clone
        print(r.stdout.strip() or r.stderr.strip())
        for ext in (".ready", ".escalate.txt"):
            try: os.remove(f"{ORCH}/tasks/{i}{ext}")
            except OSError: pass
        journal(i, "cancelled by the human", "")
        janitor()
    elif cmd == "merged":  # ff.sh calls this after a successful ff: the task leaves the "waiting for human" list
        i = sys.argv[2]
        fl = load(i); fl["stage"] = "done"; fl["jobs"] = {}; save(fl)
        try: os.remove(f"{ORCH}/tasks/{i}.ready")
        except OSError: pass
        journal(i, "merged into main (ff.sh)", "")
        janitor()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "":
        sys.exit(__doc__ or "usage: conveyor.py run|add|status|resume|refix ...")
    if cmd == "run":
        # one daemon only: a second `run` must not start. "a+": a refused second start must not wipe the
        # pid of the running daemon, which scripts/daemon.sh reads from this file
        _lock = open(ORCH + "/tasks/conveyor.lock", "a+")
        try:
            fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("conveyor daemon already running")
        _lock.seek(0); _lock.truncate(); _lock.write(f"{os.getpid()}\n"); _lock.flush()
        run()
    elif cmd in ("add", "resume", "rebased", "refix", "merged", "cancel", "retry", "reparse"):
        if len(sys.argv) < 3 or not re.match(ID_RE, sys.argv[2]):
            sys.exit(f"usage: conveyor.py {cmd} <ID>")
        with flow_lock(sys.argv[2], cmd):
            cli(cmd)
    elif cmd == "lint":  # the checks of `add` that read the task file only (no flow, no lock): lint <ID>
        if len(sys.argv) < 3:
            sys.exit("usage: conveyor.py lint <ID>")
        i = sys.argv[2]
        if not re.match(r"^T-[0-9]+$", i) or not os.path.exists(tpath(i)):
            sys.exit(f"no task file {tpath(i)} (copy tasks/TEMPLATE.md; ids are T-<number>)")
        err = task_shape(i) or history_lint(tpath(i))
        print(f"{i}: " + (("REFUSED: " + err.replace("<ID>", i)) if err else "ok"))
        sys.exit(1 if err else 0)
    elif cmd == "quarantine":  # tasks/quarantine.json: cases the tester treats as non-blocking (data, any repo)
        qp = ORCH + "/tasks/quarantine.json"
        try:
            q = json.load(open(qp))
        except (OSError, ValueError):
            q = []
        sub = sys.argv[2] if len(sys.argv) > 2 else "list"
        if sub == "list":
            for e in q:
                print(f"{e.get('since', '')} {e.get('owner_task', '')} {e['case']} | {e.get('reason', '')}")
            sys.exit(0)
        if sub == "add" and len(sys.argv) >= 6:
            case, owner, reason = sys.argv[3], sys.argv[4], " ".join(sys.argv[5:])
            if any(e["case"] == case for e in q):
                sys.exit("already in quarantine")
            q.append({"case": case, "reason": reason, "owner_task": owner, "since": now()})
        elif sub == "rm" and len(sys.argv) == 4:
            if not any(e["case"] == sys.argv[3] for e in q):
                sys.exit("not in quarantine")
            q = [e for e in q if e["case"] != sys.argv[3]]
        else:
            sys.exit("usage: conveyor.py quarantine list | add <case> <owner task> <reason...> | rm <case>")
        json.dump(q, open(qp + ".tmp", "w"), indent=1, ensure_ascii=False)
        os.replace(qp + ".tmp", qp)
        journal(sys.argv[4] if sub == "add" else "-", f"quarantine {sub}", sys.argv[3][:200])
    elif cmd == "landable":
        if len(sys.argv) < 3 or not re.match(ID_RE, sys.argv[2]):
            sys.exit("usage: conveyor.py landable <ID>")
        with flow_lock(sys.argv[2], cmd):
            sha, why = landable(sys.argv[2])
        if why:
            sys.exit(f"{sys.argv[2]}: not landable: {why}")
        print(sha)
    elif cmd == "cost":
        rows, by = [], {}
        for l in open(ORCH + "/tasks/costs.jsonl") if os.path.exists(ORCH + "/tasks/costs.jsonl") else []:
            try:
                rows.append(json.loads(l))
            except ValueError:
                pass
        one = sys.argv[2] if len(sys.argv) > 2 else None
        for d in rows:
            if one in (None, d["id"]):
                k = (d["role"], d["model"] + " " + d["effort"]) if one else (d["id"], "")
                b = by.setdefault(k, [0, 0.0, 0]); b[0] += 1; b[1] += d["usd"]; b[2] += d["secs"]
        for k, (n, usd, secs) in sorted(by.items()):
            print(f"{' '.join(k).strip():34} {n:3} calls  ${usd:7.2f}  {secs // 60:4} min")
        print(f"{'total':34} {sum(b[0] for b in by.values()):3} calls  ${sum(b[1] for b in by.values()):7.2f}")
    elif cmd == "status":
        for f in sorted(os.listdir(ORCH + "/tasks")):
            if f.endswith(".flow.json"):
                d = json.load(open(f"{ORCH}/tasks/{f}"))
                w = " waits for " + ", ".join(f"{x['dep']}@{x['mode']} ({x['state']})" for x in d["waits"]) if d.get("waits") else ""
                print(d["id"], d["stage"], d.get("sha", ""), d.get("jobs", {}), w, d.get("limit_note", ""))
        if limit_until():
            print(f"usage limit: role jobs wait until {time.strftime('%H:%M', time.localtime(limit_until()))}")
    elif cmd == "pools":   # sizes in tasks/pools.json (the daemon re-reads it every cycle), live state beside it
        sub = sys.argv[2] if len(sys.argv) > 2 else "show"
        with open(ORCH + "/tasks/pools.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if not os.path.exists(POOLS_FILE):
                write_atomic(POOLS_FILE, json.dumps(pool_defaults(), indent=1) + "\n")
            c = json.load(open(POOLS_FILE))
            if sub == "set" and len(sys.argv) == 5 and sys.argv[3] == "auto" and sys.argv[4] in ("0", "1"):
                c["auto"] = int(sys.argv[4])
            elif sub == "set" and len(sys.argv) in (5, 6) and sys.argv[3] in POOL_JOBS and sys.argv[-1].isdigit() \
                    and (len(sys.argv) == 5 or sys.argv[4] == "max"):
                p = c["pools"][sys.argv[3]]
                n = int(sys.argv[-1])
                if len(sys.argv) == 6:
                    p["max"] = n; p["size"] = min(p["size"], n)
                else:
                    p["size"] = n; p["max"] = max(p["max"], n)
            elif sub != "show":
                sys.exit("usage: conveyor.py pools show | set <node> <n> | set <node> max <n> | set auto 0|1 "
                         f"(nodes: {' '.join(POOL_JOBS)})")
            if sub == "set":
                check_pools(c)
                write_atomic(POOLS_FILE, json.dumps(c, indent=1) + "\n")
                journal("-", "pools set by the human", " ".join(sys.argv[3:]))
        try:
            stt = json.load(open(POOLS_STATE))
        except (OSError, ValueError):
            stt = {}
        age = int(time.time() - stt.get("at", 0)) if stt else None
        print(f"auto {c.get('auto', 1)}, shrink after {c.get('shrink_after', 30)} empty cycles, raise at most every "
              f"{c.get('raise_every', 6)} cycles; live state " + (f"{age} s old" if age is not None else "none (daemon?)"))
        for n in POOL_JOBS:
            p, l = c["pools"][n], (stt.get("pools") or {}).get(n, {})
            print(f"{n:7} size {p['size']} max {p['max']}  now {l.get('cur', '-')} running {l.get('running', '-')} "
                  f"queue {l.get('queue', '-')} oldest wait {l.get('wait_oldest', '-')} s avg wait {l.get('wait_avg', '-')} s")
