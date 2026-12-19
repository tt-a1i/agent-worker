#!/usr/bin/env python3
"""Unified worker runner: stream progress from coding CLIs and save reports to out.md."""
from __future__ import annotations

import argparse
import math
import os
import pathlib
import platform
import re
import sys
import time

# Direct script launches put scripts/ rather than its parent on sys.path.
if not __package__:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from scripts.backends.agy import run_agy
from scripts.backends.claude_like import run_claude_like
from scripts.backends.codex import run_codex
from scripts.backends.devin import run_devin
from scripts.backends.kimi import run_kimi
from scripts.backends.minimax import run_minimax
from scripts.backends.opencode import run_opencode
from scripts.backends.pi import run_pi
from scripts.config import (
    AGY_EFFORTS, BACKENDS, BACKEND_SPECS, OPENCODE_EFFORTS, PI_EFFORTS, WINDOWS,
    _BackendNotFound, _missing_bin_message, allowed_backends, detect_codex_provider, load_local_config,
    resolve_bin, resolve_user_config,
)
from scripts.reporting import Ctx, UI, finish_run, log_error, safe_print, write_report
from scripts.runtime import nested_host_env_keys, probe_version, read_stdin_nonblocking

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
READ_ONLY_REVIEW = (
    "这是只读审查。禁止创建、修改或删除仓库中的任何文件，也禁止创建、修改或删除快照或临时产物。"
    "如涉及线上环境、数据库、接口或远程主机，仅允许只读查询，严禁任何写操作或变更状态。"
    "只做只读检查，并在最终回复中报告发现。"
)
READ_ONLY_REVIEW_EN = (
    "This is a read-only review. Do not create, modify, or delete any files, snapshots, or temporary artifacts "
    "in the repository. For any live services, databases, APIs, or remote hosts, use read-only queries only "
    "and never mutate state. Inspect only and report your findings in your final response."
)


# --review also covers brainstorming and operations. Match likely coding briefs
# near the start of a prompt and allow explicit routing.
CODE_TASK = re.compile(
    r"代码审查|代码评审|(?:审查|评审|review)\s*(?:一下)?(?:这个|这次|本次|当前|这段)?\s*(?:代码|改动|变更|分支|提交|补丁|PR|diff)"
    r"|修复|修(?:一下|好)?\s*(?:这个|该)?\s*(?:bug|缺陷|回归)"
    r"|\b(?:code[ -]review|review(?:ing)? (?:the |this |my |current |these )*(?:code|diff|pr|pull request|patch|branch|changes|commit)\b"
    r"|fix(?:ing)?|debug(?:ging)?)\b",
    re.IGNORECASE,
)
CODE_GUIDANCE = (
    "审查或修复代码时，可以追查意外发现。核实触发条件、预期行为和用户影响，权衡修复复杂度、长期维护成本和回归风险。"
    "低频但后果严重的问题也值得重视。收益有限时可以建议暂不修复并说明原因。遵守原有任务范围和权限。"
)
CODE_GUIDANCE_EN = (
    "When reviewing or fixing code, follow unexpected leads. Check triggers, expected behavior and user impact. "
    "Weigh harm, including rare severe failures, against complexity, maintenance cost and regression risk. "
    "Explain when leaving a defect alone is reasonable. Respect the original scope and permissions."
)


