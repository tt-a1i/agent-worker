"""Kimi CLI adapter."""
from __future__ import annotations

import contextlib
import re
import sys

from scripts.config import WINDOWS, resolve_bin
from scripts.reporting import (
    Ctx, UI, clean_progress_text, content_text, extract_thinking, handle_tools, redact,
    worker_instructions, write_report,
)
from scripts.runtime import RawSink, _is_batch, execute, jsonl_sink, private_prompt

KIMI_FORK_TIMEOUT = 30.0
KIMI_PROMPT_FILE_THRESHOLD = 4_000 if WINDOWS else 96_000


def run_kimi(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    bin_path = resolve_bin("kimi", cwd=None if a.fork is not None else ctx.repo)

    fork_ran = False
    resume_sid = ""
    if a.fork is not None:
        fork_sink = RawSink()
        fork_rc = execute(
            ctx,
            [bin_path, "fork", a.fork, "--yes", "--cwd", ctx.repo],
            sink=fork_sink,
            timeout=KIMI_FORK_TIMEOUT,
        )
        fork_ran = True
        stdout = fork_sink.data.decode("utf-8", errors="replace")
        combined = stdout
        if ctx.stderr_file.exists():
            combined += ctx.stderr_file.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"Forked to (session_\S+)", combined)
        if fork_rc or not match or ctx.canceled:
            ctx.record_output(stdout, last_line=True)
        if ctx.missing_bin:
            return 127, 0, ""
        if ctx.canceled:
            return 128 + ctx.cancel_sig, 0, ""
        if ctx.timed_out:
            msg = "❌ Kimi fork 超时"
        elif fork_rc != 0 or not match:
            if fork_rc == 0:
                fork_rc = 1
            msg = f"❌ Kimi fork 失败 (exit {fork_rc}): {combined.strip()[:300]}"
        else:
            msg = ""
        if msg:
            with ctx.stderr_file.open("a", encoding="utf-8") as fh:
                fh.write(msg + "\n")
            print(redact(msg), file=sys.stderr, flush=True)
            return fork_rc, 0, ""
        resume_sid = match.group(1)
        ctx.record_session(resume_sid)
    elif a.resume is not None:
        resume_sid = a.resume

    full_prompt = f"{ctx.prompt.rstrip()}\n\n[注：{worker_instructions(ctx)}]\n"
    use_prompt_file = (len(full_prompt.encode("utf-8")) > KIMI_PROMPT_FILE_THRESHOLD
                       or (WINDOWS and _is_batch(bin_path)))

    cmd = [bin_path, "--output-format", "stream-json"]
    if resume_sid:
        cmd.extend(["-S", resume_sid])
    if ctx.model:
        cmd.extend(["-m", ctx.model])

    st = {"steps": 0, "last_assistant_text": "", "is_error": False, "tool_seen": set()}

    def handle_event(ev: dict) -> None:
        role = ev.get("role", "")
        etype = ev.get("type", "")
        if role == "meta" and etype == "session.resume_hint":
            new_sid = ev.get("session_id")
            if new_sid:
                ctx.record_session(str(new_sid))
                ctx.record_status(etype)
            return
        if role == "error" or etype == "error":
            st["is_error"] = True
            msg = ev.get("message") or ev.get("content") or str(ev)
            ctx.record_status(str(msg), error=True)
            ui.status("⚠️", f"错误: {str(msg)[:160]}")
            return
        if role == "tool":
            ctx.active_tests.pop(ev.get("tool_call_id"), None)
            ctx.record_progress()
        if role != "assistant":
            return

        ctx.work_started = True
        ctx.record_progress()
        st["last_assistant_text"] = ""
        txt = content_text(ev.get("content"))
        ctx.record_output(txt)
        think_txt = extract_thinking(ev)
        tools = ev.get("tool_calls") or []
        if tools:
            if txt.strip():
                cleaned = clean_progress_text(txt)
                if cleaned:
                    ui.note(cleaned)
            elif think_txt.strip():
                ui.thought(think_txt)
            handle_tools(tools, ctx, ui, st, st["tool_seen"])
        elif txt.strip():
            st["last_assistant_text"] = txt
        elif think_txt.strip():
            ui.thought(think_txt)

    with (private_prompt(ctx, full_prompt, ".md") if use_prompt_file else contextlib.nullcontext()) as prompt_file:
        arg_prompt = f"Read all instructions from {prompt_file} and execute them." if prompt_file else full_prompt
        cmd.extend(["-p", arg_prompt])
        with ctx.events_file.open("w", encoding="utf-8") as ev_out:
            rc = execute(
                ctx,
                cmd,
                cwd=ctx.repo,
                sink=jsonl_sink(ctx, ev_out, handle_event),
                heartbeat=lambda: ui.heartbeat(a.heartbeat, st["steps"], ctx),
                stderr_mode="a" if fork_ran else "w",
            )

    if rc == 0 and st["is_error"]:
        rc = 1
    rc = write_report(ctx, st["last_assistant_text"], rc, ui, "assistant", partial=ctx.last_output)
    return rc, st["steps"], ""
