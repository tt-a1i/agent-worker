<div align="center">

<p align="center"><img src="assets/cover.png" alt="agent-worker cover" width="640"></p>

# agent-worker

**Let any host AI agent (Claude Code, Codex, Antigravity, Cursor, etc.) orchestrate local `codex`, `claude`, `qoder`, `kimi`, `devin`, `minimax`, `pi`, `opencode`, and `agy` CLIs as disciplined background workers and cross-model reviewers.**

*One unified runner · Glanceable live progress · Isolated raw logs and concise host context · Clean process-group teardown · Zero dependencies*

<p>
  <a href="https://github.com/tt-a1i/agent-worker/actions/workflows/ci.yml"><img src="https://github.com/tt-a1i/agent-worker/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Skill-Agent%20Skills%20Standard-2563EB?style=flat-square" alt="Agent Skills Standard">
  <img src="https://img.shields.io/badge/Python-3.9%2B%20(Stdlib)-10B981?style=flat-square" alt="Python 3.9+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-64748B?style=flat-square" alt="MIT License"></a>
</p>

<p>
  <a href="README.md">简体中文</a> · <strong>English</strong>
</p>

</div>

---

## Installation

```bash
# Option 1: Install via the Agent Skills CLI
npx skills add tt-a1i/agent-worker

# Option 2: Clone directly into your agent's skills directory
git clone https://github.com/tt-a1i/agent-worker.git ~/.claude/skills/agent-worker
```

Once installed, ask your host agent naturally (*"Have Codex fix the failing parser tests"*, *"Run an independent review with Qoder"*) or invoke `/agent-worker`.

### Live progress

Each event uses one line with an ASCII tag. Notes follow the prompt language. The full report is saved in `out.md`.

```text
[start] qoder DeepSeek-Flash (high) repo=my-repo dir=/tmp/worker.qoder.A1b2C3
00:02 [note] I will fix mul and add a test for zero.
00:04 [edit] src/math_ops.py
00:05 [edit] tests/test_math.py
00:06 [test] running
00:09 [done] ok steps=5 credits=0.27 report=/tmp/worker.qoder.A1b2C3/out.md
```

## Features

- **Unified entrypoint**: `scripts/run_worker.py <backend> ...` with shared flags and output conventions across all nine backends.
- **Live progress**: Track notes, reasoning previews, edits, tests, subagents and heartbeats via `[note]`, `[thought]`, `[edit]`, `[test]`, `[agent]` and `[hb]`.
- **Isolated raw logs and concise host context**. On exit 0, read the report at the printed path and verify the outcome. The runner saves raw events, stderr, the session ID, and the exit code separately for debugging.
- **Session reuse**: `--resume` continues a session and `--fork` branches one (Devin, MiniMax, and Antigravity do not support fork; Kimi resolves the forked session ID automatically).
- **Isolated runtime (partial)**. Codex, Claude, and Qoder skip global user configuration by default and preserve login state. Codex automatically keeps user configuration when it detects a custom provider or relay URL.
- **Process-tree cleanup** uses POSIX process groups on macOS and Linux and requires a Job Object on Windows. Cancellation can escalate after a five-second grace period or on a second signal.
- **UTF-8 streaming** preserves multibyte characters across pipe reads and flushes an unterminated final line. Terminal output uses UTF-8 on Windows.
- **Standard library only**.

## Requirements

- Python 3.9+ (stdlib only).
- macOS, Linux, or native Windows.
- At least one installed and authenticated backend CLI:
  - `codex` (Codex CLI)
  - `claude` (Claude Code)
  - `qodercli` (Qoder)
  - `kimi` (Kimi Code)
  - `devin` (the CLI bundled with the Devin desktop app)
  - `mcode` (MiniMax Code CLI)
  - `pi` (Pi Coding Agent, verified with v1.8.0)
  - `opencode` (OpenCode CLI, verified with v2.4.6. Set `AGENT_WORKER_OPENCODE_BIN` to specify its path.)
  - `agy` (Google Antigravity CLI, verified with v1.5.30. Set `AGENT_WORKER_AGY_BIN` to specify its path.)
- The runner searches `PATH` and common install locations, including npm batch shims on Windows. You can also set a backend-specific environment variable to point to the executable.

## Quick start

```bash
git clone https://github.com/tt-a1i/agent-worker.git
python3 agent-worker/scripts/run_worker.py codex -C /path/to/repo <<'EOF'
Deleted tags return on the second save in older projects. See tests/test_tags.py.
Fix the problem, keep the old format readable, and show how you verified the fix. Keep edits local.
EOF
```

