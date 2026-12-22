---
name: land
description: Fast-forward the live repo to the approved commit of a ready conveyor task.
argument-hint: "<ID>"
disable-model-invocation: true
---

The user typed this for task `$ARGUMENTS`: it is their word for this one task.

1. `belt landable $ARGUMENTS`. Refused: give the reason and stop.
2. Show the commit (`git show --stat`), the review nits still open and the tests that ran.
3. `belt land $ARGUMENTS`. "main moved": `belt rebase $ARGUMENTS`, and tell the user it is being tested again. Do not land it by hand.
4. Check the live repo's HEAD. No restart, push or deploy: name what is still needed and let the user decide.
