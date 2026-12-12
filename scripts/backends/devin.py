"""Devin CLI adapter."""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import time

from scripts.config import WINDOWS, resolve_bin
from scripts.reporting import (
    ANSI_RE, Ctx, UI, clean_progress_text, content_text, extract_thinking, handle_tools, log_error,
    worker_instructions, write_report,
)
from scripts.runtime import RawSink, execute, private_prompt

DEVIN_POLL_INTERVAL = 1.0


def _resolve_devin_sid(conn: sqlite3.Connection, sid: str) -> str:
    row = conn.execute("SELECT id FROM sessions WHERE id = ?", (sid,)).fetchone()
    if row:
        return str(row[0])
    rows = conn.execute(
        "SELECT id FROM sessions WHERE substr(id, 1, length(?)) = ? LIMIT 2", (sid, sid),
    ).fetchall()
    if len(rows) == 1:
        return str(rows[0][0])
    return ""


def _devin_main_chain(conn: sqlite3.Connection, sid: str) -> list[str]:
    row = conn.execute("SELECT main_chain_id FROM sessions WHERE id = ?", (sid,)).fetchone()
    if not row or row[0] in (None, ""):
        return []
    parents = {
        str(key): str(parent) if parent is not None else ""
        for key, parent in conn.execute(
            "SELECT node_id, parent_node_id FROM message_nodes WHERE session_id = ?", (sid,)
        ) if key not in (None, "")
    }
    chain = []
    key = str(row[0])
    while key and key in parents:
        chain.append(key)
        key = parents.pop(key)
    return [] if key else chain[::-1]


def _devin_messages(conn: sqlite3.Connection, sid: str, keys: list[str]) -> dict:
    messages = {}
    # Keep each query under SQLite's historical limit of 999 parameters.
    for start in range(0, len(keys), 998):
        batch = keys[start:start + 998]
        params = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"SELECT node_id, chat_message FROM message_nodes WHERE session_id = ? AND node_id IN ({params})",
            (sid, *batch),
        )
        for key, raw in rows:
            try:
                cm = json.loads(raw)
            except (TypeError, ValueError):
                cm = None
            messages[str(key)] = (raw, cm) if isinstance(cm, dict) and isinstance(raw, str) else ("", {})
    return messages


def _devin_is_user_input(message: dict) -> bool:
    metadata = message.get("metadata")
    # Devin also stores internal model context as user-role messages.
    return message.get("role") == "user" and (
        not isinstance(metadata, dict) or metadata.get("is_user_input", True) is True
    )


def _devin_finish_reasons(message: dict) -> list:
    metadata = message.get("metadata")
    reasons = [message.get("finish_reason"), message.get("stop_reason")]
    if isinstance(metadata, dict):
        reasons.append(metadata.get("finish_reason"))
    return reasons


def _devin_is_tool_message(message: dict, reasons: list) -> bool:
    if message.get("role") in ("tool", "function") or message.get("tool_calls") or message.get("function_call"):
        return True
    if any(reason in ("tool_calls", "tool_use", "function_call") for reason in reasons):
        return True
    blocks = message.get("content")
    return isinstance(blocks, list) and any(
        isinstance(block, dict) and block.get("type") in (
            "tool_use", "tool_call", "tool_result", "server_tool_use", "function_call", "function_call_output",
        ) for block in blocks
    )


def _devin_answer(message: dict, reasons: list) -> str:
    if message.get("role") != "assistant" or message.get("phase") not in (None, "", "final_answer"):
        return ""
    if any(reason not in (None, "", "stop", "end_turn") for reason in reasons):
        return ""
    text = ANSI_RE.sub("", content_text(message.get("content")))
    return text if text.strip() else ""


def _devin_report(conn: sqlite3.Connection, sid: str, chain: list[str], baseline: set[str],
                  prompt_node: str, prompt_texts: set[str], prompt_refs: set[str]) -> tuple[str, str]:
    body = ""
    last_output = ""
    final_possible = True
    matched_prompt = ""
    # Read the final snapshot in reverse, including rows already used for live progress.
    # Stop at the first pre-launch ancestor, even if Devin moved to a different branch.
    for end in range(len(chain), 0, -64):
        batch = chain[max(0, end - 64):end]
        messages = _devin_messages(conn, sid, batch)
        for key in reversed(batch):
            if key in baseline:
                return (body, last_output) if matched_prompt else ("", "")
            raw, message = messages[key]
            if not raw:
                return "", ""
            if _devin_is_user_input(message):
                text = content_text(message.get("content")).strip()
                if prompt_node:
                    return (body, last_output) if key == prompt_node and text in prompt_texts else ("", "")
                if matched_prompt:
                    if text == matched_prompt:
                        return "", ""
                elif not last_output or text not in prompt_texts:
                    return "", ""
                elif text in prompt_refs:
                    return body, last_output
                else:
                    matched_prompt = text
            elif not matched_prompt:
                if (not last_output and message.get("role") == "assistant"
                        and message.get("phase") in (None, "", "commentary", "final_answer")):
                    last_output = ANSI_RE.sub("", content_text(message.get("content"))).strip()
                if body or not final_possible:
                    continue
                reasons = _devin_finish_reasons(message)
                if _devin_is_tool_message(message, reasons):
                    final_possible = False
                else:
                    body = _devin_answer(message, reasons)
    return (body, last_output) if matched_prompt else ("", "")


