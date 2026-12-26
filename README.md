<div align="center">

<p align="center"><img src="assets/cover.png" alt="agent-worker cover" width="640"></p>

# agent-worker

**让任意宿主 AI Agent（Claude Code、Codex、Antigravity、Cursor 等）统一调度本机 `codex` / `claude` / `qoder` / `kimi` / `devin` / `minimax` / `pi` / `opencode` / `agy` 作为受控后台 Worker 与交叉审查员。**

*统一 CLI 入口 · 实时可读进度流 · 原始日志隔离、宿主上下文精简 · 进程组级干净回收 · 零第三方依赖*

<p>
  <a href="https://github.com/tt-a1i/agent-worker/actions/workflows/ci.yml"><img src="https://github.com/tt-a1i/agent-worker/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Skill-Agent%20Skills%20Standard-2563EB?style=flat-square" alt="Agent Skills Standard">
  <img src="https://img.shields.io/badge/Python-3.9%2B%20(Stdlib)-10B981?style=flat-square" alt="Python 3.9+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-64748B?style=flat-square" alt="MIT License"></a>
</p>

<p>
  <strong>简体中文</strong> · <a href="README.en.md">English</a>
</p>

</div>

---

## 安装与快速开始

```bash
# 方式 1：通过 skills CLI 安装到宿主 Agent
npx skills add tt-a1i/agent-worker

# 方式 2：直接克隆到任意 Agent 的 skills 目录（如 ~/.claude/skills 或 ~/.agents/skills）
git clone https://github.com/tt-a1i/agent-worker.git ~/.claude/skills/agent-worker
```

安装后直接在宿主对话中自然语言调用（如 *“让 Codex 修复这个模块的测试”*、*“用 Qoder 做一轮独立代码审查”*）或输入 `/agent-worker`。

### 实时进度

每个事件占一行，使用 ASCII 标签，说明保留任务语言。完整报告单独写入 `out.md`。

```text
[start] qoder DeepSeek-Flash (high) repo=my-repo dir=/tmp/worker.qoder.A1b2C3
00:02 [note] 我会修正乘法并补充零值测试。
00:04 [edit] src/math_ops.py
00:05 [edit] tests/test_math.py
00:06 [test] running
00:09 [done] ok steps=5 credits=0.27 report=/tmp/worker.qoder.A1b2C3/out.md
```

## 特性

- **统一入口**：`scripts/run_worker.py <backend> ...`，九个后端共享同一套参数与输出约定。
- **实时进度**：用 `[note]`、`[thought]`、`[edit]`、`[test]`、`[agent]` 和 `[hb]` 标记说明、推理预览、文件改动、测试、子代理和心跳。
- **隔离原始日志**。退出码为 0 时先读摘要指向的报告，再核对任务结果。原始事件、stderr、会话 ID、退出码分别落盘便于排障。
- **会话复用**：支持 `--resume` 续跑与 `--fork` 分叉（Devin / MiniMax / AGY 不支持 fork，Kimi 会自动解析分叉后新会话 ID）。
- **隔离运行（部分后端）**。`codex`、`claude` 和 `qoder` 默认跳过用户全局配置并保留登录态。Codex 检测到自定义 provider 或中转地址时会自动保留用户配置。
- **进程树清理**：macOS 和 Linux 使用 POSIX 进程组，Windows 必须成功将进程加入 Job Object 才会启动。取消后最多等待 5 秒，收到第二次信号时会立即强制退出。
- **UTF-8 流式输出**：保留跨读取分块的多字节字符和文件末尾没有换行的内容，Windows 终端输出也使用 UTF-8。
- **仅标准库**：零第三方依赖。

## 环境要求

- Python 3.9+（仅标准库）。
- macOS、Linux 或原生 Windows。
- 至少安装并登录一个后端 CLI：
  - `codex`（Codex CLI）
  - `claude`（Claude Code）
  - `qodercli`（Qoder）
  - `kimi`（Kimi Code）
  - `devin`（Devin 桌面版内置 CLI）
  - `mcode`（MiniMax Code CLI）
  - `pi`（Pi Coding Agent，已验证 v1.8.0）
  - `opencode`（OpenCode CLI，已验证 v2.4.6。也可通过 `AGENT_WORKER_OPENCODE_BIN` 指定路径）
  - `agy`（Google Antigravity CLI，已验证 v1.5.30。也可通过 `AGENT_WORKER_AGY_BIN` 指定路径）
