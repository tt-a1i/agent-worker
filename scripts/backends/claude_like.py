"""Claude, Qoder and CodeBuddy CLI adapters."""
from __future__ import annotations

import time
import uuid

from scripts.config import resolve_bin
from scripts.reporting import (
    BASH_TOOLS, Ctx, EDIT_TOOLS, TASK_TOOLS, TEST_BUILD_RE, UI, clean_progress_text, content_text,
    extract_thinking, fmt_cost, short_path, worker_instructions, write_report,
)
from scripts.runtime import execute, jsonl_sink


def _codebuddy_result(ev: dict) -> dict:
    """Map CodeBuddy's terminal fields without changing the raw event log."""
    result = ev.copy()
    # Even an interrupted turn can have subtype=success and nonempty text.
    if ev.get("terminal_reason"):
        result.update(is_error=True, subtype=ev["terminal_reason"])
    # The readable error can omit the HTTP status needed for auth diagnostics.
    for info in ev.get("errors_info") or []:
        if isinstance(info, dict) and isinstance(info.get("status"), int):
            result["errors"] = f"{ev.get('errors', '')}\nHTTP {info['status']}"
            break
    # v2.191.1 reports a session-wide total and uses zero as a placeholder
    # both for USD and for unavailable credits.
    cost = (ev.get("_meta") or {}).get("codebuddy.ai/sessionCost") or {}
    total = cost.get("total") or {}
    if total.get("hasCredits"):
        result["total_credits"] = total.get("credits")
    return result


