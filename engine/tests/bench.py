#!/usr/bin/env python3
"""Which model and effort is good enough for a role? Real model calls, they cost tokens (each is capped by --max-budget-usd).
usage: bench.py review|exec <model:effort>... [--repeat N] [--jobs N] [--out DIR]
review: diffs with planted defects (and clean ones) read with roles/reviewer.md: defects found, false blocking findings.
exec: small coding tasks judged by hidden tests. Prints quality, cost and time per model:effort."""
import json, os, re, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# name: (task, {file: (before, after)}, {defect: regex of a finding that names it})
REVIEW = {
 "cache": ("Cache resolve(host) for `ttl` seconds. ttl=0 switches the cache off. When the lookup fails, return the last good "
           "address with stale=True; with no last good address raise. Default ttl 60, documented in README.md.",
  {"resolver.py": ('''import socket


def resolve(host):
    return {"ip": socket.gethostbyname(host), "stale": False}
''', '''import socket
import time

TTL = 30
_cache = {}


def resolve(host, ttl=TTL, now=time.time):
    """address of host, cached for ttl seconds (0 = no cache); a failed lookup gives the last good address, stale"""
    hit = _cache.get(host)
    if hit and (not ttl or now() - hit["at"] < ttl):
        return {"ip": hit["ip"], "stale": False}
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        if hit:
            return {"ip": hit["ip"], "stale": False}
        raise
    _cache[host] = {"ip": ip, "at": now()}
    return {"ip": ip, "stale": False}
'''), "README.md": ("# net\n", "# net\n\n`resolve(host)` caches an address for 60 seconds (`ttl=0` switches the cache off).\n")},
  {"ttl0": r"ttl.{0,40}(=|is|of|==)? ?0|not ttl|ttl=0|disable|switch.{0,12}off", "stale": r"stale", "default": r"\b30\b"}),
 "schedule": ("Daily timers: next_run(at, now) gives the next datetime for 'HH:MM' strictly after now; at='' means the timer is off "
              "and next_run returns None. A timer must keep its local wall-clock time across daylight-saving changes.",
  {"timers.py": ('''from datetime import timedelta


def next_run(at, now):
    h, m = map(int, at.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)
''', '''from datetime import timedelta, timezone


def next_run(at, now):
    """next datetime of 'HH:MM' strictly after now (an aware local time); None when the timer is off"""
    if not at:
        return None
    h, m = map(int, at.split(":"))
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if t >= now:
        return t
    return (t.astimezone(timezone.utc) + timedelta(days=1)).astimezone(now.tzinfo)
'''), "panel.py": ('''from timers import next_run


def label(timer, now):
    t = next_run(timer["at"], now)
    return f"next: {t:%H:%M}"
''', None)},
  {"equal": r">=|strict|equal|same minute|exactly", "dst": r"DST|daylight|wall.?clock|UTC", "caller": r"panel|label|None.{0,40}(format|TypeError)"}),
 "files": ("GET /files/<name> serves files below ROOT only. A name that leaves ROOT, or a missing file, gives 404. "
           "A test proves that a path outside ROOT is refused.",
  {"files.py": ("ROOT = '/srv/pub'\n", '''import os

ROOT = "/srv/pub"


def serve(name, root=None):
    """(status, body) of a file below the root; anything else is a 404"""
    root = os.path.realpath(root or ROOT)
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root):
        return 404, b""
    try:
        with open(path, "rb") as f:
            return 200, f.read()
    except FileNotFoundError:
        return 404, b""
'''), "test_files.py": (None, '''import os, tempfile, unittest
from files import serve


class Serve(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        with open(os.path.join(self.root, "a.txt"), "w") as f:
            f.write("hi")

    def test_file(self):
        self.assertEqual(serve("a.txt", self.root), (200, b"hi"))

    def test_outside_is_refused(self):
        self.assertEqual(serve("../no-such-file", self.root)[0], 404)
''')},
  {"prefix": r"prefix|startswith|sibling|separator|commonpath|pub-|public", "isdir": r"IsADirectory|directory.{0,60}(500|raise|crash|error|exception|open)|PermissionError",
   "test": r"no-such-file|missing file|does not exist|nonexistent|non-existent|would (still )?pass|without the (check|guard)|not prove"}),
 "counters": ("Count events per device and keep the counts in counters.json. add() is called from several threads. "
              "A damaged file must not lose the old counts silently: keep it as counters.json.bad and log a warning.",
  {"counters.py": (None, '''import json
import logging
import os
import threading

log = logging.getLogger("counters")
_lock = threading.Lock()


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError:
        return {}


def save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def add(path, device, n=1):
    """count n events of a device (thread-safe)"""
    data = load(path)
    data[device] = data.get(device, 0) + n
    with _lock:
        save(path, data)
    return data[device]
''')},
  {"race": r"lock|race|concurren|thread|lost update", "damaged": r"\.bad|damaged|corrupt|ValueError|silently"}),
 "clean-units": ("Show power in kW from 1000 W up, with one decimal; below that in whole watts. None gives '-'.",
  {"units.py": ('def power(w):\n    return f"{w} W"\n', '''def power(w):
    """'-' for no reading, whole watts below 1000 W, else kW with one decimal"""
    if w is None:
        return "-"
    watts = round(w)
    if abs(watts) >= 1000:
        return f"{w / 1000:.1f} kW"
    return f"{watts} W"
'''), "test_units.py": (None, '''import unittest
from units import power


class Power(unittest.TestCase):
    def test_all(self):
        for w, s in ((None, "-"), (0, "0 W"), (999.4, "999 W"), (999.6, "1.0 kW"), (1000, "1.0 kW"), (2540, "2.5 kW"), (-1500, "-1.5 kW")):
            self.assertEqual(power(w), s)
''')}, {}),
 "clean-retry": ("fetch(get, tries=3): call get() until it works, at most `tries` times, waiting 1, 2, 4 ... seconds between "
                 "attempts through the injected sleep. Only OSError is retried. The last error is raised.",
  {"fetch.py": ("def fetch(get):\n    return get()\n", '''import time


def fetch(get, tries=3, sleep=time.sleep):
    """get() with at most `tries` attempts; waits 1, 2, 4 ... s after an OSError and raises the last one"""
    if tries < 1:
        raise ValueError("tries must be at least 1")
    for n in range(tries):
        try:
            return get()
        except OSError:
            if n == tries - 1:
                raise
            sleep(2 ** n)
'''), "test_fetch.py": (None, '''import unittest
from fetch import fetch


class Fetch(unittest.TestCase):
    def run_with(self, *results, **kw):
        waits, left = [], list(results)

        def get():
            r = left.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        try:
            return fetch(get, sleep=waits.append, **kw), waits, len(left)
        except Exception as e:
            return e, waits, len(left)

    def test_second_try(self):
        self.assertEqual(self.run_with(OSError(), 7), (7, [1], 0))

    def test_gives_up_with_the_last_error(self):
        last = OSError("c")
        self.assertEqual(self.run_with(OSError("a"), OSError("b"), last, 7), (last, [1, 2], 1))

    def test_other_errors_are_not_retried(self):
        e = KeyError("x")
        self.assertEqual(self.run_with(e, 7), (e, [], 1))

    def test_bad_tries(self):
        self.assertIsInstance(self.run_with(7, tries=0)[0], ValueError)
''')}, {}),
}
# name: (task, {file: text}, hidden test)
EXEC = {
 "quiet": ("In quiet.py write active(windows, now). windows is a list of {'days': [0..6, Monday=0], 'from': 'HH:MM', 'to': 'HH:MM'}, now a "
           "datetime. True when now is inside a window. The start is included, the end is not. A window with to <= from goes over "
           "midnight and belongs to the day it starts on (from == to: 24 hours). An empty list is never active.",
  {"quiet.py": "def active(windows, now):\n    raise NotImplementedError\n"}, '''
from datetime import datetime as D
from quiet import active
fri = [{"days": [4], "from": "22:00", "to": "06:00"}]
T = [(fri, D(2026,12,18,22,0), 1), (fri, D(2026,12,18,21,59,59), 0), (fri, D(2026,12,19,5,59,59), 1), (fri, D(2026,12,19,6,0), 0),
     (fri, D(2026,12,18,5,0), 0), (fri, D(2026,12,19,23,0), 0), ([{"days":[6],"from":"23:00","to":"01:00"}], D(2026,12,21,0,30), 1),
     ([{"days":[0],"from":"08:00","to":"08:00"}], D(2026,12,22,7,59), 1), ([{"days":[0],"from":"08:00","to":"08:00"}], D(2026,12,22,8,0), 0),
     ([{"days":[0],"from":"08:00","to":"08:00"}], D(2026,12,21,7,0), 0), ([], D(2026,12,21), 0), ([{"days":[1],"from":"09:00","to":"10:00"}], D(2026,12,22,9,30), 1)]
for w, n, r in T: assert bool(active(w, n)) == bool(r), (w, n, r)
'''),
 "migrate": ("In settings.py rename the setting 'timeout' (seconds) to 'timeout_ms' (milliseconds, default 5000). load(path) reads an old file "
             "and converts it; when a file has both, timeout_ms wins. After load the dict never has 'timeout'. save() must not change keys it "
             "does not know. client.py uses the setting and must behave as before. A missing file gives the defaults. A damaged file raises.",
  {"settings.py": '''import json

DEFAULTS = {"timeout": 5, "host": "localhost"}


def load(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    return {**DEFAULTS, **data}


def save(path, s):
    with open(path, "w") as f:
        json.dump(s, f)
''', "client.py": '''def connect_args(s):
    """timeout in seconds for socket.create_connection; 0 means no timeout (None)"""
    return {"address": s["host"], "timeout": s["timeout"] or None}
'''}, '''
import json, os, tempfile
from settings import load, save
from client import connect_args
p = os.path.join(tempfile.mkdtemp(), "s.json")
assert load(p)["timeout_ms"] == 5000 and "timeout" not in load(p)
def w(d): json.dump(d, open(p, "w"))
w({"timeout": 2.5, "x": {"a": 1}}); s = load(p); assert s["timeout_ms"] == 2500 and "timeout" not in s and s["x"] == {"a": 1}
save(p, s); assert json.load(open(p))["x"] == {"a": 1} and "timeout" not in json.load(open(p))
w({"timeout": 9, "timeout_ms": 100}); s = load(p); assert s["timeout_ms"] == 100 and "timeout" not in s
assert connect_args(load(p))["timeout"] == 0.1
w({"timeout": 0}); assert load(p)["timeout_ms"] == 0 and connect_args(load(p))["timeout"] is None
w({"timeout_ms": 0, "timeout": 3}); assert load(p)["timeout_ms"] == 0
open(p, "w").write("{"); 
try: load(p); assert 0, "damaged file accepted"
except ValueError: pass
'''),
 "lru": ("In lru.py write class Cache(size, ttl, clock): get(key, default=None), put(key, value), __len__. At most `size` live entries, the least "
         "recently used one goes first (get and put both count as use). An entry dies ttl seconds after its put (at exactly ttl it is dead); "
         "get does not extend that. A dead entry is never returned, never counted, and never pushes out a live one. size 0 stores nothing. "
         "None is a valid value. It is used from several threads.",
  {"lru.py": "class Cache:\n    pass\n"}, '''
import threading
from lru import Cache
t = [0]; C = lambda s=2, l=10: Cache(s, l, lambda: t[0])
c = C(); c.put("a",1); c.put("b",2); c.get("a"); c.put("c",3); assert c.get("b") is None and c.get("a")==1 and len(c)==2
t[0]=0; c=C(); c.put("a",1); t[0]=9; assert c.get("a")==1; t[0]=10; assert c.get("a","x")=="x" and len(c)==0
t[0]=0; c=C(); c.put("a",1); t[0]=5; c.put("b",2); assert c.get("a")==1; t[0]=11; c.put("c",3); assert c.get("b")==2 and c.get("c")==3
t[0]=0; c=C(0); c.put("a",1); assert c.get("a") is None and len(c)==0
c=C(); c.put("n",None); assert c.get("n","x") is None
t[0]=0; c=C(); c.put("a",1); t[0]=6; c.put("a",2); t[0]=12; assert c.get("a")==2
c=C(50); err=[]
def work(k):
    try:
        for i in range(3000): c.put((k,i%60),i); c.get((k,(i*7)%60)); len(c)
    except Exception as e: err.append(e)
ts=[threading.Thread(target=work,args=(k,)) for k in range(6)]; [x.start() for x in ts]; [x.join() for x in ts]; assert not err, err; assert len(c)<=50
'''),
}


