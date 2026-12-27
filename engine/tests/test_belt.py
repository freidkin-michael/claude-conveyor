#!/usr/bin/env python3
"""End-to-end test of the belt on a temporary repo with a stub `claude`. Nothing real is touched: its own
orchestration dir, its own "live" repo, no network, no model. usage: python3 tests/test_belt.py"""
import fcntl, json, os, re, shutil, subprocess, sys, tempfile, time, unittest

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUB = r'''#!/usr/bin/env python3
import json, os, re, subprocess, sys
O = os.environ["STUB_ORCH"]
a = sys.argv; role = re.search(r"\.([a-z_]+)\.prompt\.md", a[a.index("--append-system-prompt-file") + 1]).group(1)
i = re.search(r"(T-\d+)\.", os.path.basename(a[a.index("--append-system-prompt-file") + 1])).group(1)
msg = json.load(sys.stdin)
if os.path.exists(O + "/signed_out"):
    print(json.dumps({"is_error": True, "api_error_status": None, "result": "Failed to authenticate: this login reached its time limit"})); sys.exit(1)
open(O + "/calls", "a").write(f"{i} {role}\n")
plan = json.load(open(O + "/plan.json")).get(i, {})
sh = lambda *c: subprocess.run(c, capture_output=True, text=True)
seen = open(O + "/calls").read().split("\n").count(f"{i} {role}")
def out(d): print(json.dumps({"result": json.dumps(d), "session_id": "", "is_error": False})); sys.exit(0)
if role == "designer": out({"type": "design", "task": i, "design": "Goal and approach. " * 20})
if role == "design_reviewer": out({"type": "verdict", "task": i, "verdict": "approve", "findings": [], "checks_run": []})
if role == "reviewer":
    if seen <= plan.get("review_fail", 0):
        out({"type": "verdict", "task": i, "verdict": "changes_requested", "checks_run": [],
             "findings": [{"file": "a.py", "line": 1, "severity": "blocking", "issue": "MARKER wrong value", "fix_hint": "fix"}]})
    out({"type": "verdict", "task": i, "verdict": "approve", "findings": [], "checks_run": [{"cmd": "prior: a.py:1 MARKER wrong value", "result": "fixed"}]})
if plan.get("sleep"):
    import time; time.sleep(plan["sleep"])
task = open(f"{O}/tasks/{i}.md").read()
open(O + "/saw", "a").write(f"{i} {seen} {'MARKER' in task}\n")
open("a.py", "a").write(f"y{seen} = {seen}\n")
if seen <= plan.get("red", 0): open("full_red", "w").write("x\n")
elif os.path.exists("full_red"): os.remove("full_red")
sh("git", "add", "-A")
sh("git", "commit", "-q", *(["--amend", "--no-edit"] if seen > 1 else ["-m", "Add y"]))
g = sh("bash", O + "/scripts/self_gate.sh")
open(O + "/gate.log", "a").write(g.stdout + g.stderr)
sha = sh("git", "rev-parse", "--short=7", "HEAD").stdout.strip()
out({"type": "report", "task": i, "commit": sha, "checks": [], "deviations": [], "risks": [],
     "self_review": {"docs_vs_code": "ok", "commit_msg_vs_diff": "ok", "reviewer_checklist": "ok"}})
'''
PROFILE = '''REPO_URL={live}
REPO="$ORCH_DIR/mirror/toy.git"
MAIN_BRANCH=main
TEST_SOURCE="python3 -m py_compile a.py"
TEST_COMPILED="test ! -e full_red || {{ echo 'FAILED tests/t.py::test_x - boom'; exit 1; }}"
PREFLIGHT_ASCII=1
profile_quick_tests() {{ python3 -m py_compile a.py; }}
profile_land() {{ git -C "$REPO_URL" fetch -q "$2" "$3" && git -C "$REPO_URL" merge -q --ff-only "$3"; }}
'''
TASK = "# {i}: toy\n\n## Goal\nAdd y.\n\n## Acceptance (runnable)\n- `python3 a.py` -> exit 0\n\n## Meta\n- Repo: toy\n- Risk: {risk}\n- Design: {design}\n- Base:\n- Round: 0\n"


