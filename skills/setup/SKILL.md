---
name: setup
description: Set up or update a conveyor (task belt) for a repo. Use when the user asks to install, create, connect or update the conveyor.
---

The plugin puts `belt` on the PATH of the Bash tool. Run `belt version` first: a dir may already exist.

**New**
1. `belt setup <dir> <live repo> [name]`. The dir is separate from the repo. Ask for it only if the user gave no hint.
2. Fill `profiles/<name>.sh`: read the repo's own Makefile, CI and README for the fast and the full test command, and run both
   once in a throwaway clone. Tests must not touch live data or devices: set the environment that keeps them on fixtures.
3. Fill `profiles/<name>/`: `DENY_PATHS` in `conveyor.env` (every dir with secrets or private data), `invariants.md`,
   `roles/common.md` (style and forbidden things of this repo).
4. `belt use <dir>`, then `belt test` (a stub model, about 20 seconds).
5. Ask how they want to be told when a task needs them (`NOTIFY_CMD` in `config.env`: any shell command, in single quotes) and
   try it once.
6. Tell the user what you filled in and what you guessed. Do not start the daemon unless they ask: `belt start` installs a user service (`belt stop` removes it) and adds the belt
   to the status line, under the one they have.

**Update**: `belt stop`, `belt update`, `belt test`. Config, profiles and tasks stay as they are.

Tell the user once: role limits are Claude Code permissions, not a sandbox. Tests written by the executor run as this user.
