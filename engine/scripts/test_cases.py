#!/usr/bin/env python3
"""Case-level verdict of a tester run (generic; the repo knowledge comes from the profile hooks).

  test_cases.py classify <ID> <stage source|compiled> <rc> <base> <clone> <task-base>
      failed cases of <base>.<stage>.log (hook profile_failed_cases) are split into
        quarantined   listed in tasks/quarantine.json (non-blocking, reported) - NOT for the entry's
                      owner_task (the task that fixes the case must see it) and not when the task's
                      diff (task-base..work tree) touches the case's test file
        flaky_passed  listed by the hook profile_flaky_cases and passed when run alone (hook
                      profile_run_case in the task clone, up to 2 tries); failing twice alone = red;
                      no flaky excuse either when the task's diff touches the test file
        baseline_red  red on the base commit too: red in BOTH of 2 runs (hook profile_run_case in a
                      clean checkout of profile_base_ref), cached per (base sha, TEST_VERSION) in
                      tasks/baseline/<sha>-<version>.json for BASELINE_TTL seconds (default 7 days)
        failed        the rest: attributed to the task
        unexplained   "!" lines of the hook, or a red rc with no case named (never excused)
        own_test_file cases whose test file the task changed (informational)
      writes <base>.<stage>.cases.json; exit 0 when nothing blocks.
      env CLASSIFY_QUARANTINE_ONLY=1: quarantine only, no reruns and no baseline; with CLASSIFY_FLAKY=1 the
      flaky reruns alone still run (scripts/run_tests.sh: a known-flaky red is judged as the tester judges it).
  test_cases.py report <ID> <sha> <src rc> <cmk rc> <base> <behind> <conflicts> <secs> <trailer> <policy>
      writes the test report <base>.json (the conveyor reads "green")."""
import fcntl, json, os, re, shutil, subprocess, sys, time

ORCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_RED_RUNS = 2                                         # red on the base only when red in this many runs
BASELINE_TTL = int(os.environ.get("BASELINE_TTL", str(7 * 86400)))


def log_of(base, stage):
    """<base>.<stage>.log"""
    p = f"{base}.{stage}.log"
    return p


