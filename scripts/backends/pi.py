"""Pi CLI adapter."""
from __future__ import annotations

import json
import os
import pathlib
import re

from scripts.config import WINDOWS, resolve_bin
from scripts.reporting import (
    Ctx, UI, checkout_root, clean_progress_text, content_text, fmt_cost, handle_tools, inside_checkout,
    log_error, parse_tool_args, worker_instructions, write_report,
)
from scripts.runtime import execute, jsonl_sink


def _pi_path(value: str, repo: pathlib.Path) -> pathlib.Path:
    if value.startswith("file://"):
        from urllib.parse import urlsplit
        from urllib.request import url2pathname

        url = urlsplit(value)
        if url.netloc.lower() not in ("", "localhost"):
            if not WINDOWS:
                raise ValueError("Pi 只支持本地 file:// 路径")
            value = url2pathname(f"//{url.netloc}{url.path}")
        else:
            value = url2pathname(url.path)
    elif value == "~" or value.startswith("~/") or (WINDOWS and value.startswith("~\\")):
        value = str(pathlib.Path.home() / value[2:])
    elif WINDOWS:
        match = re.fullmatch(r"/(?:mnt/|cygdrive/)?([a-zA-Z])(?:/(.*))?", value)
        if match:
            value = match[1] + ":/" + (match[2] or "")
    return pathlib.Path(os.path.abspath(repo / value)).resolve()


def _pi_session_header(path: pathlib.Path) -> dict:
    def reject_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant: {value}")

    try:
        if not path.is_file():
            return {}
        with path.open("rb") as fh:
            line = fh.readline(1024 * 1024 + 1)
        if len(line) > 1024 * 1024:
            return {}
        header = json.loads(line.decode("utf-8"), parse_constant=reject_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    if isinstance(header, dict) and header.get("type") == "session":
        sid, cwd = header.get("id"), header.get("cwd")
        if (isinstance(sid, str) and sid.strip() and isinstance(cwd, str)
                and os.path.isabs(cwd) and "\0" not in cwd):
            return header
    return {}


def _pi_resume_path(value: str, repo: pathlib.Path) -> pathlib.Path | None:
    if not ("/" in value or "\\" in value or value.lower().endswith(".jsonl")
            or os.path.lexists(repo / value)):
        return None
    path = _pi_path(value, repo)
    header = _pi_session_header(path)
    if not header:
        raise ValueError(f"Pi 会话文件必须存在、非空且以有效会话头开头: {path}")
    cwd = pathlib.Path(header["cwd"]).resolve()
    if cwd != repo and not (cwd.is_dir() and cwd.samefile(repo)):
        raise ValueError(f"Pi 会话工作目录为 {cwd}。请用 --fork 分叉，或用 -C 指定该目录。")
    return path


def _pi_session_directory(repo: pathlib.Path, agent_dir: pathlib.Path) -> pathlib.Path:
    value = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if not value:
        # Pi loads project settings over global settings before runtime trust checks.
        for path in (repo / ".pi/settings.json", agent_dir / "settings.json"):
            try:
                settings = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError):
                continue
            if isinstance(settings, dict) and "sessionDir" in settings:
                value = settings["sessionDir"]
                break
    if isinstance(value, str) and value:
        return _pi_path(value, repo)
    encoded_cwd = re.sub(r"[/\\:]", "-", str(repo).lstrip("/\\"))
    return (agent_dir / "sessions" / f"--{encoded_cwd}--").resolve()


def _pi_review_preflight(repo: pathlib.Path, agent_dir: pathlib.Path, session_dir: pathlib.Path | None) -> None:
    project = repo / ".pi"
    if (project / "commands").exists() and not (project / "prompts").exists():
        raise ValueError("Pi 评审已停止：启动会把 .pi/commands 重命名为 .pi/prompts。请先单独处理迁移。")
    root = checkout_root(repo)
    if (project / "settings.json").exists() and inside_checkout(project.resolve(), root):
        raise ValueError("Pi 评审已停止：启动读取 .pi/settings.json 时会在仓库内创建锁。")
    if inside_checkout(agent_dir, root):
        raise ValueError("Pi 评审已停止：配置目录位于仓库内。请将 PI_CODING_AGENT_DIR 指向仓库外。")
    if session_dir is not None and inside_checkout(session_dir, root):
        raise ValueError("Pi 评审已停止：会话目录位于仓库内。请使用 --ephemeral，或将会话目录配置到仓库外。")