In PowerShell, use the Windows Python launcher and pass the prompt as a string.

```powershell
py -3 .\agent-worker\scripts\run_worker.py codex -C 'C:\path\to\repo' 'Reproduce the failing test, fix it, and run the affected tests.'
```

Startup shows the absolute run directory and any explicit hard deadline. The first heartbeat follows 40 seconds without visible progress. During silence, intervals increase to 80 and then 120 seconds. New events or progress reset the interval. Set the base interval in seconds with `--heartbeat` or disable it with `--heartbeat 0`. Heartbeats report test duration, recent events or how long the backend has been quiet. Devin reports when tool progress is unavailable pending session confirmation. Silence never terminates a run.

Omit `-d` in either shell to use a new directory in the system temp folder. Open the exact report path printed in the success summary. Use `-d` to choose where the runner saves logs and session information.

## Backends and default models

| Backend | Routine | Review |
| --- | --- | --- |
| `codex` | Codex built-in default when `-m` is omitted (currently flagship `gpt-6.3-astra`, `-e medium`) | `-e high` (pass `-m gpt-6.2-sol` when 500K context, lower quota, or `ultrafast` is preferred; reserve `-e ultra`/`-e persistent` for explicit requests) |
| `claude` | `opus` (`-e medium`) | `opus` (`-e high`) |
| `qoder` | `DeepSeek-Flash` (`-e high` default) | `DeepSeek-Flash` (`-e high`; also accepts `-m MiniMax-M4` / `-m Step-5`) |
| `kimi` | `-m` omitted → `default_model` from `~/.kimi-code/config.toml` | pass explicit `-m <alias>` |
| `devin` | `swe-2-1-high` | `swe-2-1-high` (or pass explicit `-m <model>`) |
| `minimax` | `mcode` built-in default when `-m` is omitted (e.g. `minimax/MiniMax-M4`, `-e medium`) | `-e high` (supports `low`/`medium`/`high`/`xhigh`/`max`; `xhigh` often runs 20–40m+, and the runner retries eligible SQLite startup locks once) |
| `pi` | Pi chooses the model and thinking level when `-m` and `-e` are omitted | Same defaults, with optional `-m provider/id[:thinking]` and `-e` |
| `opencode` | OpenCode chooses the model and variant when `-m` and `-e` are omitted | Same defaults, with optional `-m provider/model[#variant]` |
| `agy` | `gemini-4-neon-high` (passing `-e <level>` without `-m` switches to `gemini-4-neon` + `--effort`) | `gemini-4-neon-high` (or pass explicit `-m <slug>`) |

Codex keeps `service_tier=default`; do not use `fast`/`ultrafast` unless the user explicitly asks for it (`ultrafast` is model-dependent, e.g. `gpt-6.2-sol`). The runner enforces **no default hard timeout**—omit `--timeout` on normal runs and rely on live progress/heartbeats instead of cutting active workers off mid-flight.

## Backend capability matrix

| Backend | `--ephemeral` | `--fork` | Config isolation (default) | Native diff review |
| --- | --- | --- | --- | --- |
| `codex` | ✅ | ✅ | ✅ `--ignore-user-config` | ✅ `--base`/`--commit`/`--uncommitted` |
| `claude` | ✅ (never with `--resume`/`--fork`) | ✅ | ✅ project/local settings (MCP disabled) | ❌ |
| `qoder` | ✅ (same) | ✅ | ✅ project/local settings (MCP disabled) | ❌ |
| `kimi` | ❌ | ✅ resolves the new session ID | ❌ user config retained | ❌ |
| `devin` | ❌ | ❌ | ❌ user config retained | ❌ |
| `minimax` | ❌ | ❌ | ❌ user config retained | ❌ |
| `pi` | ✅ `--no-session` | ✅ resolves the new session ID | ❌ user config retained | ❌ |
| `opencode` | ✅ `--archived` (retained) | ✅ records the new `sessionID` | ❌ user config retained | ❌ |
| `agy` | ❌ | ❌ | ❌ user config retained | ❌ |

For Pi, `-e` maps to the CLI's `--thinking` and accepts `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`. The runner's `--thinking <auto|on|off>` controls the reasoning preview. Pi accepts a session ID or JSONL path for `--resume` and `--fork`. To resume by path, use a file with a valid session header whose working directory matches `-C`. Use `--fork` to bring a session into another checkout. Resuming or forking without `--review` restores Pi's read, write, edit, and shell tools.

