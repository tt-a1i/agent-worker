# Implementation and follow-up

Describe the user-visible outcome and how to tell it works. Preserve chosen
designs, compatibility requirements, and real ownership boundaries. Where
choices remain open, let the worker choose files, algorithms, and tests.

> A deleted tag reappears on the second save. Fix that while keeping older
> projects readable. The reproduction is in tests/test_tags.py. Show how
> you verified the behavior. Keep the changes local.

When a prior report exists, link to it and say what was accepted. A worker
can flag adjacent discoveries without taking them on. Bring decisions that
would expand scope back to the host.

## Continuing work

For a follow-up on the worker's own change, prefer its confirmed implementation
session on the same checkout. Check that the previous writer exited. Pass the
new evidence and anything that changed since the last run. Start fresh when
the context is stale or an independent judgment matters.

```bash
python3 "$runner" codex -C "$repo" --resume "$(cat "$d/sid")" <<'TASK'
The tag still returns on the second save when an older project is reopened.
Fix that case and verify both old and new projects.
TASK
```

Here `d` is the previous run directory. Use the same backend and repeat
requested non-default model, effort, and tier settings. For a bounded Codex
follow-up, the normal medium effort is usually enough.

A review session ID grants no write access. If edits are now authorized
and a reusable session is confirmed, state exactly which previous read-only
restriction is lifted and which changes are approved. A native Codex review
may return a parent session ID. Supply the accepted findings explicitly.

## Verify the result

Compare the checkout before and after, including staged changes and new
files. Preserve unrelated work. Check that the reported tests cover the
original failure and relevant regressions. A worker may have stopped for
a decision. Distinguish what was demonstrated from what remains unverified.
Commit, push, or publish only when authorized.
