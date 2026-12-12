"""MiniMax CLI adapter."""
from __future__ import annotations

import contextlib
import json
import random
import re
import signal
import time

from scripts.config import WINDOWS, resolve_bin
from scripts.reporting import (
    Ctx, LOWERCASE_BASH_TOOLS, LOWERCASE_EDIT_TOOLS, LOWERCASE_TASK_TOOLS, TEST_BUILD_RE, UI,
    clean_progress_text, read_stderr_tail, short_path, staged_report, worker_instructions,
    write_report,
)
from scripts.runtime import _is_batch, execute, jsonl_sink, private_prompt

SQLITE_BUSY_RE = re.compile(
    r"\b(?:SQLITE_(?:BUSY|LOCKED)(?:_\w+)?|database(?: table| schema)? is (?:locked|busy))\b",
    re.IGNORECASE,
)


def _minimax_startup_busy(ctx: Ctx, rc: int, lock_event: bool, stderr_start: int) -> bool:
    if (ctx.backend != "minimax" or rc != 4 or ctx.a.resume is not None
            or ctx.canceled or ctx.timed_out or ctx.work_started or ctx.sid
            or ctx.failure_kind or ctx.last_output):
        return False
    if ctx.stage_file.exists() and ctx.stage_file.stat().st_size:
        return False
    return lock_event or bool(SQLITE_BUSY_RE.search(read_stderr_tail(ctx.stderr_file, stderr_start)))


def _minimax_backoff(ctx: Ctx, ui: UI) -> bool:
    delay = random.uniform(0.5, 1.5)
    ui.status("info", f"MiniMax SQLite busy, retry in {delay:.1f}s")
    if ctx.deadline is not None:
        delay = min(delay, max(0.0, ctx.deadline - time.monotonic()))
    try:
        time.sleep(delay)
    except KeyboardInterrupt:
        ctx.canceled = True
        ctx.cancel_sig = int(signal.SIGINT)
    if ctx.canceled or ctx.timed_out:
        return False
    if ctx.deadline is not None and time.monotonic() >= ctx.deadline:
        ctx.timed_out = True
        return False
    return True


def _minimax_exit_code(tc: dict):
    output = tc.get("output")
    if not isinstance(output, dict):
        return None
    details = output.get("details")
    if not isinstance(details, dict):
        return None
    for key in ("execution", "processOutput"):
        block = details.get(key)
        if isinstance(block, dict) and isinstance(block.get("exitCode"), int):
            return block["exitCode"]
    return None


def _minimax_error_text(err) -> str:
    if isinstance(err, dict):
        return str(err.get("message") or err.get("code") or json.dumps(err, ensure_ascii=False))
    return str(err or "unknown error")


