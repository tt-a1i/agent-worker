"""Codex CLI adapter."""
from __future__ import annotations

import json
import time

from scripts.config import resolve_bin
from scripts.reporting import (
    Ctx, TEST_BUILD_RE, UI, clean_progress_text, short_path, staged_report, worker_instructions,
    write_report,
)
from scripts.runtime import execute, jsonl_sink


def run_codex(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    stage = ctx.stage_file

    cmd = [resolve_bin("codex"), "exec", "-C", ctx.repo]
    if not ctx.include_user_config:
        cmd.append("--ignore-user-config")
    if ctx.strict_review:
        cmd.extend(["--sandbox", "read-only", "-c", "approval_policy=never"])
    else:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    if a.skip_git_repo_check:
        cmd.append("--skip-git-repo-check")
    if a.ephemeral:
        cmd.append("--ephemeral")
    if ctx.model:
        cmd.extend(["-m", ctx.model])
    cmd.extend([
        "-c", f"model_reasoning_effort={ctx.effort}",
        "-c", f"service_tier={a.tier}",
    ])
    if ctx.auto_provider or a.thinking != "off":
        cmd.extend(["-c", "model_reasoning_summary=concise"])
    if not ctx.fixed_review_target:
        cmd.extend(["-c", f"developer_instructions={worker_instructions(ctx)}"])

    if a.resume is not None:
        cmd.extend(["resume", "--json", "-o", str(stage), a.resume, "-"])
    elif a.fork is not None:
        cmd.extend(["fork", "--json", "-o", str(stage), a.fork, "-"])
    elif ctx.fixed_review_target:
        cmd.extend(["review", "--json", "-o", str(stage)])
        if a.base:
            cmd.extend(["--base", a.base])
        elif a.commit:
            cmd.extend(["--commit", a.commit])
        elif a.uncommitted:
            cmd.append("--uncommitted")
    else:
        cmd.extend(["--json", "-o", str(stage), "-"])

    st = {
        "sid": "", "steps": 0, "last_agent_text": "", "final_text": "", "pending_note": "",
        "last_files_sig": "", "last_test_announce": -1e9,
        "is_error": False,
    }

    completed_collab = set()

    def show_collab(item: dict, completed: bool) -> None:
        iid = item.get("id")
        if iid and iid in completed_collab:
            return
        flush_pending_note()
        if completed:
            st["steps"] += 1
            if iid:
                completed_collab.add(iid)
        action = item.get("tool") or "collab"
        status = "failed" if item.get("status") == "failed" else "completed" if completed else "running"
        states = item.get("agents_states") or {}
        count = len(item.get("receiver_thread_ids") or states)
        targets = f" targets={count}" if count else ""
        if states:
            running = sum(agent.get("status") in ("running", "pending_init") for agent in states.values())
            done = sum(agent.get("status") == "completed" for agent in states.values())
            errors = sum(agent.get("status") in ("errored", "interrupted", "not_found") for agent in states.values())
            targets = "".join(f" {label}={n}" for n, label in (
                (running, "running"), (done, "completed"), (errors, "errors"),
            ) if n) or targets
        # Delegate prompts and returned messages belong only in the raw event log.
        ui.sub("agent", f"{action} status={status}{targets}")

    def flush_pending_note() -> None:
        if st["pending_note"]:
            cleaned = clean_progress_text(st["pending_note"])
            st["pending_note"] = ""
            if cleaned:
                ui.note(cleaned)
                st["last_files_sig"] = ""

    def handle_event(ev: dict) -> None:
        etype = ev.get("type", "")
        if etype in ("item.started", "item.updated", "item.completed"):
            ctx.work_started = True
            ctx.record_progress()
            item = ev.get("item")
            if not isinstance(item, dict):
                raise ValueError("invalid Codex item")
            if item.get("type") == "collab_tool_call":
                show_collab(item, etype == "item.completed")
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                ctx.record_output(item["text"])
            if item.get("type") != "reasoning":
                st["final_text"] = ""
        if etype == "turn.started":
            st["final_text"] = ""
        elif etype == "thread.started":
            st["sid"] = ev.get("thread_id", "")
            if st["sid"]:
                ctx.record_session(st["sid"])
                ctx.record_status(etype)
        elif etype == "item.started":
            flush_pending_note()
            if item.get("type") == "command_execution":
                cstr = item.get("command", "")
                if isinstance(cstr, str) and TEST_BUILD_RE.search(cstr):
                    ctx.active_tests.setdefault(item.get("id", ""), time.monotonic())
                    if (time.monotonic() - st["last_test_announce"]) >= 15.0:
                        ui.sub("test", "running")
                        st["last_test_announce"] = time.monotonic()
        elif etype == "item.completed":
            itype = item.get("type", "")
            if itype == "agent_message":
                txt = item.get("text", "")
                if txt.strip():
                    flush_pending_note()
                    st["last_agent_text"] = txt
                    if item.get("phase") in (None, "final_answer"):
                        st["final_text"] = txt
                    st["pending_note"] = txt
            elif itype == "reasoning":
                if not st["pending_note"]:
                    rtxt = item.get("text") or ""
                    if not rtxt and isinstance(item.get("summary"), list):
                        rtxt = "\n".join(
                            s.get("text", "") if isinstance(s, dict) else str(s)
                            for s in item["summary"]
                        )
                    if isinstance(rtxt, str) and rtxt.strip():
                        ui.thought(rtxt)
            elif itype == "file_change":
                flush_pending_note()
                st["steps"] += 1
                paths = []
                for ch in item.get("changes") or []:
                    p = ch.get("path", "")
                    if p:
                        paths.append(short_path(p, ctx.repo))
                if paths:
                    sig_str = ", ".join(dict.fromkeys(paths))
                    if sig_str != st["last_files_sig"]:
                        ui.sub("edit", sig_str)
                        st["last_files_sig"] = sig_str
            elif itype == "command_execution":
                flush_pending_note()
                st["steps"] += 1
                iid = item.get("id", "")
                rc_cmd = item.get("exit_code")
                if iid in ctx.active_tests:
                    ctx.active_tests.pop(iid)
                    if rc_cmd not in (0, None):
                        ui.sub("warn", f"test failed (exit={rc_cmd}), fixing...")
                        st["last_test_announce"] = -1e9
            elif itype in ("mcp_tool_call", "web_search"):
                flush_pending_note()
                st["steps"] += 1
        elif etype == "turn.completed":
            st["pending_note"] = ""
            st["is_error"] = False
            ctx.record_status(etype)
        elif etype == "turn.failed":
            st["is_error"] = True
            err = ev.get("error")
            if isinstance(err, dict):
                emsg = err.get("message") or json.dumps(err, ensure_ascii=False)
            else:
                emsg = ev.get("message") or err or str(ev)
            detail = str(emsg)
            ctx.record_status(f"{etype}: {detail}", error=True)
            ui.status("warn", f"error: {detail}")
        elif etype == "error":
            st["is_error"] = True  # A later turn.completed can confirm recovery.
            detail = str(ev.get("message") or ev)
            ctx.record_status(f"{etype}: {detail}", error=True)
            ui.status("warn", f"retry: {detail}")

    def heartbeat() -> None:
        ui.heartbeat(a.heartbeat, st["steps"], ctx)

    with staged_report(stage):
        with ctx.events_file.open("w", encoding="utf-8") as ev_out:
            rc = execute(
                ctx,
                cmd,
                feed_bytes=None if ctx.fixed_review_target else ctx.prompt.encode("utf-8"),
                sink=jsonl_sink(ctx, ev_out, handle_event),
                heartbeat=heartbeat,
            )
        if rc == 0 and st["is_error"]:
            rc = 1
        rc = write_report(ctx, st["final_text"], rc, ui, "agent_message",
                          stage=stage, partial=st["last_agent_text"])
    return rc, st["steps"], ""
