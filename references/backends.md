# Backend reference

Run `python3 "<skill-dir>/scripts/run_worker.py" --doctor [backend]` to check local versions. Models and effort levels depend on the installed CLI and provider. Use `--thinking auto|on|off` for progress previews. This setting does not select reasoning effort.

| Backend | Executable | Resume | Fork | Ephemeral | Strict review protection |
|---|---|---|---|---|---|
| Codex | codex | yes | yes | yes | sandbox (`--strict-read-only` / native target) |
| Claude | claude | yes | yes | yes | prompt |
| Qoder | qodercli | yes | yes | yes | prompt |
| Kimi | kimi | yes | yes | no | prompt |
| Devin | devin | yes | no | no | prompt |
| MiniMax | mcode | yes | no | no | prompt |
| Pi | pi | yes | yes | yes | tools (`--strict-read-only`) |
| OpenCode | opencode | yes | yes | archive | prompt |
| Antigravity | agy | yes | no | no | prompt |
| dsh-TUI | dsh-tui (dst) | yes | no | no | prompt (`--permission-mode read-only`) |

Ephemeral runs omit the reusable `sid` file. The runner rejects `--ephemeral` with `--resume` or `--fork`, and rejects `--review` with `--resume` or `--fork`. Note that `--resume` recomputes default `-m` and `-e` when omitted—pass them explicitly if you need to preserve a non-default model or effort (such as `-e high` or `-e persistent`). All runs—including custom `--review`—inject common safety guardrails (no unrequested commits/pushes, credential access, dependency installs, or in-repo report files). In PowerShell use `--resume (Get-Content "$d/sid")`.

## Codex

Omitting `-m` lets Codex choose its default (e.g. `gpt-6.3-astra`). Consider `-m gpt-6.2-sol` for a 500K context or lower quota use. Keep `--tier default`. Use `fast`, model-specific `ultrafast`, or `-e ultra` / `-e persistent` only on explicit request. Normal effort is medium, review effort high. Codex 0.177.3 reports delegation, input, wait and close operations through `collab_tool_call`. Completed calls count as steps.

Only Codex supports `--skip-git-repo-check` outside Git. Custom `--review` keeps normal tool/network access with prompt-level read-only and common safety guardrails (`protection=prompt`) so workers can inspect live logs or read-only APIs; add `--strict-read-only` (or use native `--base`/`--commit`/`--uncommitted`) to enforce Codex's read-only OS sandbox (`protection=sandbox`) and external output path checks. A resumed session is writable even if the previous run was a review—always lift the read-only instruction explicitly in the resume prompt.

## Claude and Qoder

Claude defaults to `opus` (e.g. `claude-opus-5-5`; `-e medium` normal, `-e high` review; pass `-m sonnet` for lighter tasks or `-m fable` for flagship escalation). Qoder defaults to `DeepSeek-Flash` with `-e high` in both normal and review runs (fast/cost-effective for triage, cross-review, and bounded edits; also accepts `-m MiniMax-M4` or `-m Step-5`).

## Kimi and Devin

Neither accepts `-e`. Kimi reads `default_model` from `~/.kimi-code/config.toml` unless given `-m <alias>`. Its fork command has a 30-second setup limit within any explicit run budget.

Devin defaults to `swe-2-1-high`. Alternatives include `swe-2-1-medium`, `swe-2-1-xhigh` and `swe-2-1-max`. Until the runner can identify a unique session, it withholds tool events. It may recover the final answer from stdout when SQLite session data is unavailable.

## MiniMax

Omit `-m` for the mcode default (e.g. `minimax/MiniMax-M4`). Efforts include `low`, `medium`, `high`, `xhigh`, and `max`. Prefer medium or high. Higher effort can take tens of minutes.

Concurrent launches can contend for the local SQLite database. The runner backs off for 0.5–1.5 seconds and retries once for an explicit lock error with exit 4 before work or session confirmation. It never retries a resume, cancellation or timeout. Check `startup_busy` and `startup_retried` in `result.json`. Both attempts share any hard deadline and logs.

## Pi

With Pi v1.8.0, omit `-m` and `-e` for local defaults. Use `-m provider/id[:thinking]` or set `-e` to `off`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max` for Pi's `--thinking`.

Custom `--review` keeps Pi's normal tools with prompt-level read-only boundaries (`protection=prompt`). With `--strict-read-only`, review exposes only read, grep, find and ls, disables extensions and MCP, skips startup package installs, and runs preflight checks that block project command migrations, project settings locks, and agent configuration inside the checkout (`protection=tools`; use `--ephemeral` or move session storage outside the checkout if necessary). Check `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR` and project/global `sessionDir` settings.

Resume and fork accept IDs or JSONL paths. A resume file must have a valid header for the same working directory. Fork for a different checkout. Pi records `sid` only after locating the session file, using the canonical path on path-based resume. Continuing restores read, write, edit and shell tools.

## OpenCode

With OpenCode v2.4.6, omit `-m` and `-e` for local defaults. Set `-m provider/model#variant` or `-m provider/model -e <variant>`. Effort requires an explicit model without a suffix and accepts `low`, `medium`, `high`, `xhigh`, or `max`. Reasoning events are requested unless `--thinking off` is set.

Review uses `--agent plan --auto`. The prompt cannot enforce read-only access. Resume and fork use `--agent build`. An unknown well-formed ID can create an empty session on resume and fail on fork. Forks save the new event-stream session ID. Ephemeral mode uses `--archived`, which hides the session from default lists but retains it.

## Antigravity