def run_claude_like(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    backend = ctx.backend
    # Only Qoder takes a working directory via -w. CodeBuddy uses it for worktrees.
    cwd = None if backend == "qoder" else ctx.repo
    bin_path = resolve_bin(backend, cwd=cwd)
    instructions = worker_instructions(ctx)
    if backend == "qoder":
        cmd = [
            bin_path, "-p", "-w", ctx.repo, "--dangerously-skip-permissions",
            "--output-format", "stream-json", "-m", ctx.model,
            "--reasoning-effort", ctx.effort,
        ]
    else:
        cmd = [
            bin_path, "-p", "--verbose", "--output-format", "stream-json",
            "--dangerously-skip-permissions",
        ]
        if ctx.model:
            cmd.extend(["--model", ctx.model])
        cmd.extend(["--effort", ctx.effort])
    cmd.extend(["--append-system-prompt", instructions])
    if not ctx.include_user_config:
        cmd.extend(["--strict-mcp-config", "--setting-sources", "project,local"])

    if a.resume is not None:
        cmd.extend(["-r", a.resume])
    elif a.fork is not None:
        cmd.extend(["-r", a.fork, "--fork-session"])
    elif a.ephemeral:
        cmd.append("--no-session-persistence")
    else:
        cmd.extend(["--session-id", str(uuid.uuid4())])

    st = {
        "sid": "", "steps": 0, "seen_texts": set(), "buffered_texts": {},
        "flushed_mids": set(), "seen_tools": set(), "last_assistant_text": "",
        "final_result_text": "", "end_turn_text": "", "total_cost_usd": None, "total_credits": None,
        "last_files_sig": "", "last_test_announce": -1e9, "is_error": False,
    }

    def flush_mid(mid: str) -> None:
        chunks = st["buffered_texts"].pop(mid, [])
        st["flushed_mids"].add(mid)
        for t in chunks:
            cleaned = clean_progress_text(t)
            if cleaned:
                ui.note(cleaned)
                st["last_files_sig"] = ""

    def handle_event(ev: dict) -> None:
        etype = ev.get("type", "")
        ev_sid = ev.get("session_id")
        if ev_sid and not ev.get("parent_tool_use_id") and ev_sid != a.fork and ev_sid != st["sid"]:
            st["sid"] = ev_sid
            ctx.record_session(ev_sid)

        if etype in ("tool_progress", "tool_use_summary") or (etype == "assistant" and not ev.get("error")):
            ctx.work_started = True
            ctx.record_progress()
        if etype in ("assistant", "tool_progress", "tool_use_summary"):
            st["end_turn_text"] = ""
            st["final_result_text"] = ""
        if etype == "error" or (etype == "assistant" and ev.get("error")):
            st["is_error"] = True
            ctx.record_status(str(ev.get("error") or ev.get("message") or "error"), error=True)
        if etype == "assistant":
            msg = ev.get("message") or {}
            mid = str(msg.get("id") or "default")
            stop_reason = msg.get("stop_reason")
            blocks = msg.get("content") or []
            has_tool = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)
            has_text = any(
                isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip()
                for b in blocks
            )

            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                txt = block.get("text")
                if not isinstance(txt, str) or not txt.strip():
                    continue
                ctx.record_output(txt)
                key = (mid, txt.strip())
                if key not in st["seen_texts"]:
                    st["seen_texts"].add(key)
                    st["last_assistant_text"] = txt
                    if mid in st["flushed_mids"] or has_tool or stop_reason == "tool_use":
                        cleaned = clean_progress_text(txt)
                        if cleaned:
                            ui.note(cleaned)
                            st["last_files_sig"] = ""
                        st["flushed_mids"].add(mid)
                    elif stop_reason != "end_turn":
                        st["buffered_texts"].setdefault(mid, []).append(txt)

            if not has_text:
                think_txt = extract_thinking(msg)
                tkey = ("think", mid, think_txt.strip())
                if think_txt.strip() and tkey not in st["seen_texts"]:
                    st["seen_texts"].add(tkey)
                    ui.thought(think_txt)

            if stop_reason == "tool_use" or has_tool:
                flush_mid(mid)
            elif stop_reason == "end_turn":
                st["buffered_texts"].pop(mid, None)
                st["end_turn_text"] = content_text(blocks)

            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tid = str(block.get("id") or "")
                if tid and tid in st["seen_tools"]:
                    continue
                if tid:
                    st["seen_tools"].add(tid)
                st["steps"] += 1
                tname = block.get("name", "")
                tinp = block.get("input") or {}
                if tname in EDIT_TOOLS:
                    fp = tinp.get("file_path") or tinp.get("notebook_path") or tinp.get("path") or ""
                    if fp:
                        rp = short_path(fp, ctx.repo)
                        if rp != st["last_files_sig"]:
                            ui.sub("edit", rp)
                            st["last_files_sig"] = rp
                elif tname in BASH_TOOLS:
                    cstr = tinp.get("command", "")
                    if isinstance(cstr, str) and TEST_BUILD_RE.search(cstr):
                        if tid:
                            ctx.active_tests.setdefault(tid, time.monotonic())
                        if (time.monotonic() - st["last_test_announce"]) >= 15.0:
                            ui.sub("test", "running")
                            st["last_test_announce"] = time.monotonic()
                elif tname in TASK_TOOLS:
                    desc = tinp.get("description") or tinp.get("subagent_type") or "subagent"
                    ui.sub("agent", str(desc))

        elif etype == "user":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    ctx.active_tests.pop(block.get("tool_use_id"), None)
                    ctx.record_progress()
        elif etype == "result":
            if backend == "codebuddy":
                ev = _codebuddy_result(ev)
            ctx.active_tests.clear()
            st["buffered_texts"].clear()
            st["final_result_text"] = ""
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                st["final_result_text"] = ev["result"]
                ctx.record_output(ev["result"])
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                st["total_cost_usd"] = ev["total_cost_usd"]
            if ev.get("total_credits") is not None:
                st["total_credits"] = ev["total_credits"]
            st["is_error"] = bool(ev.get("is_error") or ev.get("error") or str(ev.get("subtype", "")).startswith("error"))
            if st["is_error"]:
                detail = str(ev.get("subtype") or ev.get("error") or ev.get("result") or "unknown error")
                summary = f"{detail}\n{ev.get('result', '')}\n{ev.get('errors', '')}"
                ctx.record_status(summary, error=True)
                ui.status("warn", f"{ctx.title} error: {detail}")
            else:
                ctx.record_status(f"result: {ev.get('subtype') or 'success'}")

    feed = ctx.prompt.encode("utf-8")
    with ctx.events_file.open("w", encoding="utf-8") as ev_out:
        rc = execute(
            ctx,
            cmd,
            cwd=cwd,
            feed_bytes=feed,
            sink=jsonl_sink(ctx, ev_out, handle_event),
            heartbeat=lambda: ui.heartbeat(a.heartbeat, st["steps"], ctx),
        )

    if rc == 0 and st["is_error"]:
        rc = 1
    result = st["final_result_text"]
    rc = write_report(ctx, result or st["end_turn_text"], rc, ui, "result" if result else "assistant",
                      partial=st["last_assistant_text"])

    if backend == "qoder" and ctx.stderr_file.exists():
        for eline in ctx.stderr_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if "not available right now" in eline:
                ui.status("warn", f"model fallback: {eline.strip()}")

    return rc, st["steps"], fmt_cost(st["total_cost_usd"], st["total_credits"])
