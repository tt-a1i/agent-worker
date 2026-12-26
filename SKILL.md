---
name: agent-worker
description: >-
  Delegate investigation, design critique, code review, or implementation to a
  local coding CLI. Use when the user asks for a worker such as Codex, Claude
  Code, Qoder, Kimi, Devin, MiniMax, Pi, OpenCode, or Antigravity (agy), or when
  an independent opinion or an autonomous edit-and-test cycle would help.
---

# Agent Worker

Honor explicit delegation. Otherwise consider what a worker can add beyond
the next check you could make yourself. A completed change does not
automatically need another review.

## Write the brief

Start with the user's question or desired outcome. Add context the worker
would otherwise miss, such as a decision already made, a reliable reproduction,
or a limit on what may change. Point to accessible sources.

By default, write the brief in the user's language and ask for the report
in that language. Preserve commands, paths, and raw errors. Redact secrets.

**Could the worker disagree with you or find a better approach and still
satisfy the user?** Keep real requirements. Drop constraints that only reflect
your preferred answer, method, or report format.

Read the guidance that applies. Use it to shape the brief without copying
whole guides into the prompt.

- [Exploration and diagnosis](references/explore.md) when the direction or cause is open.
- [Review and triage](references/review.md) to weigh user harm against the lifetime cost of a fix and decide when to stop.
- [Implementation and follow-up](references/implement.md) for agreed changes, verification, and continuing a session.
- Check [backend options and recovery](references/backends.md) when comparing workers, overriding defaults, or using `--fork` or `--ephemeral`.

For independent opinions, use fresh sessions. Form your own view before
reading the other assessments when the user asks you to compare judgments.
Give reviewers the same material without earlier verdicts. Resolve
disagreements by checking the disputed evidence. Report remaining uncertainty.

## Match access to the task

- For discussion, investigation, or review without edits, use `--review`. This
  adds read-only instructions while retaining normal tool access. For enforced
  protection add `--strict-read-only` with Codex or Pi. Keep reports and run
  directories outside the checkout. If even temporary output is forbidden,
  inspect directly.
- For authorized edits, including review **and** repair, use a normal writable
  run. Allow one writer per checkout, including the host. Parallel writers
  need separate checkouts. `--fork` only branches the session.
- `--resume` and `--fork` are writable. To continue read-only work, start a
  fresh review with the same protections. Preserve access and data-sharing
  limits across retries and handoffs. A local CLI can still use a remote model.

## Run and verify

Set `runner` to this skill's `scripts/run_worker.py` and `repo` to the checkout.
Use `--doctor [backend]` if availability is uncertain. Honor requested settings.
Prefer defaults and confirm model IDs before using `-m`. Get approval before
replacing a required backend or model, changing to an unapproved provider
or account, or exceeding authorized cost or access.

```bash
python3 "$runner" codex -C "$repo" --review --strict-read-only <<'TASK'
We are deciding whether the change proposed in docs/plan.md is worth making.
What is your judgment after looking at the project?
TASK
```

Omit `-d` for a fresh run directory. Reusing one removes the old `sid` and
`result.json`. Use `-o` for a specific report path. Standard output carries progress.

Use one native background call per worker. Avoid `> /dev/null &`, which hides
startup and progress. Check the model, effort, tier, mode, and protection
shown in `[start]`. Omit `--timeout` unless requested. Wait for completion
without polling or short notification timers. Report observed milestones
and avoid guessing how much time remains.

Read the report at the printed path (normally `out.md`). Check the outcome against
the request, including the diff and test evidence for edits. Exit zero can
still mean a partial answer. On failure, check the terminal error and any
`failure.md` and `result.json`. Silence, zero steps, or a missing session ID
leave the checkout state uncertain. Confirm exit and inspect `git status --short`
before retrying or switching writers.
