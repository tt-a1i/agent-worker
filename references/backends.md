# Backend reference

Run `python3 "<skill-dir>/scripts/run_worker.py" --doctor [backend]` to check local versions. Models and effort levels depend on the installed CLI and provider. Use `--thinking auto|on|off` for progress previews. This setting does not select reasoning effort.

| Backend | Executable | Resume | Fork | Ephemeral | Review protection |
|---|---|---|---|---|---|
| Codex | codex | yes | yes | yes | sandbox |
| Claude | claude | yes | yes | yes | prompt |
| Qoder | qodercli | yes | yes | yes | prompt |
| CodeBuddy | codebuddy | yes | yes | yes | prompt |
| Kimi | kimi | yes | yes | no | prompt |
| Devin | devin | yes | no | no | prompt |
| MiniMax | mcode | yes | no | no | prompt |
| Pi | pi | yes | yes | yes | tools |
| OpenCode | opencode | yes | yes | archive | prompt |

Ephemeral runs omit the reusable `sid` file. The runner rejects `--ephemeral` with `--resume` or `--fork`. In PowerShell use `--resume (Get-Content "$d/sid")`.

## Codex

Omitting `-m` lets Codex choose its default (e.g. `gpt-6.3-astra`). Consider `-m gpt-6.2-sol` for a 500K context or lower quota use. Keep `--tier default`. Use `fast`, model-specific `ultrafast`, or `-e ultra` / `-e persistent` only on explicit request. Normal effort is medium, review effort high. Codex 0.177.3 reports delegation, input, wait and close operations through `collab_tool_call`. Completed calls count as steps.

Only Codex supports `--skip-git-repo-check` outside Git. Custom and native reviews use a read-only sandbox. A resumed session is writable even if the previous run was a review.

## Claude and Qoder

Claude defaults to `opus` (e.g. `claude-opus-5-5`; pass `-m sonnet` for lighter tasks or `-m fable` for flagship escalation). Qoder defaults to `Step-5` and also accepts `-m MiniMax-M4` for heavy tasks. Both default to medium effort and high for review.

## CodeBuddy

Use `codebuddy` for Tencent's CodeBuddy Code / WorkBuddy CLI (npm `@tencent-ai/codebuddy-code`, verified with v2.191.1). Set `AGENT_WORKER_CODEBUDDY_BIN` to override the executable. Omit `-m` for the CLI's default model. Effort defaults to `medium` and rises to `high` for reviews. Use `-e` with `minimal`, `low`, `medium`, `high`, `xhigh` or `max`.

The runner starts `codebuddy -p --verbose --output-format stream-json` in the directory selected by `-C`. CodeBuddy's own `-w` creates a worktree. Even with a Windows npm shim, long or multiline tasks travel over UTF-8 stdin. Only short, single-line worker instructions use `--append-system-prompt`. Isolation uses `--strict-mcp-config --setting-sources project,local`.

Reviews rely on the prompt alone. The runner passes `--dangerously-skip-permissions` in all modes, and CodeBuddy may still ask about high-risk actions. Use Codex or Pi for `--strict-read-only`.

Resume uses `-r`, fork adds `--fork-session`, and ephemeral mode uses `--no-session-persistence`. The runner saves only an event-confirmed session ID and excludes the fork parent. Reported credits cover the entire session. An interrupted result with `terminal_reason` fails even when CodeBuddy labels it a success.

## Kimi and Devin

Neither accepts `-e`. Kimi reads `default_model` from `~/.kimi-code/config.toml` unless given `-m <alias>`. Its fork command has a 30-second setup limit within any explicit run budget.

Devin defaults to `swe-2-1-high`. Alternatives include `swe-2-1-medium`, `swe-2-1-xhigh` and `swe-2-1-max`. Until the runner can identify a unique session, it withholds tool events. It may recover the final answer from stdout when SQLite session data is unavailable.

## MiniMax

Omit `-m` for the mcode default (e.g. `minimax/MiniMax-M4`). Efforts include `low`, `medium`, `high`, `xhigh`, and `max`. Prefer medium or high. Higher effort can take tens of minutes.

Concurrent launches can contend for the local SQLite database. The runner backs off for 0.5–1.5 seconds and retries once for an explicit lock error with exit 4 before work or session confirmation. It never retries a resume, cancellation or timeout. Check `startup_busy` and `startup_retried` in `result.json`. Both attempts share any hard deadline and logs.

## Pi

With Pi v1.8.0, omit `-m` and `-e` for local defaults. Use `-m provider/id[:thinking]` or set `-e` to `off`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max` for Pi's `--thinking`.

Review exposes only read, grep, find and ls, disables extensions and MCP, and skips startup package installs. Preflight blocks project command migrations, project settings locks and agent configuration inside the checkout. Use `--ephemeral` or move session storage outside the checkout if necessary. Check `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR` and project/global `sessionDir` settings.

Resume and fork accept IDs or JSONL paths. A resume file must have a valid header for the same working directory. Fork for a different checkout. Pi records `sid` only after locating the session file, using the canonical path on path-based resume. Continuing restores read, write, edit and shell tools.

## OpenCode

With OpenCode v2.4.6, omit `-m` and `-e` for local defaults. Set `-m provider/model#variant` or `-m provider/model -e <variant>`. Effort requires an explicit model without a suffix and accepts `low`, `medium`, `high`, `xhigh`, or `max`. Reasoning events are requested unless `--thinking off` is set.

Review uses `--agent plan --auto`. The prompt cannot enforce read-only access. Resume and fork use `--agent build`. An unknown well-formed ID can create an empty session on resume and fail on fork. Forks save the new event-stream session ID. Ephemeral mode uses `--archived`, which hides the session from default lists but retains it.

## Recovery and configuration

- Check `~/.config/agent-worker/config.json` for allowed backends. Override executable lookup with `AGENT_WORKER_<BACKEND>_BIN`.
- Codex, Claude, Qoder and CodeBuddy support `--ignore-user-config` and `--include-user-config`. Codex automatically keeps custom provider settings unless explicitly overridden. Other backends retain local configuration.
- For an isolated auth, connection or provider failure, retry with `--include-user-config` only after a sandboxed review or when no work started and no session was confirmed. Otherwise inspect the checkout and logs first, including unfinished tool calls. Preserve review flags. Never automatically replay canceled or timed-out work.
- On Windows use `py -3 "<skill-dir>\scripts\run_worker.py"`. Batch shims require single-line arguments within the cmd.exe length limit. Prefer a native executable when needed. The runner uses private temporary files for Kimi prompts on batch shims or above its length threshold, Devin prompts and MiniMax batch system instructions. MiniMax task input still uses stdin.
