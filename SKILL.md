---
name: agent-worker
description: >-
  Delegate repository implementation, debugging, plan/architecture critique, or
  independent cross-model code review to local coding agents (`codex`, `claude`,
  `qoder`, `kimi`, `devin`, `minimax`, `pi`, `opencode`) from any host agent (Claude Code, Codex,
  Antigravity, Cursor, etc.). Use when the user asks to delegate to
  Codex/Claude/Qoder/Kimi/Devin/MiniMax/Pi/OpenCode or when a task materially benefits from an
  autonomous edit-verify loop, parallel read-only reviews, or a fresh
  second-opinion critique of a design plan or diff.
---

# Agent Worker

## Operating Rules

1. Omit `--timeout` by default. Set it only for an explicit hard deadline.
2. Give each worker its own native background call. Never detach or poll with shell loops. Run sequentially in the foreground if needed.
3. Allow one writer per checkout. Queue edits until the previous writer has stopped.
4. Do not pass `--review` or `--strict-read-only` by default. For open-ended research, brainstorming, investigations, triage, and plan/code reviews, run normally (with `-e high` when deeper reasoning helps) and state the read-only boundary in the prompt (e.g., do not edit repo files; read-only queries only on live systems). Reserve `--review --strict-read-only` only for rare cases that explicitly require OS/tool-level write isolation.
5. On exit 0 read the report at the printed path. On failure read `failure.md` first if present. Treat any report as partial.
6. Inspect the diff and verification evidence before reporting completion.

## Choose a worker

Delegate when an edit-test loop, independent review or plan critique will resolve uncertainty. Make straightforward edits directly when allowed. Prefer a different CLI from the host, respect `allowed_backends`, and use the user's language for the prompt and final report. Ask before using unrequested expensive settings.

| Backend | Default run | Deeper review / triage |
|---|---|---|
| Codex | CLI default, medium | add `-e high` |
| Claude | opus, medium | add `-e high` |
| Qoder | DeepSeek-Flash, medium | add `-e high` |
| MiniMax | mcode default, medium | add `-e high` |
| Devin | swe-2-1-high | same |
| Kimi, Pi, OpenCode | local defaults | same |

Use `-m` for a model override. Check [backend options and session support](references/backends.md) before overriding effort, isolation, tiers or storage, or troubleshooting Windows shims. Run `--doctor [backend]` to check local configuration and CLI versions without a model call.

## Execute

Set `runner` to the absolute path of `scripts/run_worker.py` under this skill and `repo` to the checkout.

**High-freedom briefing & capability parity:**
- State the goal, objective facts/evidence, hard boundaries (point to `AGENTS.md` instead of pasting boilerplate), and expected verification—then let the worker choose how to investigate or implement.
- Give the worker firsthand access parity: when live logs, read-only APIs, DB queries, or SSH hosts help, share the **access pointers** (log paths, SSH aliases, read-only endpoints/CLIs, time windows/IDs—never raw secrets) and pass `--include-user-config` if local MCPs or CLI configs are needed.
- For open-ended research, brainstorming, problem investigation, or independent second-opinion reviews, keep the first pass **unbiased and fact-first**: share context, goals, and objective facts without steering the worker toward the host's own hypotheses, suspect file lists, or preferred solution. If the user explicitly wants to bounce around or stress-test a specific idea, present it clearly as an open hypothesis to challenge and invite alternative directions. Compare independent conclusions afterward and probe divergences in a follow-up pass.
- Preserve context continuity: when a strong worker has already diagnosed a complex issue, prefer `--resume` on that same session rather than handing implementation down to a weaker backend.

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

## Read-only Tasks & Resume/Fork

For open-ended research, brainstorming, investigations, plan critique, or code reviews, run normally without `--review` (add `-e high` when needed) and state the read-only constraint directly in the prompt—workers keep full read/network/CLI access and respect the no-edit boundary cleanly. Keep `-d` and `-o` outside the checkout.

```bash
python3 "$runner" codex -C "$repo" -e high 'Read-only investigation: do not modify repo files and only run read-only queries on live systems. Investigate why login_required triggered at 00:47 (logs on hz-mac-1: /var/log/browser-worker.log).'
```

Continue a short session on the same backend and checkout with `--resume` (or `--fork`, except on Devin and MiniMax) only when the previous run directory `$d` contains a confirmed `sid`. For a one-shot run without saving a session, use `--ephemeral` where supported (never with `--resume` or `--fork`).

```bash
python3 "$runner" codex -C "$repo" --resume "$(cat "$d/sid")" 'Now fix the confirmed issue and rerun affected checks.'
```

*Optional strict isolation:* only if a task explicitly requires OS/tool-level write blocking or Codex native diff targets (`--base`/`--commit`/`--uncommitted` with no prompt), pass `--review --strict-read-only` (Codex uses a read-only, network-restricted sandbox; Pi strips shell/MCP/network tools; incompatible with `--resume`/`--fork`).

After a long run or timeout, inspect the checkout and last output, then start a fresh session with a concise handoff and omit `--timeout`. Check `result.json` for status and session confirmation. Consult `stderr.log` and `events.jsonl` only as needed. See [recovery and configuration](references/backends.md#recovery-and-configuration) before retrying.
