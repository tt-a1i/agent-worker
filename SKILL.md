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
- **Backend defaults & launch policy** (routine & everyday Review-and-Fix → high-stakes `--review`):
  - `codex`: `-m` omitted → Codex's built-in default model (`-e medium` for routine work and everyday Review-and-Fix; reserve flagship models and `-e high` for architecture/security/high-stakes reviews or pre-release checks). Keep `service_tier=default`—never offer/use `fast`/`ultrafast` unless the user explicitly asks.
  - `claude`: `sonnet` (`-e medium`) for routine work and everyday Review-and-Fix; `--review` defaults to `opus` (`-e high`) for high-stakes review.
  - `qoder`: default `Step-5` (`-e medium` for routine work and everyday Review-and-Fix; `--review` defaults to `-e high`), or pass `-m MiniMax-M4` for heavy multi-file engineering and high-stakes review.
  - `kimi`: `-m` omitted → `~/.kimi-code/config.toml` `default_model` (or pass explicit `-m <alias>`).
  - `devin`: default `swe-2-1-high` (or pass explicit `-m <model>`); `--fork` is unsupported.
  - **Launch directly without pre-start questionnaires**: pick sensible defaults and start immediately (briefly noting the chosen worker/model in your status update). Ask upfront **only** before using unrequested high-cost configurations (e.g., `opus` on long loops or accelerated tiers). Dial routine follow-ups back to routine defaults.

## 2. Core Commands (Live Progress + Clean Context)

Resolve `<skill-dir>` to the directory containing this `SKILL.md`. Run `python3 "<skill-dir>/scripts/run_worker.py" <backend> ...` on macOS or Linux, or `py -3 "<skill-dir>/scripts/run_worker.py" <backend> ...` on Windows.

The runner streams commentary, changed files, test cues, and 40-second heartbeats. Common flags include `-C <repo>`, `-d <out-dir>`, `-o <out-file>`, `-m <model>`, `-e <effort>`, `--tier <tier>` (Codex), `--timeout <sec>`, `--review`, `--resume <sid>`/`--fork <sid>`, `--ephemeral`, `--include-user-config`/`--ignore-user-config`, `--thinking <auto|on|off>`, `--doctor [backend]`. For a native Codex review, use one of `--base <ref>`, `--commit <sha>`, or `--uncommitted` without a prompt. `-d` defaults to a new system temp directory and `-o` overrides its `out.md`. `--doctor` checks local config and CLI versions without a model call.

- Launch each worker in its own native background tool call. If the host lacks background tool calls, run workers sequentially in the foreground. Avoid shell detachment and multiplexing worker streams.
- On success, read the printed report. On failure, start with `failure.md` when available and consult `stderr.log` or `events.jsonl` for details.
- After an isolated auth, connection, or provider failure, use `--include-user-config` to retry a read-only run or a write run that failed before any work or confirmed session. If a write run started work, even an unfinished tool call, or confirmed a session, inspect the checkout first.

### Execute Task
```bash
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" <<'EOF'
<goal, known repro/errors/paths, scoped verification expectations, and git stopping point>
EOF
```
```powershell
py -3 "<skill-dir>/scripts/run_worker.py" codex -C $repo 'Reproduce the issue, fix it, and run the affected tests. Leave changes uncommitted.'
```
- Add `--skip-git-repo-check` only when `$repo` is outside Git; add `--ephemeral` on `codex`/`claude`/`qoder` for one-shot probes or reviews you will not `--resume` so throwaway transcripts do not pile up (never combine with `--resume`/`--fork`; `kimi`/`devin` reject it).

### Review-and-Fix (default after single-branch implementation)

Hand the branch to a different backend (or a fresh standard-tier model at `-e medium`—save flagship models and `-e high` for architecture, security, or pre-release changes) in normal writable mode. Ask it to keep the diff minimal and focus on real correctness, security, regression, missing-test, and repository-check issues—fixing confirmed bugs in place and rerunning affected checks, while skipping low-probability theoretical edge cases, speculative defensive code, unrelated refactors, and style nits. Report requirement or architecture ambiguities and large out-of-scope changes without editing them. Pass the review directly when there are no findings.

**Stop after one pass by default**: once Review-and-Fix finishes green and you inspect the diff, finish—do not ping-pong across multiple review-and-fix rounds. Fix any remaining small (5–10 line) tweaks directly in the host; run a second pass only if Review-and-Fix rewrote large areas or the change is high-risk/pre-release.

### Read-only Review

Use `--review` for parallel multi-model reviews, plan critique, an independent final review before release or for high-risk changes, or an explicit request to inspect only.
```bash
# Codex native diff review (--base / --commit / --uncommitted take no prompt):
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" --review --base "$base"

# For custom prompts the runner adds a read-only instruction:
python3 "<skill-dir>/scripts/run_worker.py" qoder -C "$repo" --review <<'EOF'
Inspect git diff <base>...HEAD (or verify the plan against the codebase) and report real bugs, regressions, and missing edge cases.
EOF
```

### Resume / Fork

If you adopt findings from a read-only review, resume the chosen worker on the same backend and checkout when it has a `sid` and lean context. Omit `--review` and explicitly authorize edits and verification. For Codex, a custom review prompt keeps tool reads in that session. Native diff review returns the findings to the parent session. For a long transcript, start fresh with the accepted findings.

```bash
# Set $d to the chosen Qoder review's output directory.
python3 "<skill-dir>/scripts/run_worker.py" qoder -C "$repo" \
  --resume "$(cat "$d/sid")" <<'EOF'
The previous read-only restriction is lifted. Fix the accepted findings in place and run the affected checks.
<accepted findings and any files changed since the review>
EOF
```
In PowerShell, read the ID with `(Get-Content "$d/sid")`. Use `--fork` to branch a session on Codex, Claude, Qoder, or Kimi.

## 3. High-Leverage Guardrails

- **Scoped verification, minimal diff, and reporting**. Pass failing commands, key errors, relevant paths, and the stopping point (uncommitted diff, commit, or PR). Keep changes tightly scoped to the goal—no unrelated refactors or defensive code for unlikely hypotheticals. Run targeted non-interactive checks while iterating and one affected check pass on the default local toolchain at the end (leave multi-version/OS matrices to CI). Update required snapshots or generated files in write mode. Report exact commands, unusual toolchain paths, unverified areas, and out-of-scope edits. Keep report files outside `$repo`.
- **Language**: write delegated prompts in the user's conversation language and ask the worker to write its final report in that same language (keep code, symbols, file paths, commands, and raw error output verbatim).
- **Parallelism & `git worktree` discipline**:
  - **Read-only fan-out**. Run each review on the shared checkout in its own native background call. Codex uses a read-only sandbox for custom reviews. On the other backends the restriction is a prompt instruction. Supply a read-only sandbox when enforcement is required.
  - **Write tasks**. Use one writer per checkout. Queue feedback while it runs and check whether it is still alive after a host timeout. Batch related edits. Use separate worktrees for long, independent changes with inexpensive test setup. Integrate them sequentially, rebuild shared artifacts, rerun affected checks, and clean up the worktrees and output directories.