With Antigravity CLI (`agy`, verified v1.5.30), omit `-m` and `-e` to use `gemini-4-neon-high` for both normal and review runs. Passing `-e` (`none`, `low`, `medium`, `high`, `xhigh`, `max`) without `-m` switches to `--model gemini-4-neon --effort <level>` so it does not conflict with the `-high` slug suffix. When passing an explicit `-m`, omit `-e` if the slug already embeds an effort level (run `agy models` to inspect available slugs).

Headless runs reuse cached credentials from a prior interactive `agy` login. The runner streams prompts over stdin via `--input-format stream-json --output-format stream-json --dangerously-skip-permissions --disable-slash-commands`, resumes via `--conversation <sid>`, and relies on prompt instructions for `--review` (do not pass `--mode plan`, which switches into implementation-plan approval). Fork, ephemeral mode, and config isolation are unsupported.

## dsh-TUI

Backend key `dsh`; executable `dsh-tui` (the runner also checks the `dst` alias in common npm/pnpm install locations, plus `%LOCALAPPDATA%\pnpm\dsh-tui.cmd`, `%APPDATA%\npm\dsh-tui.cmd`, and `dst.cmd` on Windows; override with `AGENT_WORKER_DSH_BIN`). Verified with `@deepseek-harness-tui/dsh-tui` launcher 0.19.0 / CLI 0.21.3: `dsh-tui run` with DSH `0.2.1-rc.5` and native fallback with DSH `0.2.2-rc.1`. Runs invoke `dsh-tui run --output-format stream-json --cwd <repo> --permission-mode <mode>` with the prompt (plus runner guardrails) on stdin and parse `schemaVersion: 1` JSONL events (`session`, `status`, `text`, `thinking`, `tool_call`, `tool_result`, `error`, `result`), taking the final report from `result.text`. `--thinking` controls `[thought]` previews from committed `thinking` blocks, not token deltas.

`dsh-tui run` currently validates only DSH `0.2.0-rc.2` and `0.2.1-rc.2`–`0.2.1-rc.5`. When it rejects an unvalidated runtime before starting any task (`ADAPTER_UNAVAILABLE`, exit 3, no `session` event—e.g. DSH `0.2.2+` or `0.3.0`), the runner prints an `[info]` line and automatically falls back to native `dsh --profile headless --json ... -- -` (same event stream with a terminal `final` event; uses `DSH_TUI_CLI_DSH_BIN` with `node` when set, otherwise `dsh` on `PATH` or in common install locations). As with MiniMax retries, `events.jsonl` and `stderr.log` span both attempts: `events.jsonl` keeps the `ADAPTER_UNAVAILABLE` record followed by the native `dsh` events, and `stderr.log` appends a `--- dsh-tui run unavailable (exit 3), fallback to native dsh headless ---` separator so `failure.md` retains the rejection reason.

Omit `-m` and `-e` to use DSH's configured `agent-default-model` (user config is always retained; `--ignore-user-config` is unsupported). `-m` must be `provider/model` (split on the first `/`, e.g. `deepseek-official/deepseek-flash`; multi-slash IDs such as `openrouter/anthropic/claude` work) and maps to `--provider`/`--model`. `-e` accepts `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max` and requires `-m provider/model`. When `-e` is set (or in native fallback with `-m`), the runner writes a private temporary JSON `--patch` for `agent-default-model` (`provider`, `model`, `reasoningEffort`) and deletes it after the run. If the selected model does not declare `reasoningEfforts`, DSH rejects the run with `UNSUPPORTED_REASONING_EFFORT`.

Normal runs use `--permission-mode danger-full-access` for unattended execution; `--review` uses `--permission-mode read-only` (DSH file sandbox blocks writes and approval fails closed) plus the read-only prompt, reported as `protection=prompt`. `--strict-read-only` is unsupported (Codex/Pi only). `--resume <sid>` maps to `--session-id <sid>`, but DSH only resumes root sessions recorded under the same physical cwd without an agent preset or subagent origin—TUI sessions created under the default `standard` preset cannot be resumed headlessly. `--fork` and `--ephemeral` are unsupported (DSH headless always persists sessions). Before launch the runner strips nested host variables `DSH_SESSION_ID`, `DSH_PTY_SESSION_ID`, `DSH_SHELL`, `DSH_PROFILE`, `DSH_PROFILE_DIR`, `DSH_TUI_RESUME_SESSION`, `DSH_TUI_BACKEND`, `DSH_TUI_PRESET`, `DSH_TUI_PROFILE`, `DSH_TUI_WORKSPACE_TARGET`, and `DSH_TUI_RESTART_CHILD` while preserving `DSH_HOME` and `DSH_TUI_CLI_DSH_BIN`.

## Recovery and configuration

- Check `~/.config/agent-worker/config.json` for allowed backends. Override executable lookup with `AGENT_WORKER_<BACKEND>_BIN`.
- Codex, Claude and Qoder support `--ignore-user-config` and `--include-user-config`. Codex automatically keeps custom provider settings unless explicitly overridden. Other backends retain local configuration.
- For an isolated auth, connection or provider failure, retry with `--include-user-config` only after a sandboxed review or when no work started and no session was confirmed. Otherwise inspect the checkout and logs first, including unfinished tool calls. Preserve review flags. Never automatically replay canceled or timed-out work.
- On Windows use `py -3 "<skill-dir>\scripts\run_worker.py"`. Batch shims require single-line arguments within the cmd.exe length limit. Prefer a native executable when needed. The runner uses private temporary files for Kimi prompts on batch shims or above its length threshold, Devin prompts, MiniMax batch system instructions, and dsh-TUI JSON `--patch` files (when `-e` is set or in native fallback with `-m`). MiniMax task input still uses stdin.