- 在 `PATH` 和常见安装位置查找可执行文件，包括 Windows 上由 npm 安装的批处理脚本。也可用对应后端的环境变量指定路径。

## 快速开始

```bash
git clone https://github.com/tt-a1i/agent-worker.git
python3 agent-worker/scripts/run_worker.py codex -C /path/to/repo <<'EOF'
旧项目里删掉的标签在第二次保存后又出现了，tests/test_tags.py 可以复现。
请修复这个问题，保持旧格式可读，说明你怎样验证了修复。先留在本地。
EOF
```

在 PowerShell 中可用 Windows Python 启动器运行，将任务要求直接作为字符串传入。

```powershell
py -3 .\agent-worker\scripts\run_worker.py codex -C 'C:\path\to\repo' '复现失败用例，修复后运行受影响的测试。'
```

启动摘要显示运行目录的绝对路径和显式设置的硬时限。默认 40 秒没有可见进展时打印首次心跳。持续沉默时，间隔延长到 80 秒、120 秒并封顶，新事件或进展会重置间隔。`--heartbeat` 设置基础秒数，设为 0 可关闭心跳。心跳显示测试时长、最近事件时间或后端沉默时长。Devin 未确认会话时会提示工具进度暂不可用。沉默不会触发自动终止。

在 Bash 和 PowerShell 中都可以省略 `-d`，运行器会在系统临时目录下创建新目录，并在成功摘要中打印完整的报告路径。传入 `-d` 可指定日志和会话信息的保存目录。

## 后端与默认模型

| 后端 | 日常任务 | 评审任务 |
| --- | --- | --- |
| `codex` | 省略 `-m` 时使用本机 Codex 默认模型（当前旗舰为 `gpt-6.3-astra`，`-e medium`） | `-e high`（需要 500K 大上下文、更省额度或 `ultrafast` 时可显式 `-m gpt-6.2-sol`；`-e ultra`/`-e persistent` 仅在明确要求时启用） |
| `claude` | `opus`（`-e medium`） | `opus`（`-e high`） |
| `qoder` | `DeepSeek-Flash`（默认 `-e high`） | `DeepSeek-Flash`（`-e high`，也可显式 `-m MiniMax-M4` / `-m Step-5`） |
| `kimi` | 省略 `-m` 时读取 `~/.kimi-code/config.toml` 的 `default_model` | 显式传 `-m <alias>` |
| `devin` | `swe-2-1-high` | `swe-2-1-high`（或显式传 `-m <model>`） |
| `minimax` | 省略 `-m` 时使用本机 `mcode` 默认模型（如 `minimax/MiniMax-M4`，`-e medium`） | `-e high`（支持 `low`/`medium`/`high`/`xhigh`/`max`；`xhigh` 耗时长，并发启动时若符合下文的 SQLite 锁条件，运行器会自动重试一次） |
| `pi` | 省略 `-m` 和 `-e` 时，由 Pi 选择模型和推理力度 | 沿用日常默认值，可用 `-m provider/id[:thinking]` 和 `-e` 覆盖 |
| `opencode` | 省略 `-m` 和 `-e` 时，由 OpenCode 选择模型和 variant | 沿用日常默认值，可用 `-m provider/model[#variant]` 覆盖 |
| `agy` | `gemini-4-neon-high`（仅传 `-e <level>` 时自动切为 `gemini-4-neon` + `--effort`） | `gemini-4-neon-high`（或显式传 `-m <slug>`） |

Codex 的 `service_tier` 默认保持 `default`，不建议使用 `fast`/`ultrafast`（且 `ultrafast` 仅部分模型如 `gpt-6.2-sol` 支持），除非用户明确要求。运行器默认**不设硬超时**，通常应省略 `--timeout` 让任务自然跑完（需要关注进度时用宿主后台通知巡检即可），避免紧超时在收尾阶段打断正在执行的 worker。

## 后端能力矩阵

