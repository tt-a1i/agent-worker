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

## 1. Delegation & Backend Defaults

- **Delegate vs. edit directly**: judge by remaining uncertainty, risk, and iteration cost—not raw line count.
  - **Delegate** iterative edit-test-fix loops, multi-file refactors, or a second pair of eyes when real uncertainty or risk remains (even a 1-line permission change can warrant review, while a mechanical 10-file rename may not).
  - **Edit directly in the host** (unless the user forbids host edits) when target lines and fix are clear—small tweaks, copy/constants, review nits, or running a known command.
- **Avoid self-delegation**: pick a *different* CLI than the current host unless the user asks for an isolated run of the same CLI, respecting `allowed_backends` in `~/.config/agent-worker/config.json`.
- **Launch immediately**: pick sensible defaults, note the chosen backend/model briefly, and start—no pre-start questionnaires. Ask upfront **only** before unrequested high-cost setups (e.g., `opus` on long loops, Codex `-e ultra`/`-e persistent`, MiniMax `-e xhigh`, or accelerated tiers). Dial follow-ups back to routine defaults.

| Backend | Routine & Review-and-Fix | High-Stakes / `--review` | Notes |
|---|---|---|---|
| `codex` | Built-in default (`-m` omitted; currently `gpt-6.3-astra`), `-e medium` | `-e high` (CLI default is flagship; pass `-m gpt-6.2-sol` for 500K context, lower quota, or `ultrafast`) | Keep `service_tier=default` unless user asks for `fast`/`ultrafast` (`ultrafast` is model-dependent, e.g. `gpt-6.2-sol`); reserve `-e ultra`/`-e persistent` for explicit requests |
| `claude` | `sonnet`, `-e medium` | `opus`, `-e high` | Supports `--ephemeral`, `--resume`, `--fork` |
| `qoder` | `Step-5`, `-e medium` | `Step-5`, `-e high` (or `-m MiniMax-M4` for heavy tasks) | Supports `--ephemeral`, `--resume`, `--fork` |
| `kimi` | `~/.kimi-code/config.toml` `default_model` | Explicit `-m <alias>` if needed | No `--ephemeral` |
| `devin` | `swe-2-1-high` (or `-m swe-2-1-medium`) | `-m swe-2-1-xhigh` / `swe-2-1-max` if needed | No `--fork`, no `--ephemeral` |
| `minimax` | Built-in default (`-m` omitted, e.g. `minimax/MiniMax-M4`), `-e medium` | `-e high` (supports `low`/`medium`/`high`/`xhigh`/`max`) | Uses `mcode`; no `--fork`, no `--ephemeral`. `medium`/`high` are fast and reliable; `xhigh` often runs 20–40m+. Concurrent launches can hit a 0-step `exit 4` SQLite lock—retry immediately |
| `pi` | Pi chooses the model and thinking level when `-m` and `-e` are omitted | Same defaults, with optional `-m provider/id[:thinking]` and `-e` | Supports `--resume`, `--fork`, `--ephemeral`. Keeps Pi configuration and session directories. |
| `opencode` | OpenCode chooses the model and variant when `-m` and `-e` are omitted | Same defaults, with optional `-m provider/model[#variant]` | Supports `--resume` and `--fork`; `--ephemeral` archives the session. Keeps OpenCode configuration. |

`--review` automatically defaults to `-e high` on `codex`/`claude`/`qoder`/`minimax` (and `opus` on `claude`).

## 2. Core Commands

Resolve `<skill-dir>` to this file's directory. Run `python3 "<skill-dir>/scripts/run_worker.py" <backend> ...` on macOS/Linux, or `py -3 "<skill-dir>/scripts/run_worker.py" <backend> ...` on Windows.

