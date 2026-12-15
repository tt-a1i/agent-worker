"""Antigravity CLI (agy) adapter."""
from __future__ import annotations

import json
import re
import time

from scripts.config import resolve_bin
from scripts.reporting import (
    Ctx, LOWERCASE_BASH_TOOLS, LOWERCASE_EDIT_TOOLS, LOWERCASE_TASK_TOOLS, TEST_BUILD_RE, UI,
    clean_progress_text, parse_tool_args, short_path, worker_instructions, write_report,
)
from scripts.runtime import execute, jsonl_sink

AGY_EDIT_TOOLS = LOWERCASE_EDIT_TOOLS | frozenset({
    "write_to_file", "replace_file_content", "multi_replace_file_content", "sed_file", "edit_file",
})
AGY_BASH_TOOLS = LOWERCASE_BASH_TOOLS | frozenset({"run_command"})
AGY_TASK_TOOLS = LOWERCASE_TASK_TOOLS | frozenset({"invoke_subagent", "browser_subagent", "run_workflow"})
AGY_EXIT_RE = re.compile(r"Command exited with code (-?\d+)")


def _agy_edit_paths(params: dict) -> list[str]:
    paths = []
    for key, value in params.items():
        if not isinstance(value, str) or not value.strip():
            continue
        norm = key.casefold().replace("_", "")
        if norm in ("targetfile", "path", "filepath", "notebookpath"):
            paths.append(value)
    return list(dict.fromkeys(paths))


def _agy_command_text(params: dict) -> str:
    for key, value in params.items():
        if isinstance(value, str) and value.strip() and key.casefold().replace("_", "") in ("commandline", "command", "cmd"):
            return value
    return ""


def _agy_task_label(params: dict, subagent_info: dict | None) -> str:
    if isinstance(subagent_info, dict):
        subagents = subagent_info.get("subagents")
        if isinstance(subagents, list):
            for entry in subagents:
                if isinstance(entry, dict):
                    label = entry.get("role") or entry.get("type_name")
                    if isinstance(label, str) and label.strip():
                        return label.strip()
    for key in ("Role", "role", "Description", "description", "TypeName", "type_name", "subagent_type"):
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "subagent"


def _agy_test_exit(tool_info: dict) -> int | None:
    for key in ("exit_code", "exitCode", "exit"):
        if type(tool_info.get(key)) is int:
            return tool_info[key]
    output = tool_info.get("output")
    if isinstance(output, str):
        match = AGY_EXIT_RE.search(output)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None
    return None


def _agy_error_text(payload: dict) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or json.dumps(error, ensure_ascii=False))
    if isinstance(error, str) and error.strip():
        return error.strip()
    status = str(payload.get("status") or "").strip()
    return status or "unknown error"


