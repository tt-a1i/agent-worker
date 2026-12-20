<div align="center">

<p align="center"><img src="assets/cover.png" alt="agent-worker cover" width="640"></p>

# agent-worker

**让任意宿主 AI Agent（Claude Code、Codex、Antigravity、Cursor 等）统一调度本机 `codex` / `claude` / `qoder` / `kimi` / `devin` / `minimax` / `pi` / `opencode` / `agy` / `dsh` 作为受控后台 Worker 与交叉审查员。**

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

- **统一入口**：`scripts/run_worker.py <backend> ...`，十个后端共享同一套参数与输出约定。
- **实时进度**：用 `[note]`、`[thought]`、`[edit]`、`[test]`、`[agent]` 和 `[hb]` 标记说明、推理预览、文件改动、测试、子代理和心跳。
- **原始日志隔离、宿主上下文精简**：退出码为 0 时只需读取摘要中显示的报告路径；原始事件、stderr、会话 ID、退出码分别落盘便于排障。
- **会话复用**：支持 `--resume` 续跑与 `--fork` 分叉（Devin / MiniMax / AGY / DSH 不支持 fork，Kimi 会自动解析分叉后新会话 ID）。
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
  - `dsh-tui`（dsh-TUI，需配合 `@deepseek-ai/dsh`；已验证 `dsh-tui run` + DSH `0.2.1-rc.5` 及原生回退 + DSH `0.2.2-rc.1`。也可通过 `AGENT_WORKER_DSH_BIN` 指定路径）
- 在 `PATH` 和常见安装位置查找可执行文件，包括 Windows 上由 npm 安装的批处理脚本。也可用对应后端的环境变量指定路径。

## 快速开始

```bash
git clone https://github.com/tt-a1i/agent-worker.git
python3 agent-worker/scripts/run_worker.py codex -C /path/to/repo <<'EOF'
修复 tests/test_parser.py 中的失败用例；先复现，再最小改动修复，并只运行相关测试。
在最终回复中报告实际执行的验证命令、特殊的工具链或环境路径、未验证项和超出任务范围的改动。运行器会自动保存最终回复，请勿在仓库中创建报告文件。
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
| `dsh` | 省略 `-m` 和 `-e` 时使用 DSH `agent-default-model` | 沿用日常默认值，可用 `-m provider/model` 和 `-e`（需配合 `-m`）覆盖 |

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
| `dsh` | ❌ | ❌ | ❌ 沿用用户配置 | ❌ |

Pi 的 `-e` 映射到 Pi CLI 的 `--thinking`，支持 `off`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`。运行器的 `--thinking <auto|on|off>` 控制进度中的推理预览。Pi 的 `--resume` 和 `--fork` 接受会话 ID 或 JSONL 路径。按路径续跑时，文件必须有有效的会话头，且其中的工作目录必须与 `-C` 一致。跨目录时用 `--fork` 创建分支会话。省略 `--review` 续跑或分叉时，运行器会恢复 Pi 的读、写、编辑和 shell 工具。

OpenCode 将 `-m provider/model -e <effort>` 合并为 `--model provider/model#<effort>`。`-e` 支持 `low`、`medium`、`high`、`xhigh` 和 `max`，必须配合显式的 `-m` 使用，且模型参数中不能已有 `#variant`。运行器通过标准输入传递提示词，以 `--auto` 自动批准未被显式拒绝的权限，并在 `--thinking off` 以外的模式请求推理事件。