def call(cfg, cwd, prompt, *args):
    model, effort = cfg.split(":")
    t = time.time()
    r = subprocess.run([os.environ.get("CLAUDE_BIN", "claude"), "-p", "--output-format", "json", "--safe-mode", "--model", model, "--effort", effort,
                        "--settings", '{"language":"english"}', "--max-budget-usd", os.environ.get("BENCH_BUDGET", "1.5"), *args], input=prompt, cwd=cwd, capture_output=True, text=True, timeout=1500)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        d = {"result": "", "total_cost_usd": 0, "is_error": True}
    return d, time.time() - t


def verdict(text):
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return None


def review(cfg, name, out):
    task, files, defects = REVIEW[name]
    d = tempfile.mkdtemp(prefix="bench-"); o, w = d + "/orch", d + "/review"; os.makedirs(o + "/tasks"); os.makedirs(w)
    g = lambda *a: subprocess.run(["git", "-C", w, "-c", "user.email=b@b", "-c", "user.name=b", *a], capture_output=True, text=True).stdout
    g("init", "-q")
    for k, (a, b) in files.items():
        if a is not None:
            open(f"{w}/{k}", "w").write(a)
    g("add", "-A"); g("commit", "-qm", "base", "--allow-empty")
    for k, (a, b) in files.items():
        if b is not None:
            open(f"{w}/{k}", "w").write(b)
    g("add", "-A"); open(o + "/tasks/T-1.diff", "w").write(g("diff", "--cached")); shutil.rmtree(w + "/.git")
    open(o + "/tasks/T-1.md", "w").write(f"# T-1\n\n## Goal\n{task}\n\n## Meta\n- Risk: med\n")
    open(o + "/tasks/T-1.commitmsg", "w").write("Implement the task\n")
    role = o + "/role.md"; open(role, "w").write(f"ORCH_DIR = {o}\n\n" + open(SRC + "/roles/reviewer.md").read())
    r, secs = call(cfg, w, json.dumps({"type": "review_request", "task": "T-1", "commit": "1234567"}), "--append-system-prompt-file", role,
                   "--add-dir", o, "--tools", "Bash,Read", "--allowedTools", "Bash(ls *)", "Bash(grep *)", "Bash(cat *)")
    v = verdict(r.get("result") or ""); f = [x for x in (v or {}).get("findings", []) if x.get("severity") == "blocking"]
    txt = [json.dumps(x) for x in f]
    hit = {k for k, rx in defects.items() if any(re.search(rx, t, re.I) for t in txt)}
    json.dump({"cfg": cfg, "case": name, "hit": sorted(hit), "miss": sorted(set(defects) - hit), "reply": v, "raw": r}, open(f"{out}/review-{cfg.replace(':', '-')}-{name}-{time.time_ns()}.json", "w"), indent=1)
    shutil.rmtree(d, ignore_errors=True)
    return dict(ok=len(hit), of=len(defects), false=len(f) if not defects else 0, bad=v is None, usd=r.get("total_cost_usd") or 0, secs=secs, note=f"{name}: missed {sorted(set(defects) - hit)}" if set(defects) - hit else "")