def live_model(keep):
    """`test_belt.py --real`: one toy task with the real `claude` (costs tokens): do the role permissions work?"""
    b = Belt("test_role_rules"); b.setUp(); b.env.pop("CLAUDE_BIN"); print("dir:", b.t)
    open(b.o + "/tasks/T-9.md", "w").write(TASK.format(i="T-9", design="skip", risk="low").replace(
        "Add y.", "Add a function add(a, b) to a.py that returns a + b.").replace("`python3 a.py` -> exit 0",
        "`python3 -c 'import a; assert a.add(2, 3) == 5'` -> exit 0"))
    print(b.cv("add", "T-9").stdout); b.run_belt()
    try:
        print("stage:", b.wait("T-9", ("ready", "escalated"), 900))
        print(b.sh("git", "-C", b.o + "/wt/exec-T-9", "show", "HEAD").stdout)
        print(open(b.o + "/journal.md").read()); print(json.dumps(json.load(open(b.o + "/tasks/T-9.assign-1.json")), indent=1))
    finally:
        b.d.terminate(); b.d.wait(20)
        if not keep:
            b.d = None; shutil.rmtree(b.t, ignore_errors=True)


class Belt(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="belt-"); self.o = self.t + "/orch"; self.live = self.t + "/live"
        os.makedirs(self.o + "/tasks")
        for d in ("scripts", "roles"):
            shutil.copytree(f"{SRC}/{d}", f"{self.o}/{d}", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(SRC + "/models.conf", self.o); os.makedirs(self.o + "/profiles")
        ex = SRC + "/config.env.example"
        c = open(ex if os.path.exists(ex) else SRC + "/config.env").read()
        for k, v in (("ORCH_DIR", ""), ("WT_DIR", "/wt"), ("REVIEW_DIR", "/review")):
            c = re.sub(rf"(?m)^{k}=.*$", f"{k}={self.o}{v}", c)
        c = re.sub(r"(?m)^GIT_EMAIL=.*$", "GIT_EMAIL=t@example.invalid", re.sub(r"(?m)^DEFAULT_REPO=.*$", "DEFAULT_REPO=toy", c)) + "LOOP_SECS=1\nAUTO_RECOVER_WAIT=1\nNOTIFY_CMD='cat >> tasks/told; echo $BELT_KIND >> tasks/told'\n"
        open(self.o + "/config.env", "w").write(c)
        self.sh("git", "init", "-q", "-b", "main", self.live)
        self.git("config", "user.email", "t@t"); self.git("config", "user.name", "t")
        open(self.live + "/a.py", "w").write("x = 1\n"); open(self.live + "/.gitignore", "w").write("__pycache__/\n")
        self.git("add", "-A"); self.git("commit", "-qm", "init")
        open(self.o + "/profiles/toy.sh", "w").write(PROFILE.format(live=self.live))
        open(self.t + "/claude", "w").write(STUB); os.chmod(self.t + "/claude", 0o755)
        self.env = dict(os.environ, CLAUDE_BIN=self.t + "/claude", STUB_ORCH=self.o, CONVEYOR_ORCH=self.o)
        self.plan({}); self.d = None

    def tearDown(self):
        if self.d:
            self.d.terminate(); self.d.wait(20)
        shutil.rmtree(self.t, ignore_errors=True)

    def sh(self, *c):
        return subprocess.run(c, capture_output=True, text=True, env=getattr(self, "env", None))

    def git(self, *a):
        return self.sh("git", "-C", self.live, *a).stdout.strip()

    def cv(self, *a):
        return self.sh("python3", self.o + "/scripts/conveyor.py", *a)

    def plan(self, p):
        json.dump(p, open(self.o + "/plan.json", "w"))

    def task(self, i, design="skip", risk="low", text=None):
        open(f"{self.o}/tasks/{i}.md", "w").write(text or TASK.format(i=i, design=design, risk=risk))

    def run_belt(self):
        self.d = subprocess.Popen(["python3", self.o + "/scripts/conveyor.py", "run"], env=self.env,
                                  stdout=open(self.t + "/d.log", "w"), stderr=subprocess.STDOUT)

    def flow(self, i):
        try:
            return json.load(open(f"{self.o}/tasks/{i}.flow.json"))
        except (OSError, ValueError):
            return {}

    def wait(self, i, stages, secs=120):
        end = time.time() + secs
        while time.time() < end:
            f = self.flow(i)
            if f.get("stage") in stages:
                return f["stage"]
            if f.get("retries"):
                break   # a role failed: the next try is minutes away
            time.sleep(0.5)
        j = open(self.o + "/journal.md").read() if os.path.exists(self.o + "/journal.md") else ""
        self.fail(f"{i} stuck in {self.flow(i)}\n{j[-3000:]}\n{open(self.t + '/d.log').read()[-2000:]}")

    def test_design_to_landing(self):
        self.task("T-1", design="yes", risk="high")
        r = self.cv("add", "T-1"); self.assertEqual(r.returncode, 0, r.stderr)
        self.run_belt(); self.assertEqual(self.wait("T-1", ("ready", "escalated")), "ready")
        self.assertEqual(open(self.o + "/calls").read().split("\n")[:4],
                         ["T-1 designer", "T-1 design_reviewer", "T-1 executor", "T-1 reviewer"])
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1", "the belt never lands by itself")
        r = self.sh("bash", self.o + "/scripts/ff.sh", "T-1"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")

    def test_findings_reach_the_executor_and_a_red_full_suite_goes_back(self):
        self.plan({"T-2": {"review_fail": 1, "red": 1}})
        self.task("T-2"); self.cv("add", "T-2"); self.run_belt()
        self.assertEqual(self.wait("T-2", ("ready", "escalated")), "ready")
        saw = open(self.o + "/saw").read()
        self.assertIn("T-2 1 False", saw); self.assertIn("T-2 3 True", saw)   # red, then the finding

    def test_ff_refuses_what_was_not_approved(self):
        self.task("T-3"); self.cv("add", "T-3")
        ff = lambda: self.sh("bash", self.o + "/scripts/ff.sh", "T-3")
        self.assertNotEqual(ff().returncode, 0)
        self.run_belt(); self.wait("T-3", ("ready",))
        c = self.o + "/wt/exec-T-3"; open(c + "/a.py", "a").write("broken(\n")
        self.assertIn("dirty", ff().stderr)
        self.sh("git", "-C", c, "commit", "-qam", "late edit")
        r = ff(); self.assertNotEqual(r.returncode, 0); self.assertIn("not the approved commit", r.stderr)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_main_moved_rebase_land_and_cleanup(self):
        self.assertIn("no task file", self.cv("lint", "T-10").stderr)
        self.task("T-10"); self.assertEqual(self.cv("lint", "T-10").returncode, 0)
        self.cv("add", "T-10"); self.run_belt(); self.wait("T-10", ("ready",)); old = self.flow("T-10")["sha"]
        open(self.live + "/b.py", "w").write("z = 1\n"); self.git("add", "-A"); self.git("commit", "-qm", "other")
        r = self.sh("bash", self.o + "/scripts/ff.sh", "T-10")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.flow("T-10")["stage"], "ready")
        r = self.sh("bash", self.o + "/scripts/rebase_task.sh", "T-10"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wait("T-10", ("ready",)); self.assertNotEqual(self.flow("T-10")["sha"], old)
        os.makedirs(self.o + "/wt/exec-T-100")   # a name that starts the same stays
        r = self.sh("bash", self.o + "/scripts/ff.sh", "T-10"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "3")
        time.sleep(3); self.sh("python3", self.o + "/scripts/janitor.py", "--quiet")
        self.assertFalse(os.path.exists(self.o + "/wt/exec-T-10"), open(self.o + "/journal.md").read()[-1500:])
        self.assertTrue(os.path.exists(self.o + "/wt/exec-T-100"))
        self.assertIn("T-10 ", open(self.o + "/tasks/retired.list").read())

    def test_a_task_file_that_would_lose_requests_is_refused(self):
        self.task("T-4", text="# T-4\n\n- Repo: toy\n")
        r = self.cv("add", "T-4"); self.assertNotEqual(r.returncode, 0); self.assertIn("## Goal", r.stderr)
        self.task("T-5", text=TASK.format(i="T-5", design="skip", risk="low").replace("- Round: 0\n", "").replace("- Base:\n", "").replace("- Repo: toy\n", ""))
        self.assertEqual(self.cv("add", "T-5").returncode, 0)
        s = open(self.o + "/tasks/T-5.md").read(); self.assertRegex(s, r"(?m)^- Round: 0"); self.assertRegex(s, r"(?m)^- Base:")
        self.run_belt(); self.assertEqual(self.wait("T-5", ("ready", "escalated")), "ready")   # no Repo line: DEFAULT_REPO

    def test_a_failed_acceptance_never_reaches_the_tester(self):
        self.task("T-8", text=TASK.format(i="T-8", design="skip", risk="low").replace("`python3 a.py`", "`grep -q nothing a.py`"))
        self.cv("add", "T-8"); self.run_belt(); self.assertEqual(self.wait("T-8", ("ready", "escalated")), "escalated")
        self.assertIn("acceptance", open(self.o + "/tasks/T-8.escalate.txt").read())
        self.assertNotIn("tester started", open(self.o + "/journal.md").read())

    def test_cancel_stops_the_role(self):
        self.plan({"T-6": {"sleep": 300}}); self.task("T-6"); self.cv("add", "T-6"); self.run_belt()
        end = time.time() + 60
        while time.time() < end and "T-6 executor" not in (open(self.o + "/calls").read() if os.path.exists(self.o + "/calls") else ""):
            time.sleep(0.5)
        self.cv("cancel", "T-6"); time.sleep(2)
        self.assertEqual(self.flow("T-6").get("stage"), "cancelled")
        self.assertEqual(self.sh("pgrep", "-f", self.t + "/claude").stdout, "")

    def test_a_hung_run_of_the_executor_ends_by_itself(self):
        self.task("T-40"); clone = self.o + "/wt/exec-T-40"; os.makedirs(self.o + "/wt", exist_ok=True)
        self.sh("git", "clone", "-q", self.live, clone)
        os.makedirs(clone + "/tests"); hang = "import subprocess, time\nsubprocess.Popen(['sleep', '4242.5'])\ntime.sleep(4242)\n"
        open(clone + "/hang.py", "w").write(hang)
        prof = open(self.o + "/profiles/toy.sh").read()
        prof = re.sub(r"(?m)^profile_quick_tests.*$", 'profile_quick_tests() { [ "$1" != tests/red.py ] || return 1; [ "$1" != tests/env.py ] || return 3; [ "$1" != tests/green.py ] || return 0; echo "files $*"; python3 hang.py x; }', prof)
        prof = re.sub(r"(?m)^TEST_SOURCE=.*$", 'TEST_SOURCE="python3 hang.py x"', prof)
        open(self.o + "/profiles/toy.sh", "w").write(prof)
        with open(self.o + "/config.env", "a") as f:
            f.write("TEST_QUICK_TIMEOUT=2\nTEST_SOURCE_TIMEOUT=2\n")
        run = lambda *a: subprocess.run(["bash", self.o + "/scripts/run_tests.sh", *a], cwd=clone, env=self.env, capture_output=True, text=True, timeout=60)
        for args, says in ((("tests/a.py", "tests/b.py::test_x"), "files tests/a.py tests/b.py::test_x"), ((), "RED")):
            r = run(*args); out = r.stdout + r.stderr
            self.assertEqual(r.returncode, 1, out); self.assertIn("HUNG", out); self.assertIn("KeyboardInterrupt", out); self.assertIn("hang.py", out); self.assertIn(says, out)
            self.assertNotIn("sleep 4242.5", self.sh("ps", "-eo", "args").stdout.split("\n"), "what the run started is left behind")
        for f, rc in (("red", 1), ("env", 3), ("green", 0)):
            r = run(f"tests/{f}.py"); self.assertEqual(r.returncode, rc, r.stdout + r.stderr); self.assertNotIn("HUNG", r.stdout)
        self.assertEqual(run("tests/a.py; id").returncode, 3)

    def test_role_rules(self):
        self.task("T-7")
        e = dict(self.env, LAUNCH_PRINT_ROLE="1")
        out = lambda r: subprocess.run(["bash", self.o + "/scripts/launch_role.sh", r, "T-7"], env=e, capture_output=True, text=True).stdout
        x = out("executor"); allow = re.findall(r"^== allow: (.*)", x, re.M); deny = re.findall(r"^== deny: (.*)", x, re.M)
        for bad in ("cp", "docker", "curl", "rebase", "push", "python3"):
            self.assertFalse([a for a in allow if bad in a.replace(self.t, "")], bad)
        self.assertTrue({"Bash(docker *)", "Bash(git *--output*)", "Bash(cp *)", f"Edit(/{self.live}/**)"} <= set(deny))
        self.assertIn("== deny: Edit\n", out("reviewer"))


    def test_a_silent_role_is_stopped_and_costs_are_kept(self):
        run = lambda stall, code: subprocess.run([sys.executable, SRC + "/scripts/run_role.py", "T-1", "executor", "m", "low", "60", "--",
              sys.executable, "-uc", code], env=dict(self.env, ORCH_DIR=self.o, ROLE_STALL=str(stall)), stdin=subprocess.DEVNULL, capture_output=True, text=True)
        t = time.time(); r = run(2, "import time; time.sleep(50)")
        self.assertEqual(r.returncode, 124, r.stderr); self.assertLess(time.time() - t, 20); self.assertIn("silent", r.stderr)
        r = run(20, "import json; print(json.dumps({'type':'assistant','message':{'id':'a','content':[{'type':'tool_use','id':'1','name':'Edit',"
                    "'input':{'file_path':'/x/core/a.py'}}]}})); print(json.dumps({'type':'result','result':'ok','total_cost_usd':0.25}))")
        self.assertEqual((r.returncode, json.loads(r.stdout)["result"]), (0, "ok"), r.stderr)
        self.assertEqual(json.load(open(self.o + "/tasks/T-1.live.json"))["last"], "Edit core/a.py")
        self.assertEqual([json.loads(l)["usd"] for l in open(self.o + "/tasks/costs.jsonl")], [0, 0.25])


    def told(self):
        time.sleep(1)
        return open(self.o + "/tasks/told").read() if os.path.exists(self.o + "/tasks/told") else ""

    def test_low_risk_has_no_design_and_the_human_is_told_when_ready(self):
        self.task("T-11", design="auto"); self.cv("add", "T-11"); self.run_belt()
        self.assertEqual(self.wait("T-11", ("ready", "escalated")), "ready")
        self.assertNotIn("designer", open(self.o + "/calls").read()); self.assertIn("T-11 is ready", self.told())

    def test_the_belt_gets_over_a_repeated_finding_by_itself(self):
        self.plan({"T-12": {"review_fail": 3}})
        self.task("T-12"); self.cv("add", "T-12"); self.run_belt()
        self.assertEqual(self.wait("T-12", ("ready", "escalated")), "ready")
        j = open(self.o + "/journal.md").read(); self.assertIn("goes on by itself (exec, 1/2)", j)
        self.assertIn("to executor (opus high)", j); self.assertNotIn("needs you", self.told())

    def test_budget_and_notices(self):
        with open(self.o + "/config.env", "a") as f:
            f.write("TASK_BUDGET_USD=1\nNOTIFY_REPEAT_H=0.0005\n")
        open(self.o + "/tasks/costs.jsonl", "w").write('{"id": "T-13", "role": "executor", "model": "m", "effort": "low", "usd": 2, "secs": 9}\n')
        self.task("T-13"); self.cv("add", "T-13"); self.run_belt()
        self.assertEqual(self.wait("T-13", ("ready", "escalated")), "escalated")
        time.sleep(4); t = self.told(); self.assertIn("cost $2.00", t); self.assertIn("reminder", t)
        self.assertIn("$   2.00", self.cv("cost").stdout)
        self.cv("resume", "T-13"); self.assertEqual(self.wait("T-13", ("ready",)), "ready")

    def test_a_settled_message_is_taken_back(self):
        with open(self.o + "/config.env", "a") as f:
            f.write("NOTIFY_SETTLED=1\nNOTIFY_CMD='[ $BELT_KIND = settled ] && [ ! -e tasks/up ] && exit 1; echo $BELT_TASK $BELT_KIND >> tasks/told'\n")
        self.task("T-14"); self.cv("add", "T-14"); self.run_belt()
        self.assertEqual(self.wait("T-14", ("ready", "escalated")), "ready")
        time.sleep(4); t = self.told(); self.assertIn("T-14 ready", t); self.assertNotIn("settled", t)
        self.cv("cancel", "T-14"); time.sleep(4)
        self.assertNotIn("settled", self.told()); self.assertIn("T-14", open(self.o + "/tasks/notify.open.json").read(), "a failed one is kept")
        open(self.o + "/tasks/up", "w").close()
        end = time.time() + 75
        while time.time() < end and "settled" not in self.told():
            time.sleep(1)
        time.sleep(3); self.assertEqual(self.told().count("T-14 settled"), 1)
        self.assertEqual(json.load(open(self.o + "/tasks/notify.open.json")), {})

    def test_signed_out_is_told_once_and_goes_on_by_itself(self):
        with open(self.o + "/config.env", "a") as f:
            f.write("LOGIN_RETRY=1\nNOTIFY_SETTLED=1\n")
        open(self.o + "/signed_out", "w").close()
        self.task("T-16"); self.cv("add", "T-16"); self.run_belt()
        end = time.time() + 60
        while time.time() < end and open(self.o + "/journal.md").read().count("exec failed, auto-retry") < 8:
            time.sleep(0.5)
        self.assertGreaterEqual(open(self.o + "/journal.md").read().count("exec failed, auto-retry"), 8, "more tries than a failing job has")
        t = self.told(); self.assertEqual((t.count("signed out"), t.count("login\n"), t.count("settled")), (1, 1, 0))
        self.assertEqual(self.flow("T-16")["stage"], "exec"); self.assertFalse(self.flow("T-16").get("retries"))
        os.remove(self.o + "/signed_out")
        self.assertEqual(self.wait("T-16", ("ready", "escalated")), "ready"); time.sleep(3)
        self.assertNotIn("login_note", self.flow("T-16")); self.assertIn("settled", self.told())

    def test_the_hours_of_a_usage_limit_are_not_a_stuck_task(self):
        with open(self.o + "/config.env", "a") as f:
            f.write("STUCK_MIN=60\n")
        code = "import sys; sys.argv=['x']; sys.path.insert(0, sys.argv.pop() and %r); import conveyor as c, json, time\n" \
               "said = []; c.notify = lambda i, k, t: said.append(k)\n" \
               "fl = {'id': 'T-8', 'stage': 'design', 'jobs': {'design': 'pending'}, 'since': time.time() - 4 * 3600}\n" \
               "c.watch(dict(fl)); a = len(said)\n" \
               "json.dump({'until': time.time() - 60}, open(c.LIMIT_FILE, 'w')); c.watch(dict(fl)); print('SAID', a, len(said) - a)" % (self.o + "/scripts")
        r = subprocess.run(["python3", "-c", code], env=dict(self.env, CONVEYOR_ORCH=self.o), capture_output=True, text=True, cwd=self.o)
        self.assertIn("SAID 1 0", r.stdout, r.stderr[-600:])

    def test_the_status_line_shows_how_far_the_tests_are(self):
        q = self.o + "/tasks/T-7."
        json.dump({"id": "T-7", "stage": "check", "sha": "abc1234", "jobs": {"test": "running"}, "t0": {"test": time.time() - 60}}, open(q + "flow.json", "w"))
        show = lambda: subprocess.run(["python3", self.o + "/scripts/statusline.py", "--board"], env=dict(self.env, COLUMNS="200"), capture_output=True, text=True).stdout
        self.assertNotIn("%]", show()); self.assertNotIn("suite", show())
        open(q + "test-abc1234.source.log", "w").write("... [ 40%]\n.. [100%]\n"); open(q + "test-abc1234.compiled.log", "w").close()
        self.assertIn("100% fast tests", show())
        line = "." * 72; log = q + "test-abc1234.compiled.log"
        open(log, "w").write(f"{line} [ 30%]\n{line} [ 60%]\n")
        self.assertIn("60% full suite", show()); self.assertIn("last test 0s ago", show())
        open(log, "a").write("." * 58); self.assertIn("84% full suite", show(), "the open line counts")
        os.utime(log, (time.time() - 500,) * 2); os.utime(q + "test-abc1234.source.log", (time.time() - 600,) * 2)
        self.assertIn("no test ended for 8m", show()); self.assertNotIn("last test", show())

    def test_the_status_line_shows_the_executors_own_tests(self):
        q = self.o + "/tasks/T-40."; clone = self.o + "/wt/exec-T-40"; os.makedirs(self.o + "/wt", exist_ok=True)
        self.task("T-40"); self.sh("git", "clone", "-q", self.live, clone); os.makedirs(clone + "/tests")
        json.dump({"id": "T-40", "stage": "exec", "jobs": {"exec": "running"}, "t0": {"exec": time.time() - 60}}, open(q + "flow.json", "w"))
        show = lambda: subprocess.run(["python3", self.o + "/scripts/statusline.py", "--board"], env=dict(self.env, COLUMNS="200"), capture_output=True, text=True).stdout
        self.assertIn("writes the code", show())
        prof = open(self.o + "/profiles/toy.sh").read()
        run = "printf %058d 0 | tr 0 .; until [ -e go1 ]; do sleep 0.1; done; printf '%014d [ 30%%]\\n%036d' 0 0 | tr 0 . | sed 's/3.%/30%/'; until [ -e go2 ]; do sleep 0.1; done; echo; echo last words; exit 1"
        prof = re.sub(r"(?m)^profile_quick_tests.*$", lambda _: "profile_quick_tests() { bash ./run.sh; }", prof)
        open(self.o + "/profiles/toy.sh", "w").write(prof); open(clone + "/run.sh", "w").write(run)
        p = subprocess.Popen(["bash", self.o + "/scripts/run_tests.sh", "tests/a.py"], cwd=clone, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        def until(what):
            end = time.time() + 20
            while time.time() < end and what not in show():
                time.sleep(0.2)
            self.assertIn(what, show())
        until("own tests: 58 done"); self.assertNotIn("%]", show()); self.assertNotRegex(show(), r"\[[#-]{10}\]", "no bar by the clock while the tests are counted")
        open(clone + "/go1", "w").close(); until("45% own tests"); self.assertIn("last test", show())
        os.utime(q + "quick.tests.log", (time.time() - 1,) * 2)
        open(clone + "/go2", "w").close(); out = p.communicate(timeout=20)[0]
        self.assertEqual(p.returncode, 1, out); self.assertIn("last words", out); self.assertIn("." * 58, out)
        o = show(); self.assertIn("writes the code", o); self.assertNotIn("own tests", o)

    def test_the_status_line_says_which_pass_and_why(self):
        p = self.o + "/tasks/T-7.flow.json"; now = time.time(); run = lambda j, **k: dict({"id": "T-7", "jobs": {j: "running"}, "t0": {j: now - 9}}, **k)
        show = lambda f: (json.dump(f, open(p, "w")), subprocess.run(["python3", self.o + "/scripts/statusline.py", "--board"], env=dict(self.env, COLUMNS="250"), capture_output=True, text=True).stdout)[1]
        two = [{"issue": "the answer\nis lost", "severity": "blocking"}, {"issue": "b"}]; ex = [{"job": "exec", "secs": 9}]
        self.assertNotIn("pass", show(run("design", stage="design", design_round=1)))
        o = show(run("design", stage="design", design_round=2, open_design_blocking=two)); self.assertIn("pass 2: 2 findings to fix, writes the plan", o); self.assertIn("| the answer is lost", o)
        self.assertIn("pass 3: 1 finding to check again, checks the plan", show(run("design_review", stage="design_review", design_round=3, open_design_blocking=two[:1])))
        self.assertIn("pass 2: 1 finding to fix, ", show(dict(run("x", stage="design", design_round=2, open_design_blocking=two[:1]), jobs={"design": "pending"})))
        self.assertNotIn("pass", show(run("exec", stage="exec", design_round=2, open_design_blocking=two)), "rounds of the plan are not passes of the code")
        self.assertIn("pass 2: 2 findings to fix, writes the code", show(run("exec", stage="exec", timers=ex, open_blocking=two)))
        self.assertIn("pass 2: red tests to fix, writes the code", show(run("exec", stage="exec", timers=ex, test_loops=1, open_blocking=two)))
        self.assertIn("pass 2: 2 findings to check again, reviews", show(run("final", stage="final", timers=ex * 2, open_blocking=two)))
        self.assertIn("pass 2, no test output yet", show(run("test", stage="check", timers=ex * 2)))
        for odd in (None, "x", [1], [{}]):
            self.assertIn("pass 2", show(run("design", stage="design", design_round=2, open_design_blocking=odd)))

    def test_status_line(self):
        sl = lambda *a, i="": subprocess.run(["python3", self.o + "/scripts/statusline.py", *a], env=dict(self.env, CLAUDE_CONFIG_DIR=self.t + "/cc", COLUMNS="200"),
                                             input=i, capture_output=True, text=True)
        os.makedirs(self.t + "/cc"); p = self.t + "/cc/settings.json"
        json.dump({"theme": "x", "statusLine": {"type": "command", "command": "echo mine; cat"}}, open(p, "w"))
        for _ in range(2):
            self.assertEqual(sl("--install").returncode, 0)
        s = json.load(open(p)); self.assertEqual((s["theme"], s["statusLine"]["refreshInterval"]), ("x", 5))
        self.assertEqual(sl(i="{}").stdout, "mine\n{}\n", "nothing about a belt that is off and empty")
        self.plan({"T-14": {"sleep": 300}}); self.task("T-14"); self.task("T-15"); self.cv("add", "T-14"); self.cv("add", "T-15"); self.run_belt()
        end = time.time() + 60
        while time.time() < end and not os.path.exists(self.o + "/tasks/T-14.live.json"):
            time.sleep(0.5)
        o = subprocess.run(["bash", "-c", s["statusLine"]["command"]], input="{}", env=dict(self.env, COLUMNS="200"), capture_output=True, text=True).stdout
        for x in ("mine", "tasks running", "DESIGN", "EXEC", "TEST", "REVIEW", "T-14", "T-15", "queued", "writes the code", "sonnet turn", "QUEUE", "POOLS", "exec 1/", "MODELS"):
            self.assertIn(x, o)
        self.assertNotIn("longer than", o); self.assertNotIn("WAITING FOR YOU", o)
        p14 = self.o + "/tasks/T-14.flow.json"; f = json.load(open(p14)); f["t0"]["exec"] -= 4000; json.dump(f, open(p14, "w"))
        self.assertIn("longer than the usual", sl("--board").stdout, "a stage that is late says so")
        log = self.o + "/tasks/T-14.selfgate-abc1234.tests.log"; open(log, "w").write("....\n")
        lock = open(self.o + "/tasks/T-14.testrun", "w"); fcntl.flock(lock, fcntl.LOCK_EX)
        self.assertIn("self-gate tests: no output yet", sl("--board").stdout)
        open(log, "w").write(".... [ 43%]\n"); self.assertIn("[####------] 43% self-gate tests", sl("--board").stdout)
        lock.close(); self.assertIn("self-gate: acceptance commands", sl("--board").stdout)
        open(self.o + "/tasks/T-14.selfgate-abc1234.json", "w").write("{}"); self.assertIn("writes the code", sl("--board").stdout)
        p15 = self.o + "/tasks/T-15.flow.json"; f = json.load(open(p15)); f["stage"] = "escalated"; json.dump(f, open(p15, "w"))
        open(self.o + "/tasks/T-15.escalate.txt", "w").write("which colour?\n"); open(self.o + "/tasks/T-77.md", "w").write("# T-77: x\n")
        o = sl("--board").stdout
        self.assertRegex(o, r"WAITING FOR YOU \S*T-15\S* which colour"); self.assertIn("T-77 (not on the belt)", o)
        open(self.o + "/config.env", "a").write("\nSTATUS_HEAD=own\n")
        o = sl(i=json.dumps({"workspace": {"current_dir": "/x/y"}, "model": {"display_name": "M 1"}, "rate_limits": {"five_hour": {"used_percentage": 99}}, "context_window": {"used_percentage": 47}})).stdout
        self.assertTrue(o.startswith("/x/y | 5h [#########-] 99% | M 1 | ctx [####------] 47%\n"), o); self.assertNotIn("mine", o)
        self.assertTrue(sl(i="not json").stdout.startswith("mine"), "without that JSON the earlier line stays")
        sl("--remove"); self.assertEqual(json.load(open(p))["statusLine"]["command"], "echo mine; cat")
        open(p, "w").write("{broken"); self.assertNotEqual(sl("--install").returncode, 0); self.assertEqual(open(p).read(), "{broken")


def main():
    """every test in its own process, at the same time (each has its own dirs)"""
    if sys.argv[1:2] == ["--real"]:
        return live_model("--keep" in sys.argv)
    names = sys.argv[1:] or [n for n in dir(Belt) if n.startswith("test_")]
    if len(names) == 1:
        unittest.main(argv=["x", "Belt." + names[0]], warnings="ignore")
    ps = {n: subprocess.Popen([sys.executable, __file__, n], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for n in names}
    bad = 0
    for n, p in ps.items():
        out = p.communicate()[0]; bad += p.returncode != 0
        print("ok  " if p.returncode == 0 else "FAIL", n, "" if p.returncode == 0 else "\n" + out)
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
