# Backend reference

Choose an authorized backend with the access, capability, context, and cost the
task warrants. Run `python3 "$runner" --doctor [backend]` to check availability,
versions, and configuration. Check model IDs with the installed CLI or provider.
The runner's `--thinking auto|on|off` controls progress previews independently
of reasoning effort.

| Backend argument | Executable | Default model | Effort (write / review) | Fork | Ephemeral | Strict read-only |
|---|---|---|---|---|---|---|
| `codex` | codex | CLI | medium / high | yes | yes | sandbox |
| `claude` | claude | opus | medium / high | yes | yes | no |
| `qoder` | qodercli | DeepSeek-Flash | high / high | yes | yes | no |
| `kimi` | kimi | CLI | no `-e` | yes | no | no |
| `devin` | devin | swe-2-1-high | no `-e` | no | no | no |
| `minimax` | mcode | CLI | medium / high | no | no | no |
| `pi` | pi | CLI | CLI | yes | yes | tools |
| `opencode` | opencode | CLI | CLI | yes | archive | no |
| `agy` | agy | gemini-4-neon-high | in model name | no | no | no |

## Outputs, sessions, and access

The runner prints a temporary run directory. Use a fresh `-d` for a chosen
location and `-o` for a specific report path. Keep both outside the checkout
for reviews. Raw logs and reports can contain private data.

All backends support `--resume` with a confirmed reusable `sid`. In PowerShell
use `--resume (Get-Content "$d/sid")`. Omitted settings are recomputed. Repeat
requested overrides. `--ephemeral` omits the `sid` file. Neither `--ephemeral`
nor `--review` can be combined with `--resume` or `--fork`.

For custom prompts the runner adds instructions against unrequested commits,
pushes, credential access, dependency installs, and in-repo reports.
Ordinary `--review` adds read-only instructions (`protection=prompt`). Some
CLIs skip interactive approvals. If enforcement is required, use supported
isolation or report the constraint. For offline requests, check the model
provider, tools, and integrations separately from filesystem protection.

## Codex

Keep `--tier default`. Reserve `fast`, `ultrafast`, `-e ultra`, and
`-e persistent` for explicit requests and confirm support. Only Codex
supports `--skip-git-repo-check` for working outside Git.

`--review --strict-read-only` runs in the read-only sandbox with approvals
disabled (`protection=sandbox`). Native `--base`, `--commit`, or `--uncommitted`
also enforce this sandbox and external outputs. They accept no custom prompt
or runner-supplied task instructions. A new `--resume` run is writable even
when the ID came from a review.

## Claude and Qoder

Both use the project's settings in isolated mode. They skip permission
prompts even during custom reviews. Use only where prompt-based read-only
instructions suffice. Qoder's executable is `qodercli`.

## Kimi and Devin

Kimi reads `default_model` from `~/.kimi-code/config.toml` unless given
`-m <alias>`. Its fork command has a 30-second setup limit within any
explicit run budget.

Devin encodes effort in the model name. Until the runner identifies a
unique session, it withholds tool events. It may recover the final answer
from stdout when SQLite session data is unavailable.

## MiniMax

Efforts include `low`, `medium`, `high`, `xhigh`, and `max`. Concurrent launches
can contend for the local SQLite database. On an explicit lock error with
exit 4 before work or session confirmation, the runner backs off for
0.5–1.5 seconds and retries once. It never retries a resume, cancellation
or timeout. Check `startup_busy` and `startup_retried` in `result.json`.
Both attempts share any hard deadline and logs.

## Pi

Use `-m provider/id[:thinking]` or set `-e` to `off`, `minimal`, `low`, `medium`,
`high`, `xhigh` or `max` for Pi's `--thinking`.

With `--strict-read-only`, review exposes only read, grep, find and ls,
disables extensions and MCP, skips startup package installs, and checks for
project command migrations, project settings locks, and configuration in
the checkout (`protection=tools`). Check `PI_CODING_AGENT_DIR`,
`PI_CODING_AGENT_SESSION_DIR` and project/global `sessionDir` settings.
Use `--ephemeral` or external session storage as needed.

Resume and fork accept IDs or JSONL paths. A resume file must have a valid
header for the same working directory. Fork for a different checkout. Pi
records `sid` only after locating the session file, using the canonical path
on path-based resume. Continuing restores read, write, edit and shell tools.

## OpenCode

Use `-m provider/model#variant` or `-m provider/model -e <variant>`. Effort
requires an explicit model without a suffix and accepts `low`, `medium`,
`high`, `xhigh`, or `max`. Reasoning events are requested unless `--thinking off`
is set.

Review uses `--agent plan --auto`. Resume and fork use `--agent build`.
An unknown well-formed ID can create an empty session on resume and fail
on fork. Forks save the new event-stream session ID. Ephemeral mode uses
`--archived`, which hides the session from default lists but retains it.

## Antigravity

Passing `-e` (`none`, `low`, `medium`, `high`, `xhigh`, `max`) without `-m` switches
to `--model gemini-4-neon --effort <level>`. Omit `-e` for a model slug
that already embeds effort. Run `agy models` to inspect available slugs.

Headless runs reuse a prior interactive `agy` login and skip permission
prompts. The runner resumes via `--conversation <sid>` and relies on prompt
instructions for `--review`. The CLI's `--mode plan` requests plan approval.

## Recovery and configuration

- Check `~/.config/agent-worker/config.json` for allowed backends.
  Override executable lookup with `AGENT_WORKER_<BACKEND>_BIN`.
- Codex, Claude and Qoder support `--ignore-user-config` and
  `--include-user-config`. Include config only for needed integrations or
  settings. It can activate user hooks. Codex automatically keeps custom
  provider settings unless explicitly overridden. Other backends retain
  local configuration.
- After an isolated auth, connection or provider failure, consider retrying
  with authorized user config. Inspect the checkout and logs for unfinished
  work first unless the review was sandboxed or no work started and no
  session was confirmed. Keep review protections. Never automatically
  replay canceled or timed-out work.
- On Windows use `py -3 "<skill-dir>\scripts\run_worker.py"`. Batch shims
  require single-line arguments within the cmd.exe length limit. Prefer a
  native executable when needed. The runner uses private temporary files
  for long Kimi prompts or batch shims, Devin prompts and MiniMax batch
  system instructions. MiniMax task input still uses stdin.