def run_pi(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    try:
        repo = pathlib.Path(ctx.repo).resolve()
        resume_path = _pi_resume_path(a.resume, repo) if a.resume is not None else None
        agent_dir = _pi_path(os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent", repo)
        session_dir = None if a.ephemeral or resume_path else _pi_session_directory(repo, agent_dir)
        if ctx.strict_review:
            _pi_review_preflight(repo, agent_dir, session_dir)
    except (OSError, ValueError, RuntimeError) as exc:
        ctx.failure_kind = "preflight"
        ctx.record_status(str(exc), error=True)
        log_error(ctx, f"❌ {exc}", mode="w")
        return 2, 0, ""

    cmd = [resolve_bin("pi", cwd=ctx.repo), "--print", "--mode", "json"]
    if ctx.model:
        cmd.extend(["--model", ctx.model])
    if ctx.effort:
        cmd.extend(["--thinking", ctx.effort])
    if a.resume is not None:
        cmd.extend(["--session", str(resume_path) if resume_path else a.resume])
    elif a.fork is not None:
        cmd.extend(["--fork", a.fork])
    elif a.ephemeral:
        cmd.append("--no-session")
    if ctx.strict_review:
        cmd.extend(["--tools", "read,grep,find,ls", "--no-extensions", "--no-mcp", "--offline"])
    elif a.resume is not None or a.fork is not None:
        cmd.extend(["--tools", "+read,+bash,+edit,+write"])

    st = {"steps": 0}
    seen_tools = set()
    partial = []
    final_text = ""
    stop_reason = ""
    error = ""
    total_cost = 0.0
    session_id = ""

    def handle_event(ev: dict) -> None:
        nonlocal final_text, stop_reason, error, total_cost, session_id
        etype = ev.get("type")
        if etype in ("message_update", "message_end", "tool_execution_update", "tool_execution_end"):
            ctx.record_progress()
        if etype == "session":
            sid = ev.get("id")
            if isinstance(sid, str) and sid.strip():
                session_id = sid
        elif etype == "message_update":
            update = ev.get("assistantMessageEvent")
            if not isinstance(update, dict):
                return
            if update.get("type") == "text_delta" and isinstance(update.get("delta"), str):
                partial.append(update["delta"])
            elif update.get("type") == "thinking_end" and isinstance(update.get("content"), str):
                ui.thought(update["content"])
        elif etype == "message_end":
            msg = ev.get("message")
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                return
            txt = content_text(msg.get("content"))
            ctx.record_output(txt or "".join(partial))
            partial.clear()
            stop_reason = msg.get("stopReason") or ""
            error = ""
            if stop_reason in ("error", "aborted", "length"):
                error = msg.get("errorMessage") or {
                    "error": "Pi 请求失败",
                    "aborted": "Pi 请求已中止",
                    "length": "Pi 响应达到输出长度限制",
                }[stop_reason]
            elif stop_reason == "toolUse":
                cleaned = clean_progress_text(txt)
                if cleaned:
                    ui.note(cleaned)
            else:
                final_text = txt
            usage = msg.get("usage")
            cost = usage.get("cost") if isinstance(usage, dict) else None
            amount = cost.get("total") if isinstance(cost, dict) else None
            if isinstance(amount, (int, float)):
                total_cost += amount
        elif etype == "tool_execution_start":
            ctx.work_started = True
            ctx.record_progress()
            name = ev.get("toolName", "")
            tid = ev.get("toolCallId")
            args = parse_tool_args(ev.get("args"))
            label = {"edit": "Edit", "write": "Write", "bash": "Bash", "powershell": "Shell"}.get(name, name)
            handle_tools([{"id": tid, "name": label, "arguments": args}], ctx, ui, st, seen_tools)
        elif etype == "tool_execution_end" and ev.get("toolCallId") in ctx.active_tests:
            ctx.active_tests.pop(ev["toolCallId"])
            if ev.get("isError"):
                ui.sub("warn", "test failed, fixing...")
        elif etype == "auto_retry_end" and ev.get("success") is False:
            error = ev.get("finalError") or error or "Pi 重试失败"
        elif etype == "agent_settled" and ev.get("aborted"):
            error = error or "Pi 请求已中止"

    # Keep the prompt off argv and prevent its first line from being interpreted as
    # an affirmative answer to Pi's cross-project --session confirmation.
    prompt = f"{worker_instructions(ctx)}\n\n{ctx.prompt}"
    with ctx.events_file.open("w", encoding="utf-8") as ev_out:
        rc = execute(ctx, cmd, cwd=repo, feed_bytes=prompt.encode("utf-8"),
                     sink=jsonl_sink(ctx, ev_out, handle_event),
                     heartbeat=lambda: ui.heartbeat(a.heartbeat, st["steps"], ctx))

    # Pi emits the header before auth checks and message_end before it writes the
    # message. Confirm the session on disk once the child has finished.
    if session_id and not a.ephemeral:
        if resume_path and _pi_session_header(resume_path).get("id") == session_id:
            ctx.record_session(str(resume_path))
        elif session_dir is not None and any(
                _pi_session_header(path).get("id") == session_id for path in session_dir.glob("*.jsonl")):
            ctx.record_session(session_id)
    if partial:
        ctx.record_output("".join(partial))
    if not rc and not error and not ctx.failure_kind:
        if stop_reason != "stop":
            ctx.failure_kind = "missing_report"
            error = "Pi 未返回完整答复"
            if a.resume is not None and not session_id:
                error += "，跨项目会话请使用 --fork"
        elif not final_text.strip():
            ctx.failure_kind = "missing_report"
            error = "Pi 最终答复没有非空白文本"
    if error:
        ctx.record_status(str(error), error=True)
        ui.status("warn", f"Pi error: {error}")
        rc = rc or 1
    rc = write_report(ctx, final_text, rc, ui, "message_end")
    return rc, st["steps"], fmt_cost(total_cost, None)