def _devin_db_path() -> pathlib.Path:
    override = os.environ.get("AGENT_WORKER_DEVIN_DB") or os.environ.get("CLI_WORKER_DEVIN_DB")
    if override:
        return pathlib.Path(override).expanduser()
    if WINDOWS:
        for name in ("LOCALAPPDATA", "APPDATA"):
            root = os.environ.get(name)
            if root:
                candidate = pathlib.Path(root) / "devin" / "cli" / "sessions.db"
                if candidate.is_file():
                    return candidate
    return pathlib.Path("~/.local/share/devin/cli/sessions.db").expanduser()


def sqlite_readonly_uri(path: pathlib.Path) -> str:
    uri = path.as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        # SQLite needs an empty authority, followed by the UNC path's two slashes.
        uri = "file:////" + uri[len("file://"):]
    return f"{uri}?mode=ro"


def run_devin(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    bin_path = resolve_bin("devin", cwd=ctx.repo)
    full_prompt = f"{ctx.prompt.rstrip()}\n\n[注：{worker_instructions(ctx)}]\n"

    cmd = [bin_path, "--permission-mode", "dangerous", "--respect-workspace-trust", "false"]
    if ctx.model:
        cmd.extend(["--model", ctx.model])
    db_path = _devin_db_path()
    db_uri = sqlite_readonly_uri(db_path.resolve()) if db_path.is_file() else None
    real_repo = os.path.realpath(ctx.repo)
    st = {
        "sid": "", "steps": 0, "nodes_seen": set(), "tool_seen": set(), "prompt_node": "",
        "sid_written": False, "sid_locked": a.resume is not None,
        "ambiguous": False, "db_warned": False, "last_poll": -1e9, "show_events": True,
    }
    pre_sids = set()
    report_text = ""
    last_output = ""

    def warn_db_once(exc: Exception) -> None:
        if not st["db_warned"]:
            st["db_warned"] = True
            ui.status("warn", f"Devin session database error: {exc}")

    def first_input(conn: sqlite3.Connection, sid: str, chain: list[str]) -> tuple[str, str]:
        for start in range(0, len(chain), 64):
            batch = chain[start:start + 64]
            messages = _devin_messages(conn, sid, batch)
            for key in batch:
                raw, message = messages[key]
                if not raw:
                    return "", ""
                if _devin_is_user_input(message):
                    return key, content_text(message.get("content")).strip()
        return "", ""

    def poll_once(conn: sqlite3.Connection, ev_out, final: bool) -> None:
        nonlocal report_text, last_output
        conn.execute("BEGIN")
        if a.resume is None and not st["sid_locked"]:
            rows = conn.execute(
                "SELECT id FROM sessions WHERE working_directory = ? AND last_activity_at >= ?",
                (real_repo, launch_epoch),
            )
            candidates = [str(r[0]) for r in rows if str(r[0]) not in pre_sids]
            if not candidates:
                return
            if len(candidates) > 1 or (st["sid"] and st["sid"] != candidates[0]):
                prompts = {c: first_input(conn, c, _devin_main_chain(conn, c))[1] for c in candidates}
                refs = [c for c, text in prompts.items() if text in prompt_refs]
                matched = refs
                if final and not matched:
                    matched = [c for c, text in prompts.items() if text and text in prompt_texts]
                if len(matched) == 1:
                    st["sid"] = matched[0]
                    st["sid_locked"] = bool(refs)
                else:
                    if final:
                        st["ambiguous"] = True
                    return
            else:
                st["sid"] = candidates[0]

        sid = st["sid"]
        chain = _devin_main_chain(conn, sid) if sid else []
        if not chain:
            return

        if not st["sid_written"]:
            user_key, user_text = first_input(conn, sid, chain)
            if not user_text or user_text not in prompt_texts:
                return
            if user_text in prompt_refs:
                st["sid_locked"] = True
            # A plain prompt can be shared by concurrent runs. Hold its events
            # until the final poll unless the user message names our prompt file.
            if not final and not st["sid_locked"]:
                return
            ctx.record_session(sid)
            st["sid_written"] = True
            st["prompt_node"] = user_key

        if final:
            report_text, last_output = _devin_report(
                conn, sid, chain, baseline, st["prompt_node"], prompt_texts, prompt_refs,
            )
        unseen = [key for key in chain if key not in st["nodes_seen"]]
        messages = _devin_messages(conn, sid, unseen)
        conn.rollback()

        for key in unseen:
            raw, cm = messages[key]
            st["nodes_seen"].add(key)
            if _devin_is_user_input(cm):
                st["show_events"] = (
                    key == st["prompt_node"] if a.resume is None else content_text(cm.get("content")).strip() in prompt_texts
                )
            if not raw or not st["show_events"]:
                continue
            ev_out.write(raw.rstrip("\n") + "\n")
            ev_out.flush()
            ctx.last_event_at = time.monotonic()
            if cm.get("role") in ("assistant", "tool"):
                ctx.record_progress()
            if cm.get("role") == "tool":
                ctx.active_tests.pop(cm.get("tool_call_id"), None)
            if cm.get("role") == "assistant":
                think_txt = extract_thinking(cm)
                tools = cm.get("tool_calls") or []
                if tools:
                    txt = content_text(cm.get("content"))
                    if txt.strip():
                        cleaned = clean_progress_text(txt)
                        if cleaned:
                            ui.note(cleaned)
                    elif think_txt.strip():
                        ui.thought(think_txt)
                    handle_tools(tools, ctx, ui, st, st["tool_seen"])
                elif think_txt.strip():
                    ui.thought(think_txt)

    def poll_db(final: bool = False) -> bool:
        nonlocal db_path, db_uri
        if st["ambiguous"] or not db_ready:
            return False
        now = time.monotonic()
        if not final and (now - st["last_poll"]) < DEVIN_POLL_INTERVAL:
            return False
        st["last_poll"] = now
        if db_uri is None:
            db_path = _devin_db_path()
        if not db_path.is_file():
            return False
        if db_uri is None:
            db_uri = sqlite_readonly_uri(db_path.resolve())
        try:
            conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
        except sqlite3.Error as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                warn_db_once(exc)
            return False
        try:
            poll_once(conn, ev_out, final)
        except sqlite3.OperationalError as exc:
            text = str(exc)
            if "locked" not in text and "busy" not in text:
                warn_db_once(exc)
        except (sqlite3.DatabaseError, ValueError, TypeError, KeyError, OSError) as exc:
            warn_db_once(exc)
        else:
            return True
        finally:
            conn.close()
        return False

    baseline = set()
    db_ready = db_uri is not None or a.resume is None
    if db_uri is not None:
        try:
            conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
            try:
                conn.execute("BEGIN")
                if a.resume is None:
                    pre_sids = {str(r[0]) for r in conn.execute("SELECT id FROM sessions")}
                else:
                    sid = _resolve_devin_sid(conn, a.resume)
                    if sid:
                        baseline = {
                            str(r[0]) for r in conn.execute(
                                "SELECT node_id FROM message_nodes WHERE session_id = ?", (sid,)
                            )
                        }
                        st["nodes_seen"].update(baseline)
                        st["sid"] = sid
            finally:
                conn.close()
        except sqlite3.Error as exc:
            db_ready = False
            warn_db_once(exc)

    if a.resume is not None:
        cmd.extend(["-r", st["sid"] or a.resume])
        if st["sid"]:
            ctx.record_session(st["sid"])
            st["sid_written"] = True

    sink = RawSink()
    with private_prompt(ctx, full_prompt, ".txt") as prompt_file:
        prompt_refs = {str(prompt_file), f"@{prompt_file}"}
        prompt_texts = {ctx.prompt.strip(), full_prompt.strip(), *prompt_refs}
        cmd.extend(["--prompt-file", str(prompt_file), "-p"])
        with ctx.events_file.open("w", encoding="utf-8") as ev_out:
            launch_epoch = time.time() - 1.0
            rc = execute(
                ctx,
                cmd,
                cwd=ctx.repo,
                sink=sink,
                tick=poll_db,
                heartbeat=lambda: ui.heartbeat(a.heartbeat, st["steps"], ctx),
                select_timeout=1.0,
            )
            db_available = not ctx.missing_bin and poll_db(final=True)

    if not db_available:
        report_text = last_output = ""
    if not report_text and not ctx.missing_bin:
        if not db_available:
            reason = "会话数据库不可用"
        elif st["ambiguous"] or not st["sid_written"]:
            reason = "无法确定本次会话归属"
        else:
            reason = "主链中未找到最终文本"
        log_error(ctx, f"⚠️ Devin {reason}，回退到清理 ANSI 后的 stdout 报告")
    body = report_text or ANSI_RE.sub("", bytes(sink.data).decode("utf-8", errors="replace"))
    ctx.record_output(last_output or body, last_line=not last_output)
    rc = write_report(ctx, body, rc, ui, "sqlite" if report_text else "stdout")
    return rc, st["steps"], ""