def run_agy(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    cmd = [
        resolve_bin("agy", cwd=ctx.repo),
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
    ]
    if ctx.model:
        cmd.extend(["--model", ctx.model])
    if ctx.effort:
        cmd.extend(["--effort", ctx.effort])
    if a.resume is not None:
        cmd.extend(["--conversation", a.resume])

    instructions = worker_instructions(ctx)
    prompt = f"{instructions}\n\n{ctx.prompt}"
    payload = (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8")

    steps = 0
    failed = False
    final_result_text = ""
    last_agent_text = ""
    pending_agent_step = None
    pending_agent_chunks: list[str] = []
    seen_tools: set[str] = set()
    announced_tools: set[str] = set()
    last_files_sig = ""
    last_test_announce = -1e9

    def flush_agent_note() -> None:
        nonlocal pending_agent_step, last_files_sig
        if not pending_agent_chunks:
            pending_agent_step = None
            return
        note = clean_progress_text("".join(pending_agent_chunks))
        pending_agent_chunks.clear()
        pending_agent_step = None
        if note:
            ui.note(note)
            last_files_sig = ""

    def record_cid(cid) -> None:
        if isinstance(cid, str) and cid.strip() and cid != ctx.sid:
            ctx.record_session(cid.strip())

    def handle_event(ev: dict) -> None:
        nonlocal steps, failed, final_result_text, last_agent_text, pending_agent_step, last_files_sig, last_test_announce
        etype = ev.get("event")
        record_cid(ev.get("conversation_id"))

        if etype == "init":
            return

        if etype == "step_update":
            su = ev.get("step_update")
            if not isinstance(su, dict):
                return
            record_cid(su.get("conversation_id"))
            step_type = str(su.get("step_type") or "")
            state = str(su.get("state") or "").upper()
            step_index = su.get("step_index")

            if step_type in ("agent_response", "tool", "subagent"):
                ctx.record_progress()

            if step_type == "agent_response":
                if pending_agent_step is not None and step_index != pending_agent_step:
                    flush_agent_note()
                if pending_agent_step is None:
                    pending_agent_step = step_index
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    pending_agent_chunks.append(delta)
                    accumulated = "".join(pending_agent_chunks)
                    if accumulated.strip():
                        last_agent_text = accumulated
                        ctx.record_output(accumulated)
                thought = su.get("thought") or su.get("thinking_delta") or su.get("thinking")
                if isinstance(thought, str) and thought.strip():
                    ui.thought(thought)
                return

            if step_type in ("tool", "subagent"):
                flush_agent_note()
                ctx.work_started = True
                tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                subagent_info = su.get("subagent_info") if isinstance(su.get("subagent_info"), dict) else None
                tname = str(su.get("tool_name") or tool_info.get("name") or "").lower()
                tool_key = f"step:{step_index}" if type(step_index) is int else f"anon:{tname}:{steps}"
                if tool_key not in seen_tools:
                    seen_tools.add(tool_key)
                    steps += 1
                params = parse_tool_args(tool_info.get("parameters"))
                if tool_key not in announced_tools:
                    if tname in AGY_EDIT_TOOLS:
                        paths = _agy_edit_paths(params)
                        if paths:
                            announced_tools.add(tool_key)
                            for fp in paths:
                                rp = short_path(fp, ctx.repo)
                                if rp != last_files_sig:
                                    ui.sub("edit", rp)
                                    last_files_sig = rp
                    elif tname in AGY_BASH_TOOLS:
                        cmd_str = _agy_command_text(params)
                        if cmd_str and TEST_BUILD_RE.search(cmd_str):
                            announced_tools.add(tool_key)
                            ctx.active_tests.setdefault(tool_key, time.monotonic())
                            now = time.monotonic()
                            if (now - last_test_announce) >= 15.0:
                                ui.sub("test", "running")
                                last_test_announce = now
                    elif tname in AGY_TASK_TOOLS or subagent_info is not None:
                        announced_tools.add(tool_key)
                        ui.sub("agent", _agy_task_label(params, subagent_info))

                if state == "DONE" and tool_key in ctx.active_tests:
                    ctx.active_tests.pop(tool_key, None)
                    exit_code = _agy_test_exit(tool_info)
                    if exit_code not in (0, None):
                        ui.sub("warn", f"test failed (exit={exit_code}), fixing...")
                    elif tool_info.get("error"):
                        ui.sub("warn", "test failed, fixing...")
                return
            return

        if etype == "result":
            res = ev.get("result")
            if not isinstance(res, dict):
                return
            record_cid(res.get("conversation_id"))
            ctx.active_tests.clear()
            pending_agent_chunks.clear()
            pending_agent_step = None

            status = str(res.get("status") or "").upper()
            response = res.get("response")
            if isinstance(response, str) and response.strip():
                ctx.record_output(response)
                if status in ("", "SUCCESS") and not res.get("error"):
                    final_result_text = response
                elif not last_agent_text:
                    last_agent_text = response

            is_error = bool(res.get("error")) or (bool(status) and status != "SUCCESS")
            if is_error:
                failed = True
                detail = _agy_error_text(res)
                ctx.record_status(detail, error=True)
                ui.status("warn", f"Antigravity error: {detail}")
            else:
                ctx.record_status(f"result: {status.lower() or 'success'}")

    with ctx.events_file.open("w", encoding="utf-8") as ev_out:
        rc = execute(
            ctx,
            cmd,
            cwd=ctx.repo,
            feed_bytes=payload,
            sink=jsonl_sink(ctx, ev_out, handle_event),
            heartbeat=lambda: ui.heartbeat(a.heartbeat, steps, ctx),
        )

    if rc == 0 and failed:
        rc = 1
    rc = write_report(ctx, final_result_text, rc, ui, "result", partial=last_agent_text)
    return rc, steps, ""
