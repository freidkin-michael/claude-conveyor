"""usage: limited.py <seconds> <INT|TERM> <seconds until KILL> <bash command string>     (called by capped.sh)
Runs the command in a process group of its own and ends the whole group at the time limit: the signal first, so that a test
runner can say where it stood, KILL later. Exit: the command's own (128+n for a signal), 124 when the limit was reached, 137 when it took KILL.
Not `timeout`: one of its versions sends KILL right after INT."""
import os
import signal
import subprocess
import sys

secs, name, kill_s, cmd = float(sys.argv[1]), sys.argv[2], float(sys.argv[3]), sys.argv[4]
if os.getpid() != os.getpgrp():
    os.setpgrp()
stop = []


def on(s, _frame):
    """a signal from outside goes on to the whole group once; ours come back here too and end nothing"""
    if not stop:
        stop.append(s)
        os.killpg(0, s)


def default():
    signal.signal(signal.SIGINT, signal.SIG_DFL)     # a background job of a shell would hand down "ignored"


for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(s, on)
p = subprocess.Popen(["bash", "-c", cmd], preexec_fn=default)
try:
    rc = p.wait(secs)
    sys.exit(128 - rc if rc < 0 else rc)
except subprocess.TimeoutExpired:
    stop.append(0)
print(flush=True)
os.killpg(0, getattr(signal, "SIG" + name))
try:
    p.wait(kill_s)
    os.killpg(0, signal.SIGTERM)     # what the command left behind
except subprocess.TimeoutExpired:
    print("!!! conveyor: it did not end by itself: killed", flush=True)
    os.killpg(0, signal.SIGKILL)     # this program too: the shell sees 137
sys.exit(124)
