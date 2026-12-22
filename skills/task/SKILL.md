---
name: task
description: Put a coding task on the conveyor (task belt). Use when the user asks to run something through the conveyor or to write a task for it.
argument-hint: "[what to do]"
---

1. `belt status`. Next free id: look at `$(belt dir)/tasks/` and `tasks/retired.list`.
2. Write `$(belt dir)/tasks/T-<N>.md` from `TEMPLATE.md`:
   - Goal: the user's words, verbatim. Scope: what is out.
   - Variants: every platform, input kind and branch the change touches. This is what saves review rounds.
   - Acceptance: each line starts with a `command` that runs in the clone, exits 0, and fails without the change.
   - Risk: high for safety, auth, power, data migration. Low risk has no design stage; `- Design: yes|skip` decides it by hand.
   Read the code first, so that names and variants are real. Ask only what the code cannot answer.
3. `belt lint T-<N>`, then show the user Goal, Variants, Acceptance and Risk in a few lines.
4. `belt add T-<N>`. The daemon has to run (`belt pid`); if it does not, say so and start it when the user agrees.
5. Run `belt wait T-<N>` in the background: it ends when the task is ready or needs the user. Tell them then.

A ten-minute change is faster by hand: say so instead of adding it.
