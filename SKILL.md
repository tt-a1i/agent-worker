---
name: agent-worker
description: >-
  Delegate repository implementation, debugging, plan/architecture critique, or
  independent cross-model code review to local coding agents (`codex`, `claude`,
  `qoder`, `codebuddy`, `kimi`, `devin`, `minimax`, `pi`, `opencode`) from any host
  agent (Claude Code, Codex, Antigravity, Cursor, etc.). Use when the user asks
  to delegate to Codex, Claude, Qoder, CodeBuddy, WorkBuddy, Kimi, Devin, MiniMax,
  Pi or OpenCode, or when a task materially benefits from an autonomous
  edit-verify loop, parallel read-only reviews, or a fresh
  second-opinion critique of a design plan or diff.
---

# Agent Worker

## Operating Rules

1. Omit `--timeout` by default. Set it only for an explicit hard deadline.
2. Give each worker its own native background call. Never detach or poll with shell loops. Run sequentially in the foreground if needed.
3. Allow one writer per checkout. Queue edits until the previous writer has stopped.
4. For strict reviews use `--strict-read-only`. Codex enforces a filesystem sandbox, Pi limits tools, and all other backends rely on prompts.
5. On exit 0 read the report at the printed path. On failure read `failure.md` first if present. Treat any report as partial.
6. Inspect the diff and verification evidence before reporting completion.

## Choose a worker

Delegate when an edit-test loop, independent review or plan critique will resolve uncertainty. Make straightforward edits directly when allowed. Prefer a different CLI from the host, respect `allowed_backends`, and use the user's language for the prompt and final report. Ask before using unrequested expensive settings.

| Backend | Normal run | `--review` |
|---|---|---|
| Codex | CLI default, medium | CLI default, high |
| Claude | opus, medium | opus, high |
| Qoder | Step-5, medium | Step-5, high |
| CodeBuddy | CLI default, medium | CLI default, high |
| MiniMax | mcode default, medium | mcode default, high |
| Devin | swe-2-1-high | same |
| Kimi, Pi, OpenCode | local defaults | same |

Use `codebuddy` for Tencent's CodeBuddy Code / WorkBuddy CLI (npm `@tencent-ai/codebuddy-code`, verified with v2.191.1). Reviews rely on the prompt alone.

Use `-m` for a model override. Check [backend options and session support](references/backends.md) before overriding effort, isolation, tiers or storage, or troubleshooting Windows shims. Run `--doctor [backend]` to check local configuration and CLI versions without a model call.

## Execute

Set `runner` to the absolute path of `scripts/run_worker.py` under this skill and `repo` to the checkout. State the goal, evidence, boundaries and expected verification. Let the worker choose the investigation steps.

```bash
python3 "$runner" codex -C "$repo" <<'TASK'
Fix old tags reappearing after the second save. Reproduce with pytest tests/test_tags.py -k save_twice. Preserve the legacy format. Report the commands and results.
TASK
```

```powershell
py -3 $runner codex -C $repo 'Fix old tags reappearing after saving twice. Preserve the legacy format and report verification.'
```

Write mode permits edits. The default prompt asks workers to avoid commits, pushes, credential access, unrequested installs and in-repo reports unless explicitly authorized. Use a sandbox for enforced limits.

Startup prints the run directory. Omit `-d` for a fresh temp directory or choose a new external directory per run. `-o` overrides `out.md`. Single-line `[hb]` updates back off from 40 to 80 to 120 seconds during silence and reset on progress. Silence alone does not imply a hang. After a host timeout, check whether the worker is still running before starting another.

## Review-and-Fix

For one branch with remaining risk, run one fresh writable pass, preferably with a different backend.

```bash
python3 "$runner" claude -C "$repo" 'Review the branch against main for regressions. Fix confirmed defects and add missing regression tests with minimal changes. Run affected checks and report commands, results and unresolved questions. Skip style-only edits.'
```

Stop after a clean pass. Check `git status --short`, `git diff HEAD` and untracked files, or `git diff <base>..HEAD` for committed changes. Rerun affected checks if evidence is missing or you edit further.

## Read-only Review & Resume/Fork

Use `--review` for independent reviews or plan critique. Keep `-d` and `-o` outside the checkout. Strict mode requires Codex or Pi plus a review. For Codex native diff review choose one of `--base`, `--commit` or `--uncommitted` and supply no prompt. Custom review preserves tool reads in the session. Native review returns findings to the parent.

```bash
python3 "$runner" codex -C "$repo" --strict-read-only --base "$base"
python3 "$runner" codex -C "$repo" --review --strict-read-only 'Check the migration plan against the schema.'
```

Choose one of `--review`, `--resume` or `--fork`. Both continuation modes allow writes. Reuse a short session on the same backend and checkout only when the previous run directory `$d` contains a confirmed `sid`. Fork to explore an alternative, except on Devin and MiniMax. For a one-shot review use `--ephemeral` where supported, never with resume or fork.

```bash
python3 "$runner" codex -C "$repo" --resume "$(cat "$d/sid")" 'Lift the review restriction. Fix the accepted migration issue and rerun affected checks.'
```

After a long run or timeout, inspect the checkout and last output, then start a fresh session with a concise handoff and omit `--timeout`. Check `result.json` for status and session confirmation. Consult `stderr.log` and `events.jsonl` only as needed. See [recovery and configuration](references/backends.md#recovery-and-configuration) before retrying.