- **Key flags**:
  - **Paths & output**: `-C <repo>`, `-d <out-dir>` (defaults to a fresh system temp dir; use a new dir per run so stale `out.md` is never misread), `-o <out-file>` (overrides `out.md`).
  - **Model & limits**: `-m <model>`, `-e <effort>` (`codex`/`claude`/`qoder`/`minimax`/`pi`/`opencode`), `--tier <tier>` (`codex`), `--timeout <sec>` (**omit by default**—the runner has no hard timeout and streams live progress + heartbeats; tight timeouts cut active workers off mid-flight and waste more time on retries/resumes. Use host notification timers to check progress, and set `--timeout` only for explicit hard timeboxes with generous headroom), `--thinking <auto|on|off>` (UI reasoning preview). Pi maps `-e` to its CLI's `--thinking` and accepts `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`. OpenCode appends `-e` as `#variant` to an explicit `-m provider/model` and accepts `low`, `medium`, `high`, `xhigh`, and `max`; it rejects `-e` without `-m` or with a model that already has `#variant`. It requests reasoning events unless `--thinking off` is set.
  - **Mode, config & checks**: `--review`, `--resume <sid>` / `--fork <sid>`, `--ephemeral`, `--include-user-config` / `--ignore-user-config` (`codex`/`claude`/`qoder`; Codex auto-keeps user config on custom providers), `--doctor [backend]` (local config & CLI version check, no model call).
- **Process ownership**: run each worker in its own native background tool call (or sequentially in foreground if unsupported). Never detach with `&` + `sleep` polling or multiplex multiple workers in one shell command.
- **Reading outcomes**:
  - On exit `0`: read the non-empty final report at the exact path printed in the summary. The output directory also contains `result.json` with status, review protection, report source, and completion flags.
  - On failure: treat any report as partial. Start with `failure.md` when present, then check `stderr.log` / `events.jsonl`.
- **Isolated auth/connection/provider retries** (isolated `codex`/`claude`/`qoder` runs only; not for timeouts or cancellations):
  - **Sandboxed review, or run with no work started and no confirmed session**: retry with `--include-user-config`.
  - **Write run or prompt-only review that started work (even an unfinished tool call) or recorded a `sid`**: inspect `git status --short` / `git diff HEAD` first. Retry reviews with `--review`. A plain `--resume` permits edits.

### Execute Task
Write concise, natural prompts: state the goal, known facts the worker would otherwise have to reconstruct (repro command, observed vs. expected behavior, intentional constraints), and hard boundaries—leave the investigation path to the worker instead of prescribing step-by-step checklists or rigid form fields.
```bash
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" <<'EOF'
Fix the issue where old tags reappear after saving a second time (repro: `pytest tests/test_tags.py -k save_twice`; clearing cache works once). Preserve legacy file format compatibility and leave changes uncommitted. Explain how you verified repeated saves.
EOF
```
```powershell
py -3 "<skill-dir>/scripts/run_worker.py" codex -C $repo 'Fix the issue where old tags reappear after saving twice (repro: pytest tests/test_tags.py -k save_twice). Leave changes uncommitted and explain how you verified the fix.'
```
- Use `--skip-git-repo-check` only outside Git (`codex` only).
- Use `--ephemeral` on `codex`/`claude`/`qoder`/`pi`/`opencode` for one-shot probes or reviews you will not `--resume` (never combine with `--resume`/`--fork`; ephemeral runs do not write `sid`). OpenCode uses `--archived`, which hides the session from default lists but retains it in OpenCode.

### Review-and-Fix (default when a single branch warrants review)

When remaining risk or uncertainty justifies a second pass, hand the branch to a different backend—or a fresh standard-tier session if only one backend is allowed—in normal writable mode at `-e medium` where supported (save flagship models and `-e high` for architecture, security, or pre-release changes).
- Ask it to evaluate what real scenarios could break and with what impact, fix evidence-backed defects and missing regression tests in place with minimal diff, and rerun affected checks.
- Skip style nits, unrelated refactors, and speculative changes without concrete impact; report requirement/architecture ambiguities or out-of-scope issues without editing them. Pass directly when there are no real findings.
- **Stop after one pass by default**: once checks pass and you verify the diff, finish—do not ping-pong across multiple review/fix rounds. Fix remaining minor tweaks directly in the host; run a second pass only after broad rewrites or for high-risk/pre-release changes.

### Read-only Review

Use `--review` only for parallel multi-model reviews, plan critique, high-risk/pre-release final review, or an explicit read-only request. For enforced restrictions add `--strict-read-only` to `--review` or a Codex diff target. Keep `-d` and `-o` outside the checkout. Strict mode accepts Codex (`sandbox`, OS read-only for custom and native reviews) and Pi (`tools`, only `read`, `grep`, `find`, `ls`, no extensions or MCP). Choose Codex for filesystem enforcement. All other backends show `prompt` and can still write, including OpenCode with `--agent plan --auto`.