dsh（dsh-TUI）的 `-m` 须为 `provider/model`（按首个 `/` 拆分，支持 `openrouter/anthropic/claude` 这类多段模型 ID）。`-e` 支持 `off`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`，必须配合 `-m` 使用；运行器通过临时 `--patch` 覆盖 `agent-default-model`，运行结束后删除（模型未声明 `reasoningEfforts` 时 DSH 会报 `UNSUPPORTED_REASONING_EFFORT`）。`dsh-tui run` 目前仅验证 DSH `0.2.0-rc.2` 和 `0.2.1-rc.2`–`0.2.1-rc.5`；遇到未验证的运行时（如 `0.2.2+` / `0.3.0`）会在任务开始前以 `ADAPTER_UNAVAILABLE` 退出，运行器自动回退到原生 `dsh --profile headless`；与 MiniMax 重试一样，`events.jsonl` 和 `stderr.log` 保留两次尝试的记录。`--review` 使用 `--permission-mode read-only`（`protection=prompt`，不支持 `--strict-read-only`）。`--resume <sid>` 仅支持同一物理工作目录下无 agent preset 或子代理来源的根会话（TUI 默认 `standard` preset 创建的会话无法无头续跑）。

`--ephemeral` 与 `--resume`/`--fork` 互斥，且不会写入 `sid`。OpenCode 将会话归档并从默认列表隐藏，归档仍保存在 OpenCode 中。`kimi`/`devin`/`minimax`/`agy`/`dsh` 会在启动前拒绝此选项。Devin 从 `sessions.db` 读取事件，优先保存已确认会话主链中本轮的最终答复。数据库不可用、本轮归属不清或缺少最终文本时，改用清理过 ANSI 控制序列的 stdout，并记录原因。

Claude 和 Qoder 通过 `--setting-sources project,local --strict-mcp-config` 保留项目和本地设置，禁用未配置的 MCP 服务器。

## 常用命令

### 执行任务

```bash
python3 scripts/run_worker.py claude -C "$repo" -m opus -e medium <<'EOF'
<目标、已知复现步骤/错误/路径、验证期望、提交停止点>
EOF
```

### 审查并就地修复（Review-and-Fix）

主 Agent 在委派代码审查或修复时，根据任务把相关判断原则直接写进 Worker 提示词。运行器不自动追加这些原则。

单分支实现完成后，默认交给不同后端的常规主力模型（`-e medium` 即可；架构大改、高风险核心改动或发版前终审再升级旗舰模型与 `-e high`），在普通可写模式下运行。

鼓励追查意外发现，先弄清触发条件、受影响的用户和违反的约定。测试能复现某种行为，还要核对测试要求的结果是否有依据。

决定是否动手时，权衡实际影响、实现复杂度、长期维护成本和回归风险。极少发生的数据丢失也值得优先处理。若只为兼容罕见且影响很小的输入就要维护一套新解析器，可以保留现状，说明取舍。涉及扩大产品支持范围时，先提出决策点，遵守原有写入权限。

修复后用默认工具链运行受影响的检查并复核差异，多版本和跨平台矩阵留给 CI。如果新证据指向更广泛的问题，继续追查。必要检查通过、没有遗留阻塞项，且再审一轮很难改变交付判断时，即使还有建议也可以结束。说明剩余风险和未验证项。

### 只读调查与评审

用 `--review` 做只读线上排查、开放方案讨论、并行多模型评审或发版前终审。自定义评审需要提示词，运行器会自动保留通用安全底线（禁止擅自提交、访问凭证、安装依赖或在仓内写报告）并追加只读边界（禁止改仓库文件/临时产物，线上仅允许只读查询）。**普通自定义 `--review` 默认保留完整工具与网络访问能力**（`protection=prompt`，便于查线上日志或只读接口）；需要 OS/工具级物理只读隔离时再加 `--strict-read-only`。启动摘要会显示当前的只读保障级别：

| 级别 | 触发方式与后端 | 保障范围 |
| --- | --- | --- |
| `prompt` | 所有后端的普通自定义 `--review` | 保留完整工具/网络能力，依赖提示词（OpenCode 附带 `--agent plan`，dsh 附带 `--permission-mode read-only`）约束只读，仍存在工具写入能力 |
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

方案评审结束，或多模型并行审查后选定了一份结论，如果该轮输出目录中已有 `sid`，且上下文仍然精简，可以用同一后端在同一工作区直接续跑，减少重复读代码。续跑时省略 `--review`，并在新提示词中明确解除上轮只读限制。Codex 自定义评审会保留工具读取记录。Codex 原生 diff 评审在独立审查线程中运行，续跑的主会话可复用其结论。

```bash
# 将 $d 设为被采纳的 Qoder 评审的输出目录，本次省略 -d 以生成新的日志。
python3 scripts/run_worker.py qoder -C "$repo" --resume "$(cat "$d/sid")" <<'EOF'
解除上轮只读限制，转为可写修复。请就地修复以下已采纳的问题，并运行受影响的验证。
<列出已采纳的问题，以及评审后改动过的文件>
EOF

# 分叉出另一条路线（后端需与取得 sid 的后端一致）
python3 scripts/run_worker.py qoder -C "$repo" --fork "$(cat "$d/sid")" <<'EOF'
尝试另一种实现方案……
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

十个后端都必须正常结束、没有未恢复的结构化错误，且已保存本轮非空最终报告，才会返回 `0`。只有进度、工具调用或推理内容时不能作为最终报告。续跑时请以本轮经确认的 `sid` 文件为准，传入或预生成的 ID 本身不能证明会话存在。

运行器在收尾时写入 `result.json`。参数校验失败或 `--doctor` 不生成运行记录。文件包含 `backend`、`mode`（`exec`、`review`、`resume`、`fork`）、`effort`、`review_protection`（非评审时为 `null`）、`status`（`success`、`failed`、`timeout`、`canceled`）、`exit_code`、`failure_kind`、`steps`、`elapsed_seconds`、`work_started`、`session_confirmed`、`report_complete` 和 `report_source`。例如 Devin 的来源为 `sqlite` 或 `stdout`，缺少最终答复时可通过 `failure_kind=missing_report` 识别。判断超时请看 `status`，后端自身也可能返回 `124`。