For OpenCode, `-m provider/model -e <effort>` becomes `--model provider/model#<effort>`. The `-e` flag accepts `low`, `medium`, `high`, `xhigh`, and `max` and requires an explicit `-m` without a `#variant`. The runner sends the prompt over stdin, uses `--auto` to approve permissions that OpenCode does not explicitly deny, and requests reasoning events unless `--thinking off` is set.

`--ephemeral` is mutually exclusive with `--resume` and `--fork` and skips writing `sid`. OpenCode stores the session in archived form and hides it from default session lists. Kimi, Devin, MiniMax, and Antigravity reject this flag at startup. Devin reads events from `sessions.db` and saves the current turn’s final answer from the confirmed session’s main chain. If the database is unavailable, attribution is ambiguous, or the final text is missing, it saves stdout with ANSI control sequences removed and logs the reason.

Claude and Qoder use `--setting-sources project,local --strict-mcp-config` to keep project and local settings while disabling unconfigured MCP servers.

## Common commands

### Briefing a worker

The [entry point](SKILL.md) covers the shared workflow. Consult [exploration and diagnosis](references/explore.md), [review and triage](references/review.md), [implementation and follow-up](references/implement.md), or [backend options](references/backends.md) as needed. These guides inform the host's judgment. The runner does not append them to worker prompts.

For an independent opinion, preserve the user's question and add context the worker cannot infer. Keep settled requirements distinct from open choices.

```bash
python3 scripts/run_worker.py claude -C "$repo" --review <<'EOF'
We're considering an index for archived records. See docs/plan.md and examples/queries.csv.
Given this project, is it worth doing? How would the migration affect existing users?
EOF
```

### Review and fix

Use a normal writable run for combined review and repair only when edits are authorized. Allow one writer per checkout, including the host.

```bash
python3 scripts/run_worker.py claude -C "$repo" <<'EOF'
Review the draft-saving changes against main. Weigh user harm against ongoing maintenance
and regression risk. Fix worthwhile defects locally, verify affected behavior, and explain any remaining risks.
EOF
```

After a read-only review, the host decides which findings are valid, which merit a fix, and which should block merging. Rare data loss warrants investigation. A new layout engine to eliminate a rare visual difference may cost more than it saves.

Verify the diff and required checks. Before another pass, consider the remaining risk and how new evidence could change the decision. If only low-value suggestions remain, explain the trade-offs and verification gaps and finish.

### Read-only investigation and review

Use `--review` for read-only live investigations, open discussions, parallel reviews, plan critique, or pre-release audits. Custom reviews require a prompt; the runner preserves common safety guardrails (no unrequested commits, credential access, dependency installs, or in-repo reports) and appends read-only boundaries for both repository files and live external systems. **Custom `--review` keeps normal tool/network access by default** (`protection=prompt`) so workers can inspect live logs or read-only APIs; add `--strict-read-only` when OS/tool-level isolation is required. The startup summary prints the active protection level:

| Level | Trigger & backends | Protection |
| --- | --- | --- |
| `prompt` | Custom `--review` on all backends (without `--strict-read-only`) | Full tool/network access; relies on prompt rules (plus `--agent plan` on OpenCode); file writes remain technically possible |
| `sandbox` | Codex with `--strict-read-only`, or Codex native diff targets (`--base`/`--commit`/`--uncommitted`) | Runs under `--sandbox read-only -c approval_policy=never` with external output path enforcement |
| `tools` | Pi with `--strict-read-only` | Exposes only `read`, `grep`, `find`, and `ls` offline with extensions/MCP disabled, startup-write preflight checks, and external output enforcement |

Strict mode (`--strict-read-only`) accepts only Codex and Pi alongside `--review` or a Codex diff target (`--base`, `--commit`, `--uncommitted`). It requires the output directory and report outside the checkout, rejects links into it, and rejects output files with multiple hard links (Codex native diff targets also enforce external output checks and the read-only sandbox automatically). Native diff targets take no prompt. Empty or whitespace-only values for `--base` and `--commit` are invalid.

Pi strict reviews skip startup package installs and stop before launching if Pi would migrate `.pi/commands`, create a settings lock next to `.pi/settings.json` in the checkout, or use an agent configuration/session directory inside the checkout (use `--ephemeral` or external session storage).

OpenCode reviews use `--agent plan` and a prompt that forbids writing plan files or modifying files via shell commands or other tools. They retain user configuration and use `--auto` to approve permissions that are not explicitly denied; the prompt does not guarantee read-only behavior. Use an OS sandbox for filesystem-level read-only enforcement.