def run_minimax(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    bin_path = resolve_bin("minimax", cwd=ctx.repo)
    stage = ctx.stage_file
    instructions = worker_instructions(ctx)
    use_prompt_file = WINDOWS and _is_batch(bin_path)

    cmd = [
        bin_path, "exec",
        "--cwd", ctx.repo,
        "--prompt-mode", "coding",
        "--permission", "full",
        "--output-format", "stream-json",
        "--effort", ctx.effort,
        "-o", str(stage),
        "--input", "-",
    ]
    if ctx.model:
        cmd.extend(["--model", ctx.model])
    if a.resume is not None:
        cmd.extend(["--session", a.resume])

    st = {
        "steps": 0, "last_agent_text": "", "final_output": "",
        "pending_note": "", "msg_chunks": {}, "counted_tools": set(), "lock_event": False, "session_seen": False,
        "announced_tools": set(), "last_files_sig": "",
        "last_test_announce": -1e9, "is_error": False,
    }

    def flush_pending_note() -> None:
        if st["pending_note"]:
            cleaned = clean_progress_text(st["pending_note"])
            st["pending_note"] = ""
            if cleaned:
                ui.note(cleaned)
                st["last_files_sig"] = ""

    def handle_event(ev: dict) -> None:
        etype = ev.get("type", "")
        ev_sid = ev.get("sessionId")
        if etype in ("session.started", "session.resumed"):
            st["session_seen"] = True
        if etype in ("turn.failed", "error", "exec.completed"):
            result = ev.get("result") if etype == "exec.completed" else ev
            if isinstance(result, dict):
                if any(SQLITE_BUSY_RE.search(str(result.get(k))) for k in ("error", "message", "code")):
                    st["lock_event"] = True
                if result.get("sessionId") or ev_sid:
                    st["session_seen"] = True
        if (ev_sid and ev_sid != ctx.sid and etype in (
                "session.started", "session.resumed", "turn.started", "item.started", "item.updated", "item.completed",
                "turn.completed")):
            ctx.record_session(ev_sid)

        if etype in ("exec.started", "session.started", "session.resumed", "turn.started"):
            ctx.record_status(etype)
            return

        if etype in ("item.started", "item.updated", "item.completed"):
            ctx.work_started = True
            ctx.record_progress()
            item = ev.get("item")
            if not isinstance(item, dict):
                raise ValueError("invalid MiniMax item")
            itype = item.get("type", "")
            iid = str(item.get("id") or "")

            if itype == "agent_message":
                delta = item.get("contentDelta")
                if isinstance(delta, str) and delta:
                    chunks = st["msg_chunks"].setdefault(iid, [])
                    chunks.append(delta)
                if etype == "item.completed":
                    buffered = "".join(st["msg_chunks"].pop(iid, []))
                    txt = item.get("content") or item.get("text") or buffered
                    if isinstance(txt, str) and txt.strip():
                        ctx.record_output(txt)
                        flush_pending_note()
                        st["last_agent_text"] = txt
                        st["pending_note"] = txt
                return

            if itype in ("reasoning", "thinking"):
                if etype == "item.completed" and not st["pending_note"]:
                    rtxt = item.get("content") or item.get("text") or item.get("thinking") or ""
                    if isinstance(rtxt, str) and rtxt.strip():
                        ui.thought(rtxt)
                return

            if itype == "tool_call":
                tc = item.get("toolCall") if isinstance(item.get("toolCall"), dict) else item
                tid = str(tc.get("id") or iid)
                tname = str(tc.get("name") or "").lower()
                tinp = tc.get("input") if isinstance(tc.get("input"), dict) else {}
                ready = etype == "item.completed" or bool(tinp) or tc.get("status") in (1, 2, 3)
                if ready:
                    flush_pending_note()
                if tid and ready and tid not in st["counted_tools"]:
                    st["counted_tools"].add(tid)
                    st["steps"] += 1

                if tid and tid not in st["announced_tools"] and tinp:
                    if tname in LOWERCASE_EDIT_TOOLS:
                        fp = tinp.get("file_path") or tinp.get("path") or ""
                        if fp:
                            st["announced_tools"].add(tid)
                            rp = short_path(str(fp), ctx.repo)
                            if rp != st["last_files_sig"]:
                                ui.sub("edit", rp)
                                st["last_files_sig"] = rp
                    elif tname in LOWERCASE_BASH_TOOLS:
                        cstr = tinp.get("command", "")
                        if isinstance(cstr, str) and TEST_BUILD_RE.search(cstr):
                            st["announced_tools"].add(tid)
                            ctx.active_tests.setdefault(tid, time.monotonic())
                            if (time.monotonic() - st["last_test_announce"]) >= 15.0:
                                ui.sub("test", "running")
                                st["last_test_announce"] = time.monotonic()
                    elif tname in LOWERCASE_TASK_TOOLS:
                        st["announced_tools"].add(tid)
                        desc = tinp.get("description") or tinp.get("agent") or tinp.get("subagent_type") or "subagent"
                        ui.sub("agent", str(desc))

                if tid in ctx.active_tests and (etype == "item.completed" or tc.get("status") in (2, 3)):
                    ctx.active_tests.pop(tid)
                    rc_cmd = _minimax_exit_code(tc)
                    if rc_cmd not in (0, None):
                        ui.sub("warn", f"test failed (exit={rc_cmd}), fixing...")
                        st["last_test_announce"] = -1e9
            return

        if etype == "turn.completed":
            ctx.work_started = True
            ctx.record_progress()
            st["pending_note"] = ""
            st["is_error"] = False
            ctx.record_status(etype)
            return

        if etype in ("turn.failed", "error"):
            st["is_error"] = True
            detail = _minimax_error_text(ev.get("error") or ev.get("message") or ev)
            ctx.record_status(f"{etype}: {detail}", error=True)
            ui.status("warn", f"error: {detail}")
            return

        if etype == "exec.completed":
            st["pending_note"] = ""
            res = ev.get("result")
            if not isinstance(res, dict):
                raise ValueError("invalid MiniMax result")
            status = res.get("status")
            out = res.get("output")
            if isinstance(out, str) and out.strip():
                ctx.record_output(out)
            if status != "succeeded" or res.get("error"):
                st["is_error"] = True
                detail = _minimax_error_text(res.get("error") or status)
                ctx.record_status(f"exec.completed ({status}): {detail}", error=True)
                ui.status("warn", f"MiniMax error ({status}): {detail}")
            else:
                ctx.work_started = True
                res_sid = res.get("sessionId") or ev_sid
                if res_sid and res_sid != ctx.sid:
                    ctx.record_session(res_sid)
                st["final_output"] = out if isinstance(out, str) else ""
                ctx.record_status("exec.completed")

    with staged_report(stage):
        with (private_prompt(ctx, instructions, ".txt") if use_prompt_file else contextlib.nullcontext()) as sys_file:
            if sys_file:
                cmd.extend(["--append-system-prompt-file", str(sys_file)])
            else:
                cmd.extend(["--append-system-prompt", instructions])
            with ctx.events_file.open("w", encoding="utf-8") as ev_out:
                stderr_start = 0
                for attempt in range(2):
                    rc = execute(
                        ctx, cmd, cwd=ctx.repo, feed_bytes=ctx.prompt.encode("utf-8"),
                        sink=jsonl_sink(ctx, ev_out, handle_event),
                        heartbeat=lambda: ui.heartbeat(a.heartbeat, st["steps"], ctx),
                        stderr_mode="a" if attempt else "w",
                    )
                    if st["session_seen"] or not _minimax_startup_busy(ctx, rc, st["lock_event"], stderr_start):
                        break
                    ctx.startup_busy = True
                    if attempt:
                        ctx.failure_kind = "startup_busy"
                        break
                    if not _minimax_backoff(ctx, ui):
                        break
                    # Both logs span attempts. Only the second attempt can provide a report.
                    with ctx.stderr_file.open("a", encoding="utf-8") as log:
                        log.write("\n--- MiniMax SQLite startup lock (exit 4), retry 1/1 ---\n")
                    stderr_start = ctx.stderr_file.stat().st_size
                    ctx.startup_retried = True
                    st["is_error"] = st["lock_event"] = False
                    ctx.record_status("")
        for chunks in st["msg_chunks"].values():
            partial = "".join(chunks)
            if partial.strip():
                ctx.record_output(partial)
        if rc == 0 and st["is_error"]:
            rc = 1
        rc = write_report(ctx, st["final_output"], rc, ui, "exec.completed",
                          stage=stage, partial=st["last_agent_text"] or ctx.last_output)
    return rc, st["steps"], ""
