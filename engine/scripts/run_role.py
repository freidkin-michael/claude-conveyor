#!/usr/bin/env python3
"""run_role.py <ID> <role> <model> <effort> <limit s> -- <claude command...>   (stdin = the message)
Runs one role with `--output-format stream-json`, prints its result object (the JSON of `--output-format json`) and
  - keeps tasks/<ID>.live.json up to date: turns and the last action, for the status line;
  - ends a role that went silent: no output for ROLE_STALL s (ROLE_STALL_TOOL while a tool runs), or over the limit: exit 124,
    which the conveyor retries with the work kept;
  - adds the cost of the call to tasks/costs.jsonl."""
import json, os, re, select, signal, subprocess, sys, time

ORCH = os.environ.get("ORCH_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def clean(s, n=60):
    """printable text only: file names and commands come from the repo, the status line prints them to a terminal"""
    return "".join(c if c.isprintable() else " " for c in str(s))[:n].strip()


def action(tool, x):
    x = x if isinstance(x, dict) else {}
    if x.get("file_path"):
        return f"{tool} {clean('/'.join(str(x['file_path']).split('/')[-2:]))}"
    c = re.sub(r"\S*/(\w[\w.-]*)", r"\1", str(x.get("command") or x.get("pattern") or ""))
    return f"{tool} {clean(c)}".strip()


def main():
    i, role, model, effort, limit = sys.argv[1:6]
    cmd = sys.argv[7:]
    limit, quiet, quiet_tool = int(limit), int(os.environ.get("ROLE_STALL") or 900), int(os.environ.get("ROLE_STALL_TOOL") or 2700)
    live_p = f"{ORCH}/tasks/{i}.live.json"
    live = {"role": role, "model": model, "effort": effort, "t0": time.time(), "turns": 0, "last": "", "at": time.time()}

    def show(**k):
        live.update(k, at=time.time())
        tmp = f"{live_p}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(live, f)
        os.replace(tmp, live_p)

    p = subprocess.Popen(cmd, stdin=sys.stdin, stdout=subprocess.PIPE, start_new_session=True)

    def kill(sig=signal.SIGTERM):
        try:
            os.killpg(p.pid, sig)
        except OSError:
            pass

    def stop(*_):
        kill()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            kill(signal.SIGKILL)
        sys.exit(143)
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    show()
    fd = p.stdout.fileno(); buf = b""; raw = []; result = None; tools = set(); last = time.time(); why = ""; seen = set()
    while True:
        now = time.time(); q = quiet_tool if tools else quiet
        if now - live["t0"] > limit:
            why = f"over the limit of {limit} s"
        elif now - last > q:
            why = f"silent for {q} s ({'in a tool: ' + live['last'] if tools else 'no reply from the model'})"
        if why:
            break
        if not select.select([fd], [], [], min(5, max(0.1, q / 10)))[0]:
            if p.poll() is not None:   # it ended, a child it left behind still holds the pipe
                break
            continue
        b = os.read(fd, 1 << 16)
        if not b:
            break
        last = time.time(); buf += b
        *lines, buf = buf.split(b"\n")
        for l in lines:
            try:
                e = json.loads(l)
            except ValueError:
                raw.append(l); continue
            t = e.get("type") if isinstance(e, dict) else None
            if t == "result" or (t is None and isinstance(e, dict) and "result" in e):
                result = e
            elif t in ("assistant", "user"):
                m = e.get("message") or {}
                for c in m.get("content") if isinstance(m.get("content"), list) else []:
                    if c.get("type") == "tool_use":
                        tools.add(c.get("id")); live["last"] = action(c.get("name", ""), c.get("input"))
                    elif c.get("type") == "tool_result":
                        tools.discard(c.get("tool_use_id"))
                if t == "assistant" and m.get("id") not in seen:
                    seen.add(m.get("id")); live["turns"] += 1
                show()
    if why:
        kill()
        try:
            p.wait(30)
        except subprocess.TimeoutExpired:
            pass
        print(f"role stopped: {why}", file=sys.stderr)
        rc = 124
    else:
        rc = p.wait()
    kill(signal.SIGKILL)   # nothing the role started outlives it
    r = result or {}
    u = r.get("usage") or {}
    with open(f"{ORCH}/tasks/costs.jsonl", "a") as f:   # one short line: an append is atomic
        f.write(json.dumps({"at": int(time.time()), "id": i, "role": role, "model": model, "effort": effort,
                            "usd": round(r.get("total_cost_usd") or 0, 4), "in": u.get("input_tokens") or 0,
                            "cache_write": u.get("cache_creation_input_tokens") or 0, "cache_read": u.get("cache_read_input_tokens") or 0,
                            "out": u.get("output_tokens") or 0, "turns": r.get("num_turns") or live["turns"],
                            "secs": int(time.time() - live["t0"]), "rc": rc}) + "\n")
    show(done=True, rc=rc)
    if result is not None:
        print(json.dumps(result))
    else:
        sys.stdout.flush(); sys.stdout.buffer.write(b"\n".join(raw + [buf]))
    sys.exit(rc)


if __name__ == "__main__":
    main()
