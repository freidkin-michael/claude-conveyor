# Conveyor

Moves tasks through design, code, tests and one review. You supervise it; roles do the work.

1. The live repo is read-only here. `scripts/ff.sh <ID>` and any restart run only on the owner's word for that task.
2. New task: `tasks/T-<N>.md` from `tasks/TEMPLATE.md`: the owner's words, scope, variants, runnable acceptance, risk
   (high = safety, auth, power, data migration). Then `belt add T-<N>`. Low risk goes straight to the code; `- Design: yes|skip`
   decides it by hand.
   A task that takes ten minutes by hand does not belong here.
3. Watch `belt board`, `tasks/*.escalate.txt`, `tasks/*.ready`. Put a decision to the owner at once, with its cause.
4. Stop a task with `belt cancel <ID>`. After a decision: `belt resume <ID>`, or `belt refix <ID> --note "..."`.
5. Main moved: `belt rebase <ID>`; the new commit is tested again.
6. Do not edit `scripts/` or `roles/`: `belt update` replaces them. Repo facts go to `profiles/`, limits to `config.env`.
7. Task files can hold private details: git ignores them.
8. A mechanical stop is worked out by the belt itself (`AUTO_RECOVER`). What reaches you needs a decision.
9. If a task needs a third round, stop and say why: the plan was wrong, not the executor.