| 后端 | `--ephemeral` | `--fork` | 配置隔离（默认） | 原生 diff 评审 |
| --- | --- | --- | --- | --- |
| `codex` | ✅ | ✅ | ✅ `--ignore-user-config` | ✅ `--base`/`--commit`/`--uncommitted` |
| `claude` | ✅（不可与 `--resume`/`--fork` 组合） | ✅ | ✅ 仅项目配置（默认关闭 MCP） | ❌ |
| `qoder` | ✅（同上） | ✅ | ✅ 仅项目配置（默认关闭 MCP） | ❌ |
| `kimi` | ❌ | ✅ 自动解析新会话 ID | ❌ 沿用用户配置 | ❌ |
| `devin` | ❌ | ❌ | ❌ 沿用用户配置 | ❌ |
| `minimax` | ❌ | ❌ | ❌ 沿用用户配置 | ❌ |
| `pi` | ✅ `--no-session` | ✅ 自动解析新会话 ID | ❌ 沿用用户配置 | ❌ |
| `opencode` | ✅ `--archived`（保留归档） | ✅ 记录新的 `sessionID` | ❌ 沿用用户配置 | ❌ |
| `agy` | ❌ | ❌ | ❌ 沿用用户配置 | ❌ |

Pi 的 `-e` 映射到 Pi CLI 的 `--thinking`，支持 `off`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`。运行器的 `--thinking <auto|on|off>` 控制进度中的推理预览。Pi 的 `--resume` 和 `--fork` 接受会话 ID 或 JSONL 路径。按路径续跑时，文件必须有有效的会话头，且其中的工作目录必须与 `-C` 一致。跨目录时用 `--fork` 创建分支会话。省略 `--review` 续跑或分叉时，运行器会恢复 Pi 的读、写、编辑和 shell 工具。

OpenCode 将 `-m provider/model -e <effort>` 合并为 `--model provider/model#<effort>`。`-e` 支持 `low`、`medium`、`high`、`xhigh` 和 `max`，必须配合显式的 `-m` 使用，且模型参数中不能已有 `#variant`。运行器通过标准输入传递提示词，以 `--auto` 自动批准未被显式拒绝的权限，并在 `--thinking off` 以外的模式请求推理事件。

`--ephemeral` 与 `--resume`/`--fork` 互斥，且不会写入 `sid`。OpenCode 将会话归档并从默认列表隐藏，归档仍保存在 OpenCode 中。`kimi`/`devin`/`minimax`/`agy` 会在启动前拒绝此选项。Devin 从 `sessions.db` 读取事件，优先保存已确认会话主链中本轮的最终答复。数据库不可用、本轮归属不清或缺少最终文本时，改用清理过 ANSI 控制序列的 stdout，并记录原因。

Claude 和 Qoder 通过 `--setting-sources project,local --strict-mcp-config` 保留项目和本地设置，禁用未配置的 MCP 服务器。

## 常用命令

### 如何委派

[主入口](SKILL.md) 说明了如何选择运行方式。按任务需要查阅[探索与诊断](references/explore.md)、[审查与取舍](references/review.md)、[实现与续跑](references/implement.md)或[后端参数](references/backends.md)。这些说明供主 Agent 判断，运行器不会把整套指南追加到提示词里。

征求独立意见时，保留用户原本的问题，提供 Worker 无法自行获知的背景。分清哪些要求已经确定，哪些选择仍然开放。

```bash
python3 scripts/run_worker.py claude -C "$repo" --review <<'EOF'
我们在考虑给历史存档加索引。方案在 docs/plan.md，实际查询记录在 examples/queries.csv。
结合现有项目，你觉得值得做吗？我们尤其关心迁移对老用户的影响。
EOF
```

### 审查并就地修复

只有用户已授权修改时，才用普通可写模式做审查和修复。对同一工作区，同时只能有一个写入者，包括主 Agent。

```bash
python3 scripts/run_worker.py claude -C "$repo" <<'EOF'
请对照 main 审查这次保存草稿的改动。结合用户实际会遇到的损失、长期维护成本和回归风险，
在本地修复值得处理的问题，验证受影响的行为，说明还存在哪些风险。
EOF
```

只读审查结束后，由主 Agent 判断哪些发现成立、哪些值得修、哪些会阻塞合并。罕见的数据丢失值得追查。为极少见的排版差异维护一套新引擎，可能得不偿失。

修复后核对差异和必要检查。再开一轮前，想清楚剩下的风险，以及新的证据会怎样改变决定。如果只剩低价值建议，就说明取舍和未验证项，结束审查。