def hook(i, *args, cwd=None, env=None, timeout=1800):
    """run a profile hook of the task's repo; returns (rc, stdout, stderr)"""
    script = ('source "$O/config.env"; source "$O/scripts/repo_env.sh"; load_repo "$1" >/dev/null || exit 97; '
              'shift; "$@"')
    try:
        r = subprocess.run(["bash", "-c", script, "_", i, *args], capture_output=True, text=True, cwd=cwd,
                           env=dict(os.environ, O=ORCH, **(env or {})), timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    return r.returncode, r.stdout, r.stderr


def quarantine():
    try:
        q = json.load(open(ORCH + "/tasks/quarantine.json"))
        return [e for e in q if isinstance(e, dict) and e.get("case")]
    except (OSError, ValueError):
        return []


def in_quarantine(case, q):
    return any(case == e["case"] or case.endswith("::" + e["case"]) or case.endswith("/" + e["case"]) for e in q)


def changed_files(clone, task_base):
    """files the task changed: task base against the work tree (the tester's tree is clean = HEAD), plus
    untracked files (an executor's run_tests.sh before the commit)"""
    if not task_base:
        return []
    out = []
    for a in (["diff", "--name-only", task_base], ["ls-files", "--others", "--exclude-standard"]):
        r = subprocess.run(["git", "-C", clone, *a], capture_output=True, text=True)
        if r.returncode == 0:
            out += [l.strip() for l in r.stdout.splitlines() if l.strip()]
    return out


def in_diff(case, files):
    """is the case's test file (the part before "::") one the task changed?"""
    f = case.split("::")[0]
    return "::" in case and any(d == f or d.endswith("/" + f) for d in files)


def flaky_patterns(i):
    rc, out, _ = hook(i, "profile_flaky_cases", timeout=60)
    return [l.strip() for l in out.splitlines() if l.strip()] if rc == 0 else []


def is_flaky(case, pats):
    f = case.split("::")[0]
    return any(case == p or case.endswith("::" + p) or os.path.basename(f) == p or f.endswith("/" + p) for p in pats)


ALONE_TRIES = 2


def rerun_alone(i, cases, clone, logf):
    """cases that pass when run alone in the task clone (up to ALONE_TRIES runs each; one suite run may
    report several cases through "CASE-RESULT" lines). A case that cannot run alone stays red."""
    passed, tries = [], {c: 0 for c in cases}
    while True:
        todo = [c for c in cases if c not in passed and tries[c] < ALONE_TRIES]
        if not todo:
            return passed
        seen = {}   # results of this round of runs
        for c in todo:
            if c in seen:
                res = seen[c]
            else:
                t0 = time.time()
                rc, out, err = hook(i, "profile_run_case", c, cwd=clone, env={"CLONE": clone})
                res = {0: "green", 1: "red"}.get(rc, "unknown")
                logf.write(f"== alone try {tries[c] + 1} {c}: rc {rc} -> {res} ({int(time.time() - t0)} s)\n"
                           f"{(out + err)[-4000:]}\n")
                for m in re.finditer(r"^CASE-RESULT (green|red) (.+)$", out, re.M):
                    seen.setdefault(m.group(2), m.group(1))
                if res == "unknown":
                    tries[c] = ALONE_TRIES   # cannot run alone: no flaky excuse
                    continue
            tries[c] += 1
            if res == "green":
                passed.append(c)


def baseline(i, cases, clone, task_base, logf):
    """{case: red|green|unknown} on the base commit; runs only the cases missing in the cache"""
    rc, out, _ = hook(i, "profile_base_ref", task_base, timeout=60)
    ref = out.strip().splitlines()[-1] if rc == 0 and out.strip() else ""
    sha = subprocess.run(["git", "-C", clone, "rev-parse", "--verify", "-q", ref + "^{commit}"],
                         capture_output=True, text=True).stdout.strip() if ref else ""
    if not re.match(r"^[0-9a-f]{40}$", sha):
        logf.write(f"baseline: no base commit ({task_base!r} -> {ref!r})\n")
        return "", {}
    d = ORCH + "/tasks/baseline"
    os.makedirs(d, exist_ok=True)
    ver = re.sub(r"[^0-9a-f]", "", os.environ.get("TEST_VERSION", ""))[:16]
    key = f"{sha}-{ver}" if ver else sha   # a new tester/profile/quarantine/image = a new baseline
    path = f"{d}/{key}.json"
    with open(f"{d}/{key}.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)   # testers run in parallel: one baseline run per sha at a time
        try:
            cache = json.load(open(path))
        except (OSError, ValueError):
            cache = {}
        now = time.time()
        cache = {c: e for c, e in cache.items() if isinstance(e, dict) and now - e.get("ts", 0) < BASELINE_TTL}
        todo = [c for c in cases if c not in cache]
        if todo:
            src = f"{d}/src-{sha[:12]}-{os.getpid()}"
            try:   # a git checkout (suites may ask git for the top level); --shared: reads the clone's objects only
                a = subprocess.run(f'git clone -q --shared --no-checkout "{clone}" "{src}" && '
                                   f'git -C "{src}" checkout -q --detach {sha}', shell=True, capture_output=True, text=True)
                if a.returncode != 0:
                    logf.write(f"baseline: export of {sha} failed: {a.stderr[-500:]}\n")
                    return sha, {c: cache[c]["result"] for c in cases if c in cache}
                runs = {}   # case -> results of this pass ("CASE-RESULT" lines of one suite run count for others)

                def decided(c):
                    r = runs.get(c, [])
                    if "green" in r:
                        return "green"
                    if "unknown" in r:
                        return "unknown"
                    return "red" if r.count("red") >= BASE_RED_RUNS else None

                def store(c):
                    cache[c] = {"result": decided(c), "runs": runs[c], "ts": time.time(),
                                "at": time.strftime("%Y-%m-%d %H:%M"), "task": i}
                    json.dump(cache, open(path + ".tmp", "w"), indent=1, ensure_ascii=False)
                    os.replace(path + ".tmp", path)

                for c in todo:
                    while c not in cache:   # one red run on a loaded host is not "red on the base"
                        if decided(c):
                            store(c)
                            break
                        t0 = time.time()
                        rc, out, err = hook(i, "profile_run_case", c, cwd=src, env={"CLONE": clone})
                        res = {0: "green", 1: "red"}.get(rc, "unknown")
                        logf.write(f"== baseline {sha[:12]} {c} run {len(runs.get(c, [])) + 1}: rc {rc} -> {res} "
                                   f"({int(time.time() - t0)} s)\n{(out + err)[-4000:]}\n")
                        runs.setdefault(c, []).append(res)
                        for m in re.finditer(r"^CASE-RESULT (green|red) (.+)$", out, re.M):
                            if m.group(2) != c and m.group(2) not in cache:
                                runs.setdefault(m.group(2), []).append(m.group(1))
                for c in list(runs):   # cases decided on the side (other cases of the same suite runs)
                    if c not in cache and decided(c):
                        store(c)
            finally:
                shutil.rmtree(src, ignore_errors=True)
        return sha, {c: cache[c]["result"] for c in cases if c in cache}


def classify(i, stage, rc, base, clone, task_base):
    rc = int(rc)
    qonly = os.environ.get("CLASSIFY_QUARANTINE_ONLY") == "1"
    res = {"rc": rc, "failed": [], "unexplained": [], "baseline_red": [], "quarantined": [], "flaky_passed": [],
           "baseline_base": "", "own_test_file": []}
    if rc != 0:
        hrc, out, _ = hook(i, "profile_failed_cases", stage, log_of(base, stage), timeout=300)
        lines = list(dict.fromkeys(l.strip() for l in out.splitlines() if l.strip())) if hrc == 0 else []
        if hrc != 0:
            res["unexplained"].append(f"profile_failed_cases failed (rc {hrc})")
        cases = [l for l in lines if not l.startswith("!")]
        res["unexplained"] += [l[1:] for l in lines if l.startswith("!")]
        if not cases and not res["unexplained"]:
            res["unexplained"].append(f"rc {rc} and the log names no failed case")
        q = [e for e in quarantine() if e.get("owner_task") != i]   # the owner fixes the case: it must see it
        own = changed_files(clone, task_base) if cases else []
        res["own_test_file"] = [c for c in cases if in_diff(c, own)]
        res["quarantined"] = [c for c in cases if in_quarantine(c, q) and c not in res["own_test_file"]]
        rest = [c for c in cases if c not in res["quarantined"]]
        flaky_ok = not qonly or os.environ.get("CLASSIFY_FLAKY") == "1"
        if rest and not res["unexplained"] and flaky_ok:   # an unexplained failure keeps the run red: no rerun/baseline cost
            # a listed flake, or any case in a test file the change does not touch: the task did not edit that
            # test, so a pass alone (ALONE_TRIES) is a timing flake, not a defect for the executor
            listed = [c for c in rest if c not in res["own_test_file"]]
            if listed:
                with open(base + ".rerun.log", "a") as logf:
                    res["flaky_passed"] = rerun_alone(i, listed, clone, logf)
                rest = [c for c in rest if c not in res["flaky_passed"]]
        if rest and not res["unexplained"] and not qonly:
            with open(base + ".baseline.log", "a") as logf:
                res["baseline_base"], br = baseline(i, rest, clone, task_base, logf)
            res["baseline_red"] = [c for c in rest if br.get(c) == "red"]
        res["failed"] = [c for c in rest if c not in res["baseline_red"]]
    json.dump(res, open(f"{base}.{stage}.cases.json", "w"), indent=1, ensure_ascii=False)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if rc == 0 or not (res["failed"] or res["unexplained"]) else 1


def report(i, sha, src, cmk, base, behind, conflicts, secs, trailer, policy):
    src, cmk = int(src), int(cmk)

    def stage(name, rc):
        try:
            c = json.load(open(f"{base}.{name}.cases.json"))
        except (OSError, ValueError):
            c = None
        if c is None or c.get("rc") != rc:
            c = {"rc": rc, "failed": [], "unexplained": [] if rc <= 0 else [f"rc {rc}, not classified"],
                 "baseline_red": [], "quarantined": [], "flaky_passed": [], "baseline_base": ""}
        ok = rc == 0 or (rc > 0 and not c["failed"] and not c["unexplained"])
        out = {"rc": rc, "failed": c["failed"], "unexplained": c["unexplained"]}
        if rc > 0 and c["unexplained"]:
            try:
                out["tail"] = open(log_of(base, name), errors="replace").read().splitlines()[-15:]
            except OSError:
                out["tail"] = []
        return ok, out, c

    s_ok, s_out, s_c = stage("source", src)
    c_ok, c_out, c_c = stage("compiled", cmk)
    trailer_bad = policy == "forbid" and trailer == "1" or policy == "require" and trailer != "1"
    rep = {
        "type": "test_report", "task": i, "commit": sha,
        "green": s_ok and c_ok and not trailer_bad,
        "trailer_found": trailer == "1", "trailer_policy": policy,
        "stopped_early": cmk == -1, "seconds": int(secs),
        "source": s_out, "compiled": c_out,
        "baseline_red": s_c["baseline_red"] + c_c["baseline_red"],
        "quarantined": s_c["quarantined"] + c_c["quarantined"],
        "baseline_base": s_c["baseline_base"] or c_c["baseline_base"],
        "flaky_passed_alone": s_c.get("flaky_passed", []) + c_c.get("flaky_passed", []),
        "repo": os.environ.get("REPO_NAME", ""), "behind_main": int(behind), "rebase_conflicts": conflicts.split(),
        "tree": os.environ.get("TEST_TREE", ""), "test_version": os.environ.get("TEST_VERSION", ""),
        "full": os.environ.get("TEST_FULL_RUN", "1") == "1",
        "shards_run": os.environ.get("TEST_SHARDS_RUN", "").split(),
        "compiled_skipped": os.environ.get("TEST_COMPILED_SKIPPED", "0") == "1",
    }
    try:
        rep["stage_seconds"] = json.loads(os.environ.get("TEST_STAGE_SECONDS") or "{}")
    except ValueError:
        pass
    json.dump(rep, open(base + ".json.tmp", "w"), indent=1, ensure_ascii=False)
    os.replace(base + ".json.tmp", base + ".json")
    print(json.dumps(rep, ensure_ascii=False))
    return 0 if rep["green"] else 1


if __name__ == "__main__":
    cmd, a = sys.argv[1], sys.argv[2:]
    sys.exit(classify(*a) if cmd == "classify" else report(*a))