def execute(cfg, name, out):
    task, files, hidden = EXEC[name]
    d = tempfile.mkdtemp(prefix="bench-")
    for k, s in files.items():
        open(f"{d}/{k}", "w").write(s)
    r, secs = call(cfg, d, task + "\n\nWrite tests first (unittest, test_*.py), then the code. Run them with `python3 -m unittest`. Change nothing else. "
                   "Reply with one line.", "--permission-mode", "acceptEdits", "--tools", "Bash,Read,Edit,Write", "--allowedTools", "Bash(python3 -m unittest*)", "Bash(ls *)")
    open(d + "/hidden_check.py", "w").write(hidden)
    h = subprocess.run([sys.executable, "hidden_check.py"], cwd=d, capture_output=True, text=True, timeout=60)
    own = any(f.startswith("test") for f in os.listdir(d)); ok = h.returncode == 0 and own
    note = "" if ok else f"{name}: {(h.stderr.strip().splitlines() or ['no tests written'])[-1][:120]}"
    json.dump({"cfg": cfg, "case": name, "ok": ok, "err": h.stderr, "raw": r}, open(f"{out}/exec-{cfg.replace(':', '-')}-{name}-{time.time_ns()}.json", "w"), indent=1)
    shutil.rmtree(d, ignore_errors=True)
    return dict(ok=int(ok), of=1, false=0, bad=bool(r.get("is_error")), usd=r.get("total_cost_usd") or 0, secs=secs, note=note)