### 只读调查与评审

用 `--review` 做只读线上排查、开放方案讨论、并行多模型评审或发版前终审。自定义评审需要提示词，运行器会自动保留通用安全底线（禁止擅自提交、访问凭证、安装依赖或在仓内写报告）并追加只读边界（禁止改仓库文件/临时产物，线上仅允许只读查询）。**普通自定义 `--review` 默认保留完整工具与网络访问能力**（`protection=prompt`，便于查线上日志或只读接口）；需要 OS/工具级物理只读隔离时再加 `--strict-read-only`。启动摘要会显示当前的只读保障级别：

| 级别 | 触发方式与后端 | 保障范围 |
| --- | --- | --- |
| `prompt` | 所有后端的普通自定义 `--review` | 保留完整工具/网络能力，依赖提示词（OpenCode 附带 `--agent plan`）约束只读，仍存在工具写入能力 |
| `sandbox` | Codex + `--strict-read-only`，或 Codex 原生目标（`--base`/`--commit`/`--uncommitted`） | 使用 `--sandbox read-only -c approval_policy=never`，强制文件系统只读与网络受限，并要求输出在仓库外 |
| `tools` | Pi + `--strict-read-only` | 只开放 `read`、`grep`、`find` 和 `ls`，离线并禁用扩展与 MCP，执行启动写入预检，并要求输出在仓库外 |

严格模式（`--strict-read-only`）仅允许 Codex 和 Pi，要求同时指定 `--review` 或 Codex 原生目标（`--base`、`--commit`、`--uncommitted`），要求输出目录和报告都在工作区外，并拒绝指向仓库内的链接及已有多重硬链接的输出文件（Codex 原生目标本身也默认强制执行仓外输出校验与只读沙盒）。原生目标不接受提示词，`--base` 和 `--commit` 不能传空值或纯空白。

Pi 严格模式评审会跳过启动包安装，并在检测到 `.pi/commands` 待迁移、`.pi/settings.json` 锁文件风险或仓内配置/会话目录时提前拦截（会话目录在仓内时可加 `--ephemeral` 或移到仓外）。

OpenCode 评审使用 `--agent plan`，同时在提示词中禁止写入计划文件以及通过 shell 或其他工具修改文件。评审仍沿用用户配置，并使用 `--auto` 自动批准未被明确拒绝的权限；这些提示不能保证只读。需要在文件系统层面强制只读时，请使用操作系统沙箱。

```bash
# Codex 原生 diff 评审
python3 scripts/run_worker.py codex -C "$repo" --strict-read-only --base main

# 自定义评审提示词
python3 scripts/run_worker.py qoder -C "$repo" --review <<'EOF'
检查 `git diff main...HEAD`，说明触发条件、预期依据和实际影响。追查重要的新线索，区分阻塞项与可选建议。
EOF
```

### 续跑与分叉

OpenCode 的 `--review`、`--resume` 和 `--fork` 三选一。续跑和分叉显式选择 `build`，以便从 `plan` 评审继续执行修改。分叉后的 `sid` 来自新会话发出的 `sessionID`。普通新建任务沿用 OpenCode 配置中的默认代理。若 ID 格式有效但会话不存在，OpenCode 会在续跑时新建空会话，分叉时则报错。

`--resume` 和 `--fork` 都会进入可写模式。继续只读调查时，另开同等保护的评审。分叉会话不会创建独立工作区。

获准修复后，若原会话上下文仍然有用、已有可复用的 `sid`，可以沿用同一后端。先确认旧进程已经退出，检查当前差异，保留其他人的改动。重传用户指定的非默认模型、推理力度和服务档位。Codex 原生 diff 评审可能记录主会话 ID，续跑时请说明已采纳的发现。

```bash
# $d 指向先前的 Qoder 评审目录。本次省略 -d，为新日志另建目录。
python3 scripts/run_worker.py qoder -C "$repo" --resume "$(cat "$d/sid")" <<'EOF'
这次已获准修改本地代码。请修复上次发现的已删除标签重新出现的问题，验证第二次保存的结果和旧项目兼容性。
EOF
```

## 输出文件

用 `-d` 指定输出目录，用 `--output`（同 `-o`、`--out-file`）覆盖报告路径。报告路径须与下表中的其他运行记录分开。`--timeout <秒数>` 接受正数，达到时限时终止运行并标记为超时。