MiniMax 仅在新任务启动时以 `4` 退出、明确出现 SQLite 锁错误、尚未工作且未确认会话时，随机等待 0.5–1.5 秒后重试一次。取消、超时或续跑均不重试。`result.json` 的 `startup_busy` 和 `startup_retried` 分别标记启动锁和实际重试，两次尝试共用日志和硬时限。

终端进度和 `failure.md` 会遮盖常见凭证格式，原始日志和报告仍可能包含敏感信息。超时摘要会注明最后有效进展距终止的时间。长任务中断后先核对工作区与最后输出，再省略 `--timeout`，用精简交接启动新会话。

运行结束后会删除临时提示词文件。macOS 和 Linux 将文件保存在输出目录中，权限为 `0600`。Windows 将文件保存在用户临时目录下的独立目录中。

隔离模式若遇到认证、连接或 provider 错误，受沙箱保护的评审或尚未开始工作且未确认会话的任务可以直接加 `--include-user-config` 重试。写任务和 `prompt` 评审已有进度（包括已启动但未完成的工具调用）或已确认会话时，先读 `failure.md` 并检查工作区。重新评审时保留 `--review`，直接 `--resume` 会进入可写模式。

## 环境变量与本地配置

显式指定 `--ignore-user-config` 仅适用于 Codex、Claude 和 Qoder。`--skip-git-repo-check` 仅适用于 Codex。Kimi 和 Devin 不支持 `-e`，dsh 的 `-e` 需配合 `-m provider/model` 使用。这些不支持的组合会在启动前报错。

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

单次运行可用 `--include-user-config` 保留用户配置，或用 `--ignore-user-config` 强制隔离。这两个选项互斥，优先级高于环境变量和配置文件。配置文件中，`"include_user_config": true` 保留所有后端的用户配置，`false` 强制隔离并关闭自动检测，`["codex", "claude"]` 为列出的后端保留用户配置。未列出的 Codex 仍可触发自动检测。Kimi、Devin、MiniMax、Pi、OpenCode、Antigravity 和 dsh 始终保留用户配置。Pi 保留 `PI_CODING_AGENT_DIR` 和 `PI_CODING_AGENT_SESSION_DIR`，并清理由父 Pi 会话注入的会话和模型变量。Antigravity 清理父会话注入的 `ANTIGRAVITY_AGENT`、`ANTIGRAVITY_CONVERSATION_ID`、`ANTIGRAVITY_TRAJECTORY_ID`、`ANTIGRAVITY_PROJECT_ID` 和 `ANTIGRAVITY_SOURCE_METADATA`。dsh 清理父会话注入的 `DSH_SESSION_ID`、`DSH_PTY_SESSION_ID`、`DSH_SHELL`、`DSH_PROFILE`、`DSH_PROFILE_DIR`、`DSH_TUI_RESUME_SESSION`、`DSH_TUI_BACKEND`、`DSH_TUI_PRESET`、`DSH_TUI_PROFILE`、`DSH_TUI_WORKSPACE_TARGET` 和 `DSH_TUI_RESTART_CHILD`，保留 `DSH_HOME` 和 `DSH_TUI_CLI_DSH_BIN`。

当没有显式设置 Codex 的配置模式时，运行器检查 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）。顶层 `profile` 选中的 `[profiles.<name>]` 可以覆盖顶层的 `model_provider` 和 `openai_base_url`。生效配置若指定非 `openai` 的 provider、非空 `openai_base_url`，或在 `[model_providers.openai]` 中覆盖 `base_url`、`env_key` 等设置，运行器会提示已自动保留用户配置，并继续显式设置推理力度、服务档位和简洁推理摘要。

## 测试

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile scripts/*.py scripts/backends/*.py tests/*.py
```

测试使用临时 mock 可执行文件与临时 SQLite 数据库，不会调用真实模型。CI 在 Linux、macOS 和 Windows 上分别测试 Python 3.10 和 3.13，最低支持版本 3.9 不在当前矩阵内。

## 目录结构

```text
agent-worker/
├── SKILL.md                 # 技能说明（供主机 Agent 阅读）
├── references/
│   └── backends.md          # 后端参数、会话与恢复细节
├── assets/
│   └── cover.png            # README 封面（来自 LiuShengyu-Tech/chatgpt-desktop-mcp，MIT）
├── scripts/
│   ├── run_worker.py        # 唯一 CLI 入口、参数校验与调度
│   ├── config.py            # 后端能力、可执行文件与配置检测
│   ├── runtime.py           # 子进程、信号与管道
│   ├── reporting.py         # 进度、运行记录与报告验收
│   └── backends/            # 九个适配模块，Claude 与 Qoder 共用一个
├── tests/
│   └── test_run_worker.py   # 端到端单元测试
├── README.md
├── README.en.md
├── LICENSE
└── .gitignore
```

## 许可

MIT，见 [LICENSE](LICENSE)。

封面图片 `assets/cover.png` 来自 [LiuShengyu-Tech/chatgpt-desktop-mcp](https://github.com/LiuShengyu-Tech/chatgpt-desktop-mcp)（MIT）。