```bash
# Codex native diff review
python3 scripts/run_worker.py codex -C "$repo" --strict-read-only --base main

# Custom review prompt
python3 scripts/run_worker.py qoder -C "$repo" --review <<'EOF'
Inspect `git diff main...HEAD`. Explain triggers, expected behavior and user impact. Pursue significant new leads and distinguish blockers from suggestions.
EOF
```

### Resume and fork

OpenCode selects `build` for `--resume <sid>` and `--fork <sid>` so a session can make changes after a `plan` review. The runner accepts only one of `--review`, `--resume`, and `--fork`. A fork records the `sessionID` emitted by the new session. New write tasks use OpenCode's configured default agent. If a valid session ID does not exist, OpenCode starts an empty session on resume and returns an error on fork.

Both `--resume` and `--fork` are writable. Start a fresh review with the same protection for further read-only work. Forking a session does not create a separate checkout.

Once edits are authorized, reuse a relevant session with a confirmed `sid` on the same backend. Check that the previous writer exited and inspect the current diff. Preserve unrelated work. Repeat requested non-default model, effort and tier settings. A native Codex diff review may record a parent session ID. Pass the accepted findings explicitly when continuing.

```bash
# Set $d to the previous Qoder review directory. Omit -d for fresh logs.
python3 scripts/run_worker.py qoder -C "$repo" --resume "$(cat "$d/sid")" <<'EOF'
Local edits are now authorized for the tag restoration issue you found.
Fix it and verify both the second save and compatibility with older projects.
EOF
```

## Output files

Use `-d` to choose the output directory and `--output` (also `-o` or `--out-file`) to override the report path. Choose a path distinct from the other run files listed below. `--timeout <seconds>` accepts a positive number, stops the run at the deadline, and marks it as timed out.

| File | Purpose |
| --- | --- |
| `out.md` | Final report on success. On failure it may contain partial output. Read the failure summary first |
| `result.json` | Machine-readable outcome without prompts, report text, raw errors, paths, or session IDs |
| `events.jsonl` | Raw backend event stream |
| `failure.md` | Failure summary (except when the backend binary is missing) with exit code, status, progress, session ID, log tail, next step, and the last output excerpt when available (up to 2048 bytes) |
| `stderr.log` | Backend stderr. Consult it and `events.jsonl` for more detail. |
| `sid` | Confirmed session ID for `--resume` or `--fork`. For Pi, the file is written only after the session file is found on disk. Resuming by path records the canonical absolute path. |
| `exit` | Final exit code |

All nine backends require a normal exit, no unresolved structured errors, and a non-blank final report saved for this run to return `0`. Progress notes, tool calls, and reasoning alone do not qualify. Resume from a confirmed `sid` file. A supplied or generated ID alone does not confirm a session.

The runner writes `result.json` at finalization. Argument errors and `--doctor` do not create run records. The file contains `backend`, `mode` (`exec`, `review`, `resume`, `fork`), `effort`, `review_protection` (`null` outside reviews), `status` (`success`, `failed`, `timeout`, `canceled`), `exit_code`, `failure_kind`, `steps`, `elapsed_seconds`, `work_started`, `session_confirmed`, `report_complete`, and `report_source`. Devin reports come from `sqlite` or `stdout`. Check for `failure_kind=missing_report` when a final answer is absent. Use `status` to detect timeouts because a backend can also exit with `124` on its own.

MiniMax retries once after a random 0.5–1.5 second delay only for exit 4 with a clear SQLite lock during startup, before work or session confirmation. Cancellation, timeout and resume disable retry. The `startup_busy` and `startup_retried` flags in `result.json` distinguish lock detection from retry. Attempts share logs and the hard deadline.

Terminal progress and `failure.md` mask common credential formats. Raw logs and reports may contain sensitive data. Timeout summaries include the time since the last meaningful progress. After a long timeout, check the checkout and last output, then start a fresh session with a concise handoff and omit `--timeout`.

The runner removes temporary prompt files when the run ends. On macOS and Linux it stores them in the output directory with mode `0600`. On Windows it stores them in a separate directory under the user's temp directory.

After an isolated auth, connection, or provider failure, retry directly with `--include-user-config` for a sandboxed review or a task with no work started and no confirmed session. For write tasks and `prompt` reviews with progress (even an unfinished tool call) or a confirmed session, read `failure.md` and inspect the checkout first. Keep `--review` when retrying a review. A plain `--resume` switches to write mode.

## Environment variables and local config

Only Codex, Claude, and Qoder support explicit `--ignore-user-config`. Only Codex supports `--skip-git-repo-check`. Kimi and Devin reject `-e`. The runner rejects unsupported combinations before launch.