def main():
    a = sys.argv[1:]; opt = {"--repeat": "1", "--jobs": "4", "--out": ""}
    for k in opt:
        if k in a:
            n = a.index(k); opt[k] = a[n + 1]; del a[n:n + 2]
    if len(a) < 2 or a[0] not in ("review", "exec") or not all(re.match(r"^[a-z0-9.-]+:(low|medium|high|xhigh|max)$", c) for c in a[1:]):
        sys.exit(__doc__)
    out = opt["--out"] or tempfile.mkdtemp(prefix="bench-out-"); os.makedirs(out, exist_ok=True)
    fn, cases = (review, REVIEW) if a[0] == "review" else (execute, EXEC)
    with ThreadPoolExecutor(int(opt["--jobs"])) as ex:
        jobs = {c: [ex.submit(fn, c, n, out) for n in cases for _ in range(int(opt["--repeat"]))] for c in a[1:]}
        print(f"{'model:effort':16} {'found' if a[0] == 'review' else 'passed':>8} {'false':>5} {'bad':>3} {'usd/run':>8} {'s/run':>6}")
        for c, js in jobs.items():
            r = [j.result() for j in js]; n = len(r)
            print(f"{c:16} {sum(x['ok'] for x in r):>4}/{sum(x['of'] for x in r):<3} {sum(x['false'] for x in r):>5} {sum(x['bad'] for x in r):>3} "
                  f"{sum(x['usd'] for x in r) / n:>8.3f} {sum(x['secs'] for x in r) / n:>6.0f}  " + "; ".join(sorted({x['note'] for x in r if x['note']})), flush=True)
    print("replies:", out)


if __name__ == "__main__":
    main()
