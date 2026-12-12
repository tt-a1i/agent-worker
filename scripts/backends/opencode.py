"""OpenCode CLI adapter."""
from __future__ import annotations

import json
import math
import re
import time

from scripts.config import resolve_bin
from scripts.reporting import (
    Ctx, LOWERCASE_BASH_TOOLS, LOWERCASE_EDIT_TOOLS, LOWERCASE_TASK_TOOLS, TEST_BUILD_RE, UI,
    clean_progress_text, fmt_cost, parse_tool_args, short_path, worker_instructions, write_report,
)
from scripts.runtime import execute, jsonl_sink


def _opencode_edit_paths(args: dict) -> list[str]:
    paths = []
    for key, value in args.items():
        if not isinstance(value, str) or not value.strip():
            continue
        key = key.casefold().replace("_", "")
        if key in ("path", "filepath"):
            paths.append(value)
        elif key in ("patch", "patchtext", "diff"):
            paths.extend(re.findall(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", value, re.MULTILINE))
            for path in re.findall(r"^(?:---|\+\+\+) ([^\t\r\n]+)", value, re.MULTILINE):
                if path != "/dev/null":
                    paths.append(path[2:] if path.startswith(("a/", "b/")) else path)
    return list(dict.fromkeys(path.rstrip("\r") for path in paths))


def _opencode_test_exit(state: dict) -> int | None:
    metadata = state.get("metadata")
    tool_metadata = metadata.get("metadata") if isinstance(metadata, dict) else None
    for block in (tool_metadata, metadata, state.get("output"), state):
        if isinstance(block, dict):
            for key in ("exit", "exitCode", "exit_code"):
                if type(block.get(key)) is int:
                    return block[key]
    return None


def _opencode_error_text(ev: dict) -> str:
    error = ev.get("error")
    if isinstance(error, dict):
        data = error.get("data")
        return str(error.get("message") or (data.get("message") if isinstance(data, dict) else "")
                   or ev.get("message") or json.dumps(error, ensure_ascii=False))
    return str(error or ev.get("message") or "unknown error")


def run_opencode(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    cmd = [resolve_bin("opencode", cwd=ctx.repo), "run", "--standalone", "--format", "json", "--auto"]
    if a.thinking != "off":
        cmd.append("--thinking")
    if ctx.model:
        model = f"{ctx.model}#{ctx.effort}" if ctx.effort else ctx.model
        cmd.extend(["--model", model])
    if a.resume is not None or a.fork is not None:
        cmd.extend(["--session", a.resume if a.resume is not None else a.fork])
        if a.fork is not None:
            cmd.append("--fork")
    if a.ephemeral:
        cmd.append("--archived")

    instructions = worker_instructions(ctx)
    if ctx.is_review:
        cmd.extend(["--agent", "plan"])
        instructions += (" 禁止写入计划文件，也禁止通过 shell 或其他工具修改文件。" if ctx.uses_cjk else
                         " Do not write plan files or use shell commands or other tools to modify files.")
    elif a.resume is not None or a.fork is not None:
        cmd.extend(["--agent", "build"])

    steps = 0
    total_cost = 0.0
    session_id = ""
    failed = False
    stop_reason = ""
    message_id = None
    pending_text = []
    seen_tools = set()
    announced_tools = set()
    seen_messages = set()
    settled_messages = set()
    seen_step_finish_ids = set()

    def flush_progress() -> None:
        note = clean_progress_text("\n\n".join(pending_text))
        pending_text.clear()
        if note:
            ui.note(note)

    def handle_event(ev: dict) -> None:
        nonlocal steps, total_cost, session_id, failed, stop_reason, message_id
        etype = ev.get("type")
        sid = ev.get("sessionID")
        if isinstance(sid, str) and sid.strip():
            if (a.resume and sid != a.resume) or (session_id and sid != session_id):
                return
            if not session_id and sid != a.fork:
                session_id = sid
                if not a.ephemeral:
                    ctx.record_session(sid)
            if sid != session_id and etype != "error":
                return
        if etype == "error":
            detail = _opencode_error_text(ev)
            # Keep an auth error actionable even if the CLI emits a second error.
            auth_error = ctx.auth_or_connection_error
            ctx.record_status(detail, error=True)
            ctx.auth_or_connection_error |= auth_error
            ui.status("warn", f"OpenCode error: {detail}")
            failed = True
            return

        if etype in ("retry", "background_wait"):
            if etype == "retry":
                detail = _opencode_error_text(ev)
                if detail == "unknown error":
                    raw_part = ev.get("part")
                    nested = raw_part if isinstance(raw_part, dict) else {}
                    detail = str(nested.get("error") or nested.get("message") or ev.get("reason") or detail)
                detail = detail.strip() or "unknown error"
                attempt = None
                for key in ("attempt", "retry_attempt", "attempts", "count"):
                    value = ev.get(key)
                    if type(value) is int:
                        attempt = value
                        break
                if attempt is None and isinstance(ev.get("part"), dict):
                    part_attempt = ev["part"].get("attempt")
                    if type(part_attempt) is int:
                        attempt = part_attempt
                auth_error = ctx.auth_or_connection_error
                ctx.record_status(detail, error=True)
                ctx.auth_or_connection_error |= auth_error
                label = f"retry attempt={attempt}: {detail}" if attempt is not None else f"retry: {detail}"
                ui.sub("info", label)
            else:
                detail = ev.get("message") or ev.get("description") or ""
                raw_part = ev.get("part")
                if not detail and isinstance(raw_part, dict):
                    detail = raw_part.get("message") or raw_part.get("description") or ""
                detail = str(detail).strip()
                ui.sub("info", f"waiting for background task: {detail}" if detail else "waiting for background task")
            return

        part = ev.get("part")
        if not isinstance(part, dict):
            return
        if etype in ("text", "reasoning", "step_finish"):
            ctx.record_progress()
        raw_message = part.get("messageID")
        part_message = raw_message if isinstance(raw_message, str) and raw_message else None
        # The CLI can replay missing parts from earlier messages after the final stop.
        settled_stop = stop_reason == "stop"
        old_message = bool(part_message and (
            part_message in settled_messages
            or (message_id and part_message in seen_messages and part_message != message_id)
        ))
        current = not (message_id and part_message and message_id != part_message) and not old_message
        if part_message and not old_message:
            seen_messages.add(part_message)
        if etype == "step_start":
            if settled_stop or old_message:
                pass
            else:
                flush_progress()
                if part_message:
                    message_id = part_message
                stop_reason = ""
        elif etype == "step_finish":
            raw_part_id = part.get("id")
            part_id = raw_part_id if isinstance(raw_part_id, str) and raw_part_id else (
                str(raw_part_id) if raw_part_id else None
            )
            duplicate_finish = bool(part_id and part_id in seen_step_finish_ids)
            replay_finish = duplicate_finish or old_message or not current or settled_stop
            if part_id:
                seen_step_finish_ids.add(part_id)
            if not replay_finish:
                amount = part.get("cost")
                if type(amount) in (int, float) and 0 < amount < math.inf:
                    total_cost += amount
                stop_reason = part.get("reason")
                settled_id = part_message or message_id
                if settled_id:
                    settled_messages.add(settled_id)
                    seen_messages.add(settled_id)
                if stop_reason == "tool-calls":
                    flush_progress()
        elif etype in ("text", "reasoning"):
            content = part.get("text")
            if isinstance(content, str) and content.strip():
                if etype == "reasoning":
                    ui.thought(content)
                elif not current:
                    ui.note(clean_progress_text(content))
                else:
                    pending_text.append(content)
                    ctx.record_output(content)
        elif etype == "tool_use":
            if current:
                flush_progress()
            ctx.work_started = True
            ctx.record_progress()
            tool_id = part.get("callID") or part.get("id")
            tool_id = tool_id if isinstance(tool_id, str) else ""
            if not tool_id or tool_id not in seen_tools:
                steps += 1
                if tool_id:
                    seen_tools.add(tool_id)
            name = str(part.get("tool") or "").lower()
            state = parse_tool_args(part.get("state"))
            args = parse_tool_args(state.get("input"))
            if tool_id not in announced_tools and args:
                if name in LOWERCASE_EDIT_TOOLS:
                    paths = _opencode_edit_paths(args)
                    if paths:
                        if tool_id:
                            announced_tools.add(tool_id)
                        for path in paths:
                            ui.sub("edit", short_path(path, ctx.repo))
                elif name in LOWERCASE_TASK_TOOLS:
                    if tool_id:
                        announced_tools.add(tool_id)
                    desc = args.get("description") or args.get("subagent_type") or state.get("title") or "subagent"
                    ui.sub("agent", str(desc))
                elif name in LOWERCASE_BASH_TOOLS:
                    command = args.get("command")
                    if isinstance(command, str) and TEST_BUILD_RE.search(command):
                        if tool_id:
                            announced_tools.add(tool_id)
                            ctx.active_tests.setdefault(tool_id, time.monotonic())
                        ui.sub("test", "running")
            if tool_id and tool_id in ctx.active_tests and state.get("status") in ("completed", "error"):
                ctx.active_tests.pop(tool_id)
                exit_code = _opencode_test_exit(state)
                if exit_code not in (0, None):
                    ui.sub("warn", f"test failed (exit={exit_code}), fixing...")
                elif state.get("status") == "error":
                    ui.sub("warn", "test failed, fixing...")

    prompt = f"{instructions}\n\n{ctx.prompt}"
    with ctx.events_file.open("w", encoding="utf-8") as ev_out:
        rc = execute(ctx, cmd, cwd=ctx.repo, feed_bytes=prompt.encode("utf-8"),
                     sink=jsonl_sink(ctx, ev_out, handle_event), heartbeat=lambda: ui.heartbeat(a.heartbeat, steps, ctx))

    report = "\n\n".join(pending_text) if stop_reason == "stop" else ""
    if not rc and not failed and not report and not ctx.failure_kind:
        ctx.failure_kind = "missing_report"
        detail = "OpenCode 未返回包含正文的完整答复"
        ctx.record_status(detail, error=True)
        ui.status("warn", "missing final report")
        failed = True
    rc = write_report(ctx, report, rc or int(failed), ui, "step_finish")
    return rc, steps, fmt_cost(total_cost, None)