def positive_seconds(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a finite number of seconds greater than zero")
    return value


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=f"Run a local coding CLI ({'/'.join(BACKENDS)}) with live progress and isolated logs."
    )
    ap.add_argument("backend", nargs="?", choices=BACKENDS, help="Worker backend to run or diagnose")
    ap.add_argument("--code-judgment", choices=("auto", "on", "off"), default="auto",
                    help="Append code review and repair guidance to custom prompts (default: auto)")
    ap.add_argument("--doctor", action="store_true", help="Check configuration and CLI versions without running a task")
    ap.add_argument("-C", "-w", "--cd", "--cwd", dest="repo", default=".", help="Target repository / working directory")
    ap.add_argument("-d", "--out-dir", default="", help="Output directory (defaults to a new directory in the system temp folder)")
    ap.add_argument("-o", "--out-file", "--output", default="", help="Override final report path (defaults to <out-dir>/out.md)")
    ap.add_argument("--timeout", type=positive_seconds, metavar="SECONDS",
                    help="Optional hard time limit in seconds (omit by default to avoid cutting active runs short)")
    ap.add_argument("-m", "--model", default="", help="Model (backend-aware defaults when omitted)")
    ap.add_argument("-e", "--effort", help="Reasoning effort (OpenCode requires -m without #variant)")
    ap.add_argument("--tier", default="default", help="Codex service_tier (keep default unless user explicitly asks)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("-r", "--resume", default=None, metavar="SID", help="Resume an existing session (Pi also accepts a JSONL path)")
    mode.add_argument("--fork", default=None, metavar="SID", help="Fork an existing session (Pi also accepts a JSONL path)")
    mode.add_argument("--review", action="store_true",
                      help="Read-only investigation, discussion, or review mode (prompt-protected with full tool access; add --strict-read-only for OS/tool isolation)")
    ap.add_argument("--strict-read-only", action="store_true",
                    help="Enforce OS/tool read-only isolation (Codex read-only sandbox or Pi read-only tools) and external outputs")
    target = ap.add_mutually_exclusive_group()
    target.add_argument("--base", help="Codex: review diff against base branch (implies --review)")
    target.add_argument("--commit", help="Codex: review a specific commit SHA (implies --review)")
    target.add_argument("--uncommitted", action="store_true", help="Codex: review uncommitted changes (implies --review)")
    ap.add_argument("--skip-git-repo-check", action="store_true", help="Codex: allow running outside a Git repository")
    user_config = ap.add_mutually_exclusive_group()
    user_config.add_argument("--include-user-config", action="store_true", default=None,
                             help="Keep global user config and MCPs")
    user_config.add_argument("--ignore-user-config", dest="include_user_config", action="store_false",
                             help="Force isolated mode and skip Codex provider detection")
    ap.add_argument("--ephemeral", "--no-session-persistence", dest="ephemeral", action="store_true",
                    help="No reusable session (codex/claude/qoder/pi/opencode only; never with --resume/--fork)")
    ap.add_argument("--thinking", choices=("auto", "on", "off"), default="auto",
                    help="Single-line [thought] preview (codex/claude/qoder/devin/minimax/pi/opencode): "
                         "auto (after 12s without a note or thought), on, or off")
    ap.add_argument("--heartbeat", type=int, default=40,
                    help="Base heartbeat interval in seconds (default 40, backs off to 3x during silence, 0 disables)")
    ap.add_argument("prompt", nargs="?", default="", help="Prompt text (reads UTF-8 stdin if omitted)")
    return ap


def run_doctor(ap, args, cfg_path, config, allowed) -> int:
    print(f"Python {platform.python_version()} · {platform.system()} {platform.machine()}")
    print(f"配置文件: {cfg_path or '已禁用'}")
    print(f"allowed_backends: {', '.join(allowed) or '无'}")
    for backend in (args.backend,) if args.backend else BACKENDS:
        spec = BACKEND_SPECS[backend]
        include = resolve_user_config(ap, backend, args.include_user_config, cfg_path, config)
        provider = detect_codex_provider() if backend == "codex" else ""
        keep_config = not spec.supports_isolation or (bool(provider) if include is None else include)
        config_mode = "保留" if keep_config else "隔离"
        if provider and include is None:
            config_mode += "（自动检测）"
        print(f"{spec.title} · {'已启用' if backend in allowed else '已禁用'} · include_user_config: {config_mode}")
        if backend == "codex":
            print(f"  自定义 provider: {provider or '未检测到'}")
        nested_keys = nested_host_env_keys(backend)
        if nested_keys:
            print(f"  嵌套宿主变量: 已检测到 {', '.join(nested_keys)}（启动时将自动清理）")
        cwd = os.path.abspath(args.repo) if backend in ("claude", "kimi", "devin", "minimax", "pi", "opencode", "agy") else None
        try:
            path = resolve_bin(backend, cwd=cwd)
        except _BackendNotFound:
            print(f"  缺失: 请安装 {spec.title} CLI，并将 {spec.binary} 加入 PATH"
                  f" 或设置 AGENT_WORKER_{backend.upper()}_BIN。")
            continue
        try:
            version = probe_version(path, backend=backend, cwd=cwd)
        except OSError as exc:
            version = f"版本探测失败 ({exc})"
        print(f"  {path} · {version}")
    return 0


def main() -> int:
    if WINDOWS:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    ap = build_parser()
    args = ap.parse_intermixed_args()
    cfg_path, config = load_local_config(ap)
    allowed, allowed_source = allowed_backends(ap, cfg_path, config)
    spec = BACKEND_SPECS.get(args.backend)
    if args.include_user_config is False and spec and not spec.supports_isolation:
        ap.error(f"{args.backend} backend does not support --ignore-user-config")
    if args.effort is not None and spec and not spec.supports_effort:
        ap.error(f"{args.backend} backend does not support -e/--effort")
    if args.skip_git_repo_check and args.backend != "codex":
        ap.error("--skip-git-repo-check is only supported by the codex backend")
    for flag, value in (("--base", args.base), ("--commit", args.commit)):
        if value is not None and not value.strip():
            ap.error(f"{flag} requires a non-empty review target")
    if args.doctor:
        if args.strict_read_only:
            ap.error("--strict-read-only is for reviews, not --doctor")
        if args.prompt:
            ap.error("--doctor does not accept a prompt")
        return run_doctor(ap, args, cfg_path, config, allowed)
    if spec is None:
        ap.error("backend is required unless using --doctor")
    if args.backend not in allowed:
        label = "allowed" if allowed_source == "AGENT_WORKER_ALLOWED" else "allowed_backends"
        ap.error(f"backend '{args.backend}' is disabled by {allowed_source} ({label}: {', '.join(allowed) or 'none'})")
    args.include_user_config = resolve_user_config(ap, args.backend, args.include_user_config, cfg_path, config)

    if args.resume is not None and not args.resume.strip():
        ap.error("--resume requires a non-empty session ID")
    if args.fork is not None and not args.fork.strip():
        ap.error("--fork requires a non-empty session ID")

    fixed_review_target = args.base is not None or args.commit is not None or args.uncommitted
    if fixed_review_target and args.code_judgment == "on":
        ap.error("Native Codex targets do not accept guidance. Use --review with a custom diff prompt.")
    if fixed_review_target and args.backend != "codex":
        ap.error("--base/--commit/--uncommitted are only supported by the codex backend; pass a read-only git diff prompt via stdin instead")
    if (args.resume is not None or args.fork is not None) and fixed_review_target:
        ap.error("--resume/--fork cannot be combined with --base/--commit/--uncommitted (review mode)")
    if not spec.supports_fork and args.fork is not None:
        ap.error(f"{args.backend} backend does not support --fork; use --resume or a fresh run")
    if args.backend != "codex" and args.tier != "default":
        ap.error("--tier is only supported by the codex backend")
    if args.ephemeral and not spec.supports_ephemeral:
        ap.error(f"{args.backend} backend does not support --ephemeral")
    if args.ephemeral and (args.resume is not None or args.fork is not None):
        ap.error("--ephemeral cannot be combined with --resume or --fork")
    if args.backend == "agy" and args.effort is not None and args.effort not in AGY_EFFORTS:
        ap.error(f"agy backend --effort must be one of: {', '.join(AGY_EFFORTS)}")
    if args.backend == "pi" and args.effort and args.effort not in PI_EFFORTS:
        ap.error(f"pi backend --effort must be one of: {', '.join(PI_EFFORTS)}")
    if args.backend == "opencode" and args.effort is not None:
        if args.effort not in OPENCODE_EFFORTS:
            ap.error(f"opencode backend --effort must be one of: {', '.join(OPENCODE_EFFORTS)}")
        if not args.model.strip():
            ap.error("opencode backend --effort requires --model")
        if "#" in args.model:
            ap.error("opencode backend --effort cannot be combined with a #variant in --model")

    is_review = bool(args.review or fixed_review_target)
    if args.strict_read_only:
        if not is_review:
            ap.error("--strict-read-only requires --review, --base, --commit or --uncommitted")
        if spec.review_protection == "prompt":
            ap.error(f"{args.backend} has prompt-only review protection; --strict-read-only requires codex or pi")

    prompt_text = args.prompt
    if not prompt_text and not sys.stdin.isatty():
        if args.backend == "codex" and fixed_review_target:
            prompt_text = read_stdin_nonblocking()
        else:
            prompt_text = sys.stdin.buffer.read().decode("utf-8", errors="replace")

    if fixed_review_target and prompt_text.strip():
        ap.error(
            "--base/--commit/--uncommitted do not accept a prompt; "
            "drop the target flag and state the diff scope in your --review prompt for a custom read-only review"
        )
    if not prompt_text.strip() and not fixed_review_target:
        ap.error("Prompt is required")

    try:
        ctx = Ctx(args, is_review, fixed_review_target)
    except (ValueError, OSError, RuntimeError) as exc:
        ap.error(str(exc))
    ctx.prompt = prompt_text
    ctx.uses_cjk = bool(CJK_RE.search(prompt_text))
    judgment = args.code_judgment == "on" or (
        args.code_judgment == "auto" and bool(CODE_TASK.search(prompt_text.lstrip()[:512]))
    )
    if judgment:
        guidance = CODE_GUIDANCE if ctx.uses_cjk else CODE_GUIDANCE_EN
        ctx.prompt = f"{ctx.prompt.rstrip()}\n\n{guidance}\n"
    if is_review and not fixed_review_target and prompt_text.strip():
        review_notice = READ_ONLY_REVIEW if ctx.uses_cjk else READ_ONLY_REVIEW_EN
        ctx.prompt = f"{ctx.prompt.rstrip()}\n\n{review_notice}\n"
    ui = UI(args.thinking)

    if not os.path.isdir(ctx.repo):
        msg = f"❌ 目标目录不存在或不是目录: {ctx.repo}"
    else:
        msg = ""
        try:
            if ctx.out_file.is_dir():
                msg = f"❌ 输出报告路径不能是目录: {ctx.out_file}"
            else:
                ctx.out_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            msg = f"❌ 无法准备输出报告路径 {ctx.out_file}: {exc}"
    if msg:
        ctx.failure_kind = "preflight"
        log_error(ctx, msg, mode="w")
        return finish_run(ctx, ui, 2)

    effort = f" ({ctx.effort})" if ctx.effort else ""
    start = f"[start] {ctx.backend} {ctx.model or 'default'}{effort}"
    if ctx.backend == "codex" and args.include_user_config is None:
        ctx.auto_provider = detect_codex_provider()
        if ctx.auto_provider:
            ctx.include_user_config = True
            start += f" provider={ctx.auto_provider} user_config=auto"
    if ctx.backend == "codex" and args.tier != "default":
        start += f" tier={args.tier}"
    if ctx.mode != "exec":
        start += f" mode={ctx.mode}"
    if ctx.review_protection:
        start += f" protection={ctx.review_protection}"
    if judgment:
        start += " code_judgment=on"
    if args.strict_read_only:
        start += " strict=true"
    if args.ephemeral:
        start += " ephemeral=true"
    if args.timeout is not None:
        start += f" timeout={args.timeout:g}s"
    ui.last_print = safe_print(f"{start} repo={ctx.repo_name} dir={ctx.out_dir}")

    rc = 2
    steps = 0
    cost = ""
    if args.timeout is not None:
        ctx.deadline = time.monotonic() + args.timeout
    try:
        if ctx.backend == "codex":
            rc, steps, cost = run_codex(ctx, ui)
        elif ctx.backend in ("claude", "qoder"):
            rc, steps, cost = run_claude_like(ctx, ui)
        elif ctx.backend == "kimi":
            rc, steps, cost = run_kimi(ctx, ui)
        elif ctx.backend == "minimax":
            rc, steps, cost = run_minimax(ctx, ui)
        elif ctx.backend == "pi":
            rc, steps, cost = run_pi(ctx, ui)
        elif ctx.backend == "opencode":
            rc, steps, cost = run_opencode(ctx, ui)
        elif ctx.backend == "agy":
            rc, steps, cost = run_agy(ctx, ui)
        else:
            rc, steps, cost = run_devin(ctx, ui)
    except _BackendNotFound as exc:
        rc = 127
        ctx.missing_bin = True
        log_error(ctx, _missing_bin_message(exc.filename), mode="w")
        try:
            ctx.events_file.write_text("", encoding="utf-8")
        except OSError as clear_exc:
            log_error(ctx, f"❌ 无法清空事件日志 {ctx.events_file}: {clear_exc}")
        write_report(ctx, "", rc, ui, "partial")
    except Exception as exc:
        # Always finalize the run, including errors while draining an unterminated event.
        ctx.failure_kind = "runner_error"
        ctx.record_status(f"运行失败 ({type(exc).__name__})", error=True)
        log_error(ctx, f"❌ {ctx.last_status}: {exc}")
    return finish_run(ctx, ui, rc, steps, cost)


if __name__ == "__main__":
    sys.exit(main())