| 文件 | 说明 |
| --- | --- |
| `out.md` | 成功时为最终报告。失败时可能只有部分输出，请先读失败摘要 |
| `result.json` | 本轮机器可读结果，不包含提示词、报告正文、原始错误、路径或会话 ID |
| `events.jsonl` | 后端原始事件流 |
| `failure.md` | 失败摘要（缺失后端二进制时除外），含退出码、状态、进度、会话 ID、日志尾部、下一步，以及可用时的最后输出摘录（最多 2048 字节） |
| `stderr.log` | 后端 stderr，深入排查时与 `events.jsonl` 一起查看 |
| `sid` | 已确认的会话 ID，用于 `--resume`/`--fork`。Pi 只在找到磁盘会话文件后写入，按路径续跑时保存规范绝对路径。 |
| `exit` | 最终退出码 |

九个后端都必须正常结束、没有未恢复的结构化错误，且已保存本轮非空最终报告，才会返回 `0`。只有进度、工具调用或推理内容时不能作为最终报告。续跑时请以本轮经确认的 `sid` 文件为准，传入或预生成的 ID 本身不能证明会话存在。

运行器在收尾时写入 `result.json`。参数校验失败或 `--doctor` 不生成运行记录。文件包含 `backend`、`mode`（`exec`、`review`、`resume`、`fork`）、`effort`、`review_protection`（非评审时为 `null`）、`status`（`success`、`failed`、`timeout`、`canceled`）、`exit_code`、`failure_kind`、`steps`、`elapsed_seconds`、`work_started`、`session_confirmed`、`report_complete` 和 `report_source`。例如 Devin 的来源为 `sqlite` 或 `stdout`，缺少最终答复时可通过 `failure_kind=missing_report` 识别。判断超时请看 `status`，后端自身也可能返回 `124`。

MiniMax 仅在新任务启动时以 `4` 退出、明确出现 SQLite 锁错误、尚未工作且未确认会话时，随机等待 0.5–1.5 秒后重试一次。取消、超时或续跑均不重试。`result.json` 的 `startup_busy` 和 `startup_retried` 分别标记启动锁和实际重试，两次尝试共用日志和硬时限。

终端进度和 `failure.md` 会遮盖常见凭证格式，原始日志和报告仍可能包含敏感信息。超时摘要会注明最后有效进展距终止的时间。长任务中断后先核对工作区与最后输出，再省略 `--timeout`，用精简交接启动新会话。

运行结束后会删除临时提示词文件。macOS 和 Linux 将文件保存在输出目录中，权限为 `0600`。Windows 将文件保存在用户临时目录下的独立目录中。

隔离模式若遇到认证、连接或 provider 错误，受沙箱保护的评审或尚未开始工作且未确认会话的任务可以直接加 `--include-user-config` 重试。写任务和 `prompt` 评审已有进度（包括已启动但未完成的工具调用）或已确认会话时，先读 `failure.md` 并检查工作区。重新评审时保留 `--review`，直接 `--resume` 会进入可写模式。

## 环境变量与本地配置

显式指定 `--ignore-user-config` 仅适用于 Codex、Claude 和 Qoder。`--skip-git-repo-check` 仅适用于 Codex。Kimi 和 Devin 不支持 `-e`。这些不支持的组合会在启动前报错。

运行 `python3 scripts/run_worker.py --doctor` 检查本机配置、CLI 路径与版本，以及 Codex provider 检测结果。加上后端名（如 `--doctor codex`）可单独检查。自检还会列出当前检测到的嵌套宿主变量名，无需提示词或模型调用。

版本探测和任务启动使用相同的环境规则。运行器为 Qoder 子进程移除 `QODER_AGENT_SDK_ENTRYPOINT`，为 Claude 子进程移除 `CLAUDECODE`、`CLAUDE_CODE_ENTRYPOINT` 和 `CLAUDE_CODE_SESSION_ID`。这些规则也适用于 `--include-user-config`，认证变量仍会传给子进程。

