# Conveyor

A Claude Code plugin that takes a task through design, code, tests and one review. Only an approved commit with a green full
test run reaches the live repo, and only on your command.

    wait -> design -> design review -> code -> tests -> review -> ready -> /conveyor:land

## Install

    claude plugin marketplace add freidkin-michael/claude-conveyor
    claude plugin install conveyor@freidkin

Update: `claude plugin marketplace update freidkin`, then `claude plugin update conveyor@freidkin`, then `belt update` for the
belt itself.

## Skills

| Command | What it does |
|---|---|
| `/conveyor:setup` | create a belt for a repo, or update it |
| `/conveyor:task <what to do>` | write the task file and put it on the belt |
| `/conveyor:status` | what is going on, why it stopped, what to decide |
| `/conveyor:land <ID>` | land a ready task; only you can run it |

The `belt` command does the work inside (`belt help`).

## Unattended

- `belt start` installs a user service: the belt comes back after a crash, a hang and a reboot. `belt stop` removes it.
- The status line shows a row per stage with the task at work (while tests run: how many are done and when the last one ended; red after 3 minutes without one), then what waits for you, the queue, the pools and the models. Your own line stays above it (`STATUS_HEAD=own` in config.env: folder, usage limits, model and context instead). The same in a
  terminal: `belt board`. The percentage comes from the usual time of the stages, so it is an estimate.
- A role that goes silent is stopped and started again (`ROLE_STALL`); its work is kept.
- The belt gets out of technical dead ends by itself: a retry, or a fresh session on the strong model (`AUTO_RECOVER`).
- Signed out of Claude: it tells you once and goes on by itself after you sign in; no try is spent.
- When it needs a decision it runs `NOTIFY_CMD`, and reminds you every `NOTIFY_REPEAT_H` hours. `NOTIFY_SETTLED=1`: it also says when a message is settled, to take it back.
- `TASK_BUDGET_USD` caps the price of one task; `belt cost` shows what was spent.

## Models and cost

`models.conf` holds the model and the effort of every role. Roles start without your memory, plugins and connectors.
To compare models yourself: `python3 engine/tests/bench.py review opus:low sonnet:medium` (it costs tokens).

## Layout

- `engine/` is the core: scripts, roles, a profile template, end-to-end tests. `belt setup` copies it into the belt's dir.
- The belt's dir is separate: `config.env`, `models.conf`, `profiles/`, `tasks/`. A plugin update leaves those alone.
- Facts about a repo (tests, landing, closed dirs, invariants) live only in `profiles/`; the plugin has none.

Check after a change: `python3 engine/tests/test_belt.py` and `claude plugin validate --strict .`.
New release: raise `version` in `.claude-plugin/plugin.json`, or the update will not arrive.

MIT license. Needs `claude`, `git`, `python3`, `bash`, `flock`, Linux.

**Limitation:** the limits of the roles are Claude Code permissions, not a sandbox. Tests written by the executor run as your
user.
