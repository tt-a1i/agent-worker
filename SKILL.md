---
name: agent-worker
description: >-
  Delegate repository implementation, debugging, plan/architecture critique, or
  independent cross-model code review to local coding agents (`codex`, `claude`,
  `qoder`, `kimi`, `devin`) from any host agent (Claude Code, Codex,
  Antigravity, Cursor, etc.). Use when the user asks to delegate to
  Codex/Claude/Qoder/Kimi/Devin or when a task materially benefits from an
  autonomous edit-verify loop, parallel read-only reviews, or a fresh
  second-opinion critique of a design plan or diff.
---

# Agent Worker

## 1. Delegation, Backend Choice & Quota Discipline

- **When to delegate vs. edit directly**:
  - **Delegate** iterative edit-test-fix loops, multi-file changes/refactors, or independent plan/diff review.
  - **Edit directly in the host**—even when acting as an "orchestrator" or following up on a Worker-authored PR/branch (unless the user explicitly forbids host edits)—when target lines and fix are already clear (5–10 line tweaks, constants/thresholds/copy, small review nits, or running one known command).
- **Avoid self-delegation**: default to a *different* CLI than the current host unless the user explicitly asks for a fresh isolated worker of the same CLI (if `~/.config/agent-worker/config.json` restricts `allowed_backends`, pick from those).
- **Backend defaults & launch policy** (routine → review):
  - `codex`: `-m` omitted → Codex's built-in default model (`-e medium` routine; `-e high` for review, or pass `-m <flagship>` for hard architecture/high-stakes review). Keep `service_tier=default`—never offer/use `fast`/`ultrafast` unless the user explicitly asks.
  - `claude`: routine `sonnet` (`-e medium`); review `opus` (`-e high`).
  - `qoder`: default `DeepSeek-Flash` (`-e high`) for both routine and review tasks.
  - `kimi`: `-m` omitted → `~/.kimi-code/config.toml` `default_model` (or pass explicit `-m <alias>`).
  - `devin`: `-m` omitted → Devin's configured default (or `-m sonnet|opus|codex`); `--fork` is unsupported.
  - **Launch directly without pre-start questionnaires**: pick sensible defaults and start immediately (briefly noting the chosen worker/model in your status update). Ask upfront **only** before using unrequested high-cost configurations (e.g., `opus` on long loops or accelerated tiers). Dial routine follow-ups back to routine defaults.

## 2. Core Commands (Live Progress + Clean Context)

Resolve `<skill-dir>` to the directory containing this `SKILL.md`. Run `python3 "<skill-dir>/scripts/run_worker.py" <backend> ...` on macOS or Linux, or `py -3 "<skill-dir>/scripts/run_worker.py" <backend> ...` on Windows.

The runner streams commentary, changed files, test cues, and 40-second heartbeats. Pass `-d` to choose the output directory, or omit it in Bash or PowerShell to use a new system temp directory. The directory holds `events.jsonl`, `stderr.log`, `sid` when confirmed, and `out.md` by default.

- **Direct background process ownership**: launch each worker as its **own** native background tool call (e.g., Bash `run_in_background: true`). **Never** detach via subshell `(&)` + `while sleep` polling, and do **not** multiplex multiple concurrent workers via `&` + `wait` inside one shell script (which scrambles their live progress streams together).
- On exit `0`, read the exact report path printed in the summary. On failure, inspect the printed `stderr.log` path and the adjacent `events.jsonl`.
- If an isolated run fails with an auth, connection, or custom-provider error, retry with `--include-user-config`.

### Execute Task
```bash
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" <<'EOF'
<goal, known repro/errors/paths, scoped verification expectations, and git stopping point>
EOF
```
```powershell
py -3 "<skill-dir>/scripts/run_worker.py" codex -C $repo 'Reproduce the issue, fix it, and run the affected tests. Leave changes uncommitted.'
```
- Add `--skip-git-repo-check` only when `$repo` is outside Git; add `--ephemeral` only on `codex`/`claude`/`qoder` (never with `--resume`/`--fork`; `kimi`/`devin` reject it).

### Independent Plan / Diff Review
```bash
# Codex supports native diff review (--base / --commit / --uncommitted reject a prompt):
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" --review --base "$base"

# Plan critique (all backends) or diff review on claude/qoder/kimi/devin — use quoted <<'EOF':
python3 "<skill-dir>/scripts/run_worker.py" qoder -C "$repo" --review <<'EOF'
Read-only review. Inspect git diff <base>...HEAD (or verify the plan against the codebase) and report real bugs, regressions, and missing edge cases. Do not create or modify files, snapshots, or other artifacts.
EOF
```

### Resume / Fork
```bash
# Set $d to the previous run's output directory. Omit -d for fresh logs.
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" \
  --resume "$(cat "$d/sid")" <<'EOF'
<verified findings to fix and re-test; remind the worker to re-read files if edited externally>
EOF
# Branch an approach with `--fork "$(cat "$d/sid")"` (codex/claude/qoder/kimi).
```

## 3. High-Leverage Guardrails

- **Session reuse (`--resume` vs `--fork` vs fresh)**: `--resume` while investigation context is still lean. Once a session has stacked many rounds, **stop stacking `--resume`**—handle small follow-ups directly in the host or start fresh with a concise handoff instead of re-billing a bloated transcript.
- **Scoped verification and reporting**. Pass failing commands, key errors, relevant paths, ruled-out causes, and the stopping point (uncommitted diff, commit, or PR). Ask the worker to follow repo docs, run **fast, targeted non-interactive checks matching the change's impact**, and update affected generated artifacts or snapshots for write tasks when required. In the final response, the worker should report the **exact verification commands run, any non-obvious toolchain or environment paths, unverified areas, and out-of-scope edits**. The runner saves that response automatically. Tell the worker to avoid creating report files in `$repo`.
- **Language**: write delegated prompts in the user's conversation language and ask the worker to write its final report in that same language (keep code, symbols, file paths, commands, and raw error output verbatim).
- **Parallelism & `git worktree` discipline**:
  - **Read-only fan-out (no worktree needed)**: run concurrent reviews of the same checkout in separate native background tool calls. Because all backends run with autonomous permissions rather than an OS read-only sandbox, forbid file, snapshot, and artifact changes in review prompts (use an isolated `git worktree` when the user requires a hard write boundary).
  - **Write tasks (default to batching; split worktrees sparingly)**: never run two write workers in the same checkout concurrently (queue new feedback while a run is active; if a host wait times out, verify whether the task is still alive before acting). Prefer **batching related or small/medium edits into one worker** rather than splitting multiple `git worktree`s (which multiplies repo-reading cost, lacks `node_modules`/venv/build caches in fresh checkouts, and creates rebase/artifact conflicts). Create external `git worktree` checkouts **only** when tasks are long-running, touch orthogonal paths, and can run tests without costly environment rebuilds; rebase, rebuild shared artifacts, re-run affected checks when landing sequentially, then clean up worktrees and `$d` dirs.