| 变量 / 配置 | 作用 |
| --- | --- |
| `~/.config/agent-worker/config.json` | 可选本地配置。`allowed_backends` 限制可调用的后端，`include_user_config` 控制用户配置隔离。 |
| `AGENT_WORKER_ALLOWED` | 逗号分隔的后端白名单（如 `codex,qoder`，传 `*` 放行全部），优先级高于配置文件 |
| `AGENT_WORKER_CONFIG` | 覆盖配置文件路径。显式指定的文件不存在时会报错，传空字符串可关闭配置加载。 |
| `AGENT_WORKER_INCLUDE_USER_CONFIG` | 覆盖文件中的 `include_user_config`。`1`、`true`、`all`、`*` 保留所有后端的用户配置。`0`、`false`、`none` 强制隔离。后端列表（如 `codex,claude`）仅为列出的后端保留用户配置。 |
| `AGENT_WORKER_<BACKEND>_BIN` | 覆盖后端可执行文件路径，如 `AGENT_WORKER_CODEX_BIN` |
| `AGENT_WORKER_DEVIN_DB` | 覆盖 Devin 会话数据库路径（默认 `~/.local/share/devin/cli/sessions.db`） |

单次运行可用 `--include-user-config` 保留用户配置，或用 `--ignore-user-config` 强制隔离。这两个选项互斥，优先级高于环境变量和配置文件。配置文件中，`"include_user_config": true` 保留所有后端的用户配置，`false` 强制隔离并关闭自动检测，`["codex", "claude"]` 为列出的后端保留用户配置。未列出的 Codex 仍可触发自动检测。Kimi、Devin、MiniMax、Pi、OpenCode 和 Antigravity 始终保留用户配置。Pi 保留 `PI_CODING_AGENT_DIR` 和 `PI_CODING_AGENT_SESSION_DIR`，并清理由父 Pi 会话注入的会话和模型变量。Antigravity 清理父会话注入的 `ANTIGRAVITY_AGENT`、`ANTIGRAVITY_CONVERSATION_ID`、`ANTIGRAVITY_TRAJECTORY_ID`、`ANTIGRAVITY_PROJECT_ID` 和 `ANTIGRAVITY_SOURCE_METADATA`。

当没有显式设置 Codex 的配置模式时，运行器检查 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）。顶层 `profile` 选中的 `[profiles.<name>]` 可以覆盖顶层的 `model_provider` 和 `openai_base_url`。生效配置若指定非 `openai` 的 provider、非空 `openai_base_url`，或在 `[model_providers.openai]` 中覆盖 `base_url`、`env_key` 等设置，运行器会提示已自动保留用户配置，并继续显式设置推理力度、服务档位和简洁推理摘要。

## 测试

```bash
python3 -m compileall -q -f scripts tests
python3 tests/run_parallel.py
```

并行测试通过独立进程隔离环境变量、标准流和工作目录。需要按顺序调试时可用 `python3 -m unittest discover -s tests -v`。测试使用模拟 CLI 和临时 SQLite 数据库，不调用真实模型。CI 在 Linux、macOS 和 Windows 上分别测试 Python 3.10 和 3.13，最低支持版本 3.9 不在当前矩阵内。

## 目录结构

```text
agent-worker/
├── SKILL.md                 # 技能说明（供主机 Agent 阅读）
├── references/
│   ├── explore.md           # 开放探索与故障诊断
│   ├── review.md            # 审查、修复取舍与结束条件
│   ├── implement.md         # 实现、续跑和验证
│   └── backends.md          # 后端参数、会话与恢复细节
├── assets/
│   └── cover.png            # README 封面（来自 LiuShengyu-Tech/chatgpt-desktop-mcp，MIT）
├── scripts/
│   ├── run_worker.py        # 唯一 CLI 入口、参数校验与调度
│   ├── config.py            # 后端能力、可执行文件与配置检测
│   ├── runtime.py           # 子进程、信号与管道
│   ├── reporting.py         # 进度、运行记录与报告验收
│   └── backends/            # 八个适配模块，Claude 与 Qoder 共用一个
├── tests/
│   ├── run_parallel.py      # 并行运行 unittest 用例
│   └── test_run_worker.py   # 端到端单元测试
├── README.md
├── README.en.md
├── LICENSE
└── .gitignore
```

## 许可

MIT，见 [LICENSE](LICENSE)。

封面图片 `assets/cover.png` 来自 [LiuShengyu-Tech/chatgpt-desktop-mcp](https://github.com/LiuShengyu-Tech/chatgpt-desktop-mcp)（MIT）。