Pi reviews skip startup package installs and stop before launch if Pi would migrate project commands, lock project settings inside the checkout, or use an agent configuration directory inside the checkout. When the session directory is inside the checkout, use `--ephemeral` or configure session storage outside the checkout before running a resumable review.
```bash
# Codex native diff review (--base / --commit / --uncommitted take no prompt):
python3 "<skill-dir>/scripts/run_worker.py" codex -C "$repo" --strict-read-only --base "$base"

# Custom prompt review (add --ephemeral only if you will not --resume):
python3 "<skill-dir>/scripts/run_worker.py" qoder -C "$repo" --review <<'EOF'
Inspect git diff <base>...HEAD (or verify the plan against the codebase) and report real bugs, regressions, and missing edge cases.
EOF
```

### Resume / Fork

- **When to `--resume`**: reuse a lean session on the same backend and checkout via `--resume "$(cat "$d/sid")"` (PowerShell: `(Get-Content "$d/sid")`). When adopting findings from a read-only review, omit `--review`, state that the read-only restriction is lifted, list the accepted findings to fix in place, and ask the worker to rerun affected checks.
- **Codex review caveat**: a custom `--review` prompt keeps tool reads inside the resumable session; native `--base`/`--commit`/`--uncommitted` review only returns findings to the parent session.
- **When to start fresh / `--fork`**: once a session grows long (or timed out after many steps), start a fresh worker with a concise handoff and the partial findings/git state instead of re-billing or stalling on a bloated transcript. Use `--fork` (`codex`/`claude`/`qoder`/`kimi`/`pi`/`opencode`) to branch an approach. Pi accepts a session ID or JSONL path for both `--resume` and `--fork`. A resume path must name a valid session for the same working directory. Use `--fork` to bring a session into another checkout.
- Pi restores read, write, edit, and shell tools when resuming or forking without `--review`. It records `sid` only after finding the session file on disk, and records its canonical path when resuming by path.
- OpenCode uses `--agent build` for `--resume` and `--fork` so work can continue after a read-only review. The runner accepts only one of `--review`, `--resume`, and `--fork`. Forks record the new `sessionID` from the event stream. With an unknown but valid ID, OpenCode creates an empty session on resume and fails on fork.

## 3. Guardrails, Safety & Host Acceptance

- **Default safety boundaries**: normal write runs automatically append conditional guardrails (unless explicitly requested by the task: do not `git commit`/`git push`, do not read/modify secrets or credentials, do not install unrequested dependencies, and do not create report files inside `$repo`). Explicit task permissions override these defaults; for hard isolation, use an OS sandbox.
- **Minimal diff & scoped verification**: stay tightly scoped to the goal. Run targeted non-interactive checks while iterating, then one affected check pass on the default local toolchain at the end (leave multi-version/OS matrices to CI). Update required snapshots/generated files in write mode. Ask the worker to report exact commands run, unusual toolchain paths, unverified areas, and any out-of-scope edits.
- **Host acceptance before reporting done**:
  1. Inspect changes according to the stopping point: for uncommitted work, run `git status --short` and `git diff HEAD` (plus check untracked files) to cover staged, unstaged, and stray files; for commits or PRs, inspect `git diff <base>..HEAD`. Confirm no unintended edits, secrets, or stray report files remain.
  2. Check that the worker's report includes concrete verification commands and results; if evidence is missing, affected checks were skipped, or you made follow-up edits in the host, run the key local checks yourself before declaring completion.
- **Language**: write delegated prompts in the user's conversation language and ask the worker to write its final report in that same language (keep code, symbols, file paths, commands, and raw errors verbatim).
- **Parallelism & `git worktree`**:
  - **Read-only fan-out**: run concurrent reviews on the same checkout in separate native background calls (see Read-only Review above for sandbox differences).
  - **Write tasks**: one writer per checkout. Batch related edits; queue feedback while active and check liveness after host timeouts. Use external `git worktree` checkouts only for long, orthogonal changes with cheap test setup, then integrate sequentially, rebuild any shared generated artifacts, rerun affected checks, and clean up worktrees and `$d` dirs.