Run `python3 scripts/run_worker.py --doctor` to check local configuration, CLI paths and versions, and Codex provider detection. Add a backend name, such as `--doctor codex`, to check one backend. The check also lists any nested host variable names it detects and requires no prompt or model call.

Version probes and tasks use the same child environment rules. The runner removes `QODER_AGENT_SDK_ENTRYPOINT` for Qoder and `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, and `CLAUDE_CODE_SESSION_ID` for Claude. These rules also apply with `--include-user-config`. Authentication variables pass through to the child.

| Variable / Config | Purpose |
| --- | --- |
| `~/.config/agent-worker/config.json` | Optional local config. `allowed_backends` limits which backends can run, and `include_user_config` controls configuration isolation. |
| `AGENT_WORKER_ALLOWED` | Comma-separated backend allowlist (e.g. `codex,qoder`, or `*` for all); overrides the config file |
| `AGENT_WORKER_CONFIG` | Override the config file path. A missing explicit path is an error. Set to `""` to disable loading. |
| `AGENT_WORKER_INCLUDE_USER_CONFIG` | Overrides `include_user_config` in the file. Use `1`, `true`, `all`, or `*` to keep user config for every backend, or `0`, `false`, or `none` to force isolation. A comma-separated list such as `codex,claude` keeps user config only for those backends. |
| `AGENT_WORKER_<BACKEND>_BIN` | Override the backend executable path, e.g. `AGENT_WORKER_CODEX_BIN` |
| `AGENT_WORKER_DEVIN_DB` | Override the Devin session database path (default `~/.local/share/devin/cli/sessions.db`) |

For a single run, use `--include-user-config` to keep user configuration or `--ignore-user-config` to force isolation. These flags are mutually exclusive and take precedence over the environment and the file. In the file, `"include_user_config": true` keeps user configuration for every backend, `false` forces isolation and disables auto-detection, and `["codex", "claude"]` enables it for the listed backends. Codex can still auto-detect a provider when omitted from the file's list. Kimi, Devin, MiniMax, Pi, OpenCode, and Antigravity always keep user configuration. Pi preserves `PI_CODING_AGENT_DIR` and `PI_CODING_AGENT_SESSION_DIR` and clears the session and model variables supplied by a parent Pi session. Antigravity clears parent-session variables (`ANTIGRAVITY_AGENT`, `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_TRAJECTORY_ID`, `ANTIGRAVITY_PROJECT_ID`, and `ANTIGRAVITY_SOURCE_METADATA`).

When the configuration mode is unset for Codex, the runner checks `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`). The `[profiles.<name>]` table selected by top-level `profile` can override the top-level `model_provider` and `openai_base_url`. The runner keeps user configuration and adds a timeline notice if the effective provider differs from `openai`, `openai_base_url` is nonempty, or `[model_providers.openai]` overrides settings such as `base_url` or `env_key`. The runner still explicitly sets reasoning effort, service tier, and a concise reasoning summary.

## Tests

```bash
python3 -m compileall -q -f scripts tests
python3 tests/run_parallel.py
```

Separate processes isolate environment variables, standard streams, and working directories. Use `python3 -m unittest discover -s tests -v` for serial debugging. Tests use mock CLIs and temporary SQLite databases without calling real models. CI covers Python 3.10 and 3.13 on Linux, macOS and Windows. The supported minimum of 3.9 is outside the current matrix.

## Layout

```text
agent-worker/
├── SKILL.md                 # Skill instructions for host agents
├── references/
│   ├── explore.md           # Open questions and diagnosis
│   ├── review.md            # Triage, repair decisions and when to stop
│   ├── implement.md         # Implementation, follow-up and verification
│   └── backends.md          # Backend options, sessions and recovery
├── assets/
│   └── cover.png            # README cover (from LiuShengyu-Tech/chatgpt-desktop-mcp, MIT)
├── scripts/
│   ├── run_worker.py        # CLI entry point, validation and dispatch
│   ├── config.py            # Capabilities, executable lookup and configuration
│   ├── runtime.py           # Processes, signals and pipes
│   ├── reporting.py         # Progress, run records and report validation
│   └── backends/            # Eight adapters, with one shared by Claude and Qoder
├── tests/
│   ├── run_parallel.py      # Parallel unittest runner
│   └── test_run_worker.py   # End-to-end unit tests
├── README.md
├── README.en.md
├── LICENSE
└── .gitignore
```

## License

MIT, see [LICENSE](LICENSE).

Cover image `assets/cover.png` is from [LiuShengyu-Tech/chatgpt-desktop-mcp](https://github.com/LiuShengyu-Tech/chatgpt-desktop-mcp) (MIT).
