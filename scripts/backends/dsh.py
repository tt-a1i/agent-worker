"""dsh-TUI (`dsh-tui run` with native `dsh --profile headless` fallback) adapter."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import stat
import time

from scripts.config import WINDOWS, _BackendNotFound, _find_on_path, resolve_bin
from scripts.reporting import (
    Ctx, LOWERCASE_BASH_TOOLS, LOWERCASE_EDIT_TOOLS, LOWERCASE_TASK_TOOLS, TEST_BUILD_RE, UI,
    clean_progress_text, parse_tool_args, short_path, worker_instructions, write_report,
)
from scripts.runtime import execute, jsonl_sink, private_prompt

DSH_EDIT_TOOLS = LOWERCASE_EDIT_TOOLS | frozenset({"str_replace_editor"})
DSH_BASH_TOOLS = LOWERCASE_BASH_TOOLS | frozenset({"pwsh", "bash_persistent"})
DSH_TASK_TOOLS = LOWERCASE_TASK_TOOLS | frozenset({"subagent_fork"})
DSH_EXIT_RE = re.compile(r"\[(?:exit code: |Command finished with exit code )(-?\d+)\]")
DSH_PATCH_HEADER_RE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", re.MULTILINE)
STR_REPLACE_WRITE_COMMANDS = frozenset({"create", "str_replace", "insert"})
NATIVE_DSH_FALLBACK_BINS = (
    (
        r"%LOCALAPPDATA%\pnpm\dsh.cmd",
        r"%APPDATA%\npm\dsh.cmd",
        r"%USERPROFILE%\.local\bin\dsh.exe",
    )
    if WINDOWS else
    (
        "~/Library/pnpm/dsh",
        "~/.local/share/pnpm/dsh",
        "~/.npm-global/bin/dsh",
        "~/.local/bin/dsh",
        "/opt/homebrew/bin/dsh",
        "/usr/local/bin/dsh",
    )
)


def split_model_spec(spec: str) -> tuple[str, str]:
    provider, _, model = spec.strip().partition("/")
    return provider.strip(), model.strip()


def _model_patch(model_spec: str, effort: str) -> str:
    provider, model = split_model_spec(model_spec)
    config = {"provider": provider, "model": model}
    if effort:
        config["reasoningEffort"] = effort
    return json.dumps([{"id": "agent-default-model", "config": config}], ensure_ascii=False)


def _resolve_node(cwd: str) -> str | None:
    node = os.path.expanduser(os.environ.get("DSH_TUI_CLI_NODE", "").strip() or "node")
    if os.path.dirname(node):
        path = os.path.abspath(os.path.join(cwd, node))
        return path if os.path.isfile(path) else None
    found, inaccessible = _find_on_path(node)
    return found or inaccessible


def _native_dsh_cmd(cwd: str) -> list[str]:
    js_bin = os.environ.get("DSH_TUI_CLI_DSH_BIN", "").strip()
    if js_bin:
        path = os.path.expanduser(js_bin)
        if not os.path.isabs(path):
            path = os.path.abspath(os.path.join(cwd, path))
        if path.lower().endswith((".js", ".mjs", ".cjs")) and os.path.isfile(path):
            node = _resolve_node(cwd)
            if node:
                return [node, path]
    found, inaccessible = _find_on_path("dsh")
    if found or inaccessible:
        return [found or inaccessible]
    for cand in NATIVE_DSH_FALLBACK_BINS:
        path = os.path.expanduser(os.path.expandvars(cand) if WINDOWS else cand)
        if not os.path.isabs(path):
            continue
        try:
            regular = stat.S_ISREG(os.stat(path).st_mode)
        except PermissionError:
            inaccessible = inaccessible or path
            continue
        except OSError:
            continue
        if regular and (WINDOWS or os.access(path, os.X_OK)):
            return [path]
        if regular:
            inaccessible = inaccessible or path
    if inaccessible:
        return [inaccessible]
    raise _BackendNotFound(errno.ENOENT, os.strerror(errno.ENOENT), "dsh")


def _dsh_edit_paths(name: str, args: dict) -> list[str]:
    if name == "str_replace_editor":
        if str(args.get("command") or "").strip().lower() not in STR_REPLACE_WRITE_COMMANDS:
            return []
        value = args.get("path")
        return [value.strip()] if isinstance(value, str) and value.strip() else []
    paths = []
    for key, value in args.items():
        if not isinstance(value, str) or not value.strip():
            continue
        norm = key.casefold().replace("_", "")
        if norm in ("filepath", "path", "targetfile", "notebookpath"):
            paths.append(value.strip())
        elif norm in ("patch", "patchtext", "diff") or (name in ("apply_patch", "patch") and norm == "input"):
            paths.extend(match.strip() for match in DSH_PATCH_HEADER_RE.findall(value))
    return list(dict.fromkeys(path.rstrip("\r") for path in paths if path.strip()))


def _dsh_test_exit(result) -> int | None:
    if not isinstance(result, str) or not result:
        return None
    matches = DSH_EXIT_RE.findall(result[-1024:])
    if not matches:
        return None
    try:
        return int(matches[-1])
    except ValueError:
        return None


def _dsh_error_parts(ev: dict) -> tuple[str, str]:
    error = ev.get("error")
    code = ev.get("code")
    message = ev.get("message")
    if isinstance(error, dict):
        code = code or error.get("code")
        message = message or error.get("message")
    elif isinstance(error, str) and not message:
        message = error
    code_text = str(code).strip() if code is not None else ""
    msg_text = str(message).strip() if message is not None else ""
    if code_text and msg_text:
        return code_text, f"{code_text}: {msg_text}"
    return code_text, msg_text or code_text or "unknown error"


def _dsh_reason_error(reason) -> str:
    if not isinstance(reason, dict):
        return ""
    kind = str(reason.get("kind") or "").strip()
    if not kind or kind == "completed":
        return ""
    error = reason.get("error")
    if isinstance(error, dict):
        code = str(error.get("code") or "").strip()
        message = str(error.get("message") or "").strip()
        if code and message:
            return f"{kind}: {code}: {message}"
        if message or code:
            return f"{kind}: {message or code}"
    detail = reason.get("reason")
    if isinstance(detail, dict):
        detail = detail.get("kind") or json.dumps(detail, ensure_ascii=False)
    return f"{kind}: {detail}" if detail else kind


class _DshStream:
    def __init__(self, ctx: Ctx, ui: UI):
        self.ctx = ctx
        self.ui = ui
        self.steps = 0
        self.error_seen = False
        self.turn_failed = False
        self.session_seen = False
        self.adapter_unavailable = False
        self.final_text = ""
        self.last_text = ""
        self.completed = False
        self.pending_text: list[str] = []
        self.seen_tools: set[str] = set()
        self.announced_tools: set[str] = set()
        self.last_test_announce = -1e9

    @property
    def failed(self) -> bool:
        return self.error_seen or self.turn_failed

    def _flush_note(self) -> None:
        note = clean_progress_text("\n\n".join(self.pending_text))
        self.pending_text.clear()
        if note:
            self.ui.note(note)

    def _record_sid(self, sid) -> None:
        if not isinstance(sid, str) or not sid.strip():
            return
        sid = sid.strip()
        if self.ctx.a.resume is not None and sid != self.ctx.a.resume:
            return
        if sid != self.ctx.sid:
            self.ctx.record_session(sid)

    def _record_error(self, detail: str) -> None:
        auth_error = self.ctx.auth_or_connection_error
        self.ctx.record_status(detail, error=True)
        self.ctx.auth_or_connection_error |= auth_error
        self.ui.sub("warn", f"dsh-TUI error: {detail}")

    def _record_event_error(self, code: str, detail: str) -> None:
        self.error_seen = True
        self.completed = False
        self.final_text = ""
        # Keep a more specific turn_end reason over dst's sanitized TASK_FAILED summary.
        if code == "TASK_FAILED" and self.ctx.last_status and not self.ctx.last_status.startswith("TASK_FAILED"):
            self.ui.sub("warn", f"dsh-TUI error: {detail}")
            return
        self._record_error(detail)

    def handle(self, ev: dict) -> None:
        etype = ev.get("type")
        if etype == "session":
            self.session_seen = True
            self._record_sid(ev.get("sessionId"))
            return
        if etype == "status":
            phase = ev.get("phase")
            if phase == "step_start":
                self._flush_note()
            elif phase == "turn_end":
                self.ctx.active_tests.clear()
                detail = _dsh_reason_error(ev.get("reason"))
                # Headless runs may continue into another turn (e.g. after subagents); the last turn_end decides.
                self.turn_failed = bool(detail)
                if detail:
                    self._record_error(detail)
            return
        if etype == "thinking":
            text = ev.get("text")
            if isinstance(text, str) and text.strip():
                self.ctx.record_progress()
                self.ui.thought(text)
            return
        if etype == "text":
            text = ev.get("text")
            if isinstance(text, str) and text.strip():
                self.ctx.record_progress()
                self.pending_text.append(text)
                self.last_text = text
                self.ctx.record_output(text)
            return
        if etype == "tool_call":
            self._handle_tool_call(ev)
            return
        if etype == "tool_result":
            self._handle_tool_result(ev)
            return
        if etype == "error":
            code, detail = _dsh_error_parts(ev)
            if code == "ADAPTER_UNAVAILABLE" and not self.session_seen and not self.steps:
                self.adapter_unavailable = True
                return
            self._record_event_error(code, detail)
            return
        if etype in ("result", "final"):
            self.ctx.active_tests.clear()
            self._record_sid(ev.get("sessionId"))
            if etype == "result":
                ok = ev.get("ok") is True
                if not ok:
                    code, detail = _dsh_error_parts(ev)
                    self._record_event_error(code, detail)
            else:
                reason = ev.get("reason")
                ok = isinstance(reason, dict) and reason.get("kind") == "completed"
                if not ok:
                    self._record_event_error("", _dsh_reason_error(reason) or "final: missing completed reason")
            if ok and not self.failed:
                text = ev.get("text")
                if isinstance(text, str):
                    self.final_text = text
                    self.completed = True

    def _handle_tool_call(self, ev: dict) -> None:
        self._flush_note()
        self.ctx.work_started = True
        self.ctx.record_progress()
        raw_id = ev.get("callId")
        call_id = raw_id if isinstance(raw_id, str) and raw_id else ""
        if not call_id or call_id not in self.seen_tools:
            self.steps += 1
            if call_id:
                self.seen_tools.add(call_id)
        if call_id and call_id in self.announced_tools:
            return
        name = str(ev.get("tool") or "").strip().lower()
        args = parse_tool_args(ev.get("input"))
        if not args:
            return
        if name in DSH_EDIT_TOOLS:
            paths = _dsh_edit_paths(name, args)
            if paths:
                if call_id:
                    self.announced_tools.add(call_id)
                for path in paths:
                    self.ui.sub("edit", short_path(path, self.ctx.repo))
        elif name in DSH_TASK_TOOLS:
            if call_id:
                self.announced_tools.add(call_id)
            desc = args.get("description") or args.get("prompt") or "subagent"
            self.ui.sub("agent", str(desc))
        elif name in DSH_BASH_TOOLS:
            command = args.get("command")
            if isinstance(command, str) and TEST_BUILD_RE.search(command):
                if call_id:
                    self.announced_tools.add(call_id)
                    self.ctx.active_tests.setdefault(call_id, time.monotonic())
                now = time.monotonic()
                if (now - self.last_test_announce) >= 15.0:
                    self.ui.sub("test", "running")
                    self.last_test_announce = now

    def _handle_tool_result(self, ev: dict) -> None:
        self.ctx.record_progress()
        raw_id = ev.get("callId")
        call_id = raw_id if isinstance(raw_id, str) else ""
        if not call_id or call_id not in self.ctx.active_tests:
            return
        self.ctx.active_tests.pop(call_id, None)
        exit_code = _dsh_test_exit(ev.get("result"))
        if exit_code not in (0, None):
            self.ui.sub("warn", f"test failed (exit={exit_code}), fixing...")
        elif ev.get("status") == "error":
            self.ui.sub("warn", "test failed, fixing...")


def run_dsh(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    tui_bin = resolve_bin("dsh", cwd=ctx.repo)
    permission = "read-only" if ctx.is_review else "danger-full-access"
    prompt = f"{worker_instructions(ctx)}\n\n{ctx.prompt}".encode("utf-8")

    with contextlib.ExitStack() as stack:
        patch_path = None

        def ensure_patch():
            nonlocal patch_path
            if patch_path is None:
                patch_path = stack.enter_context(private_prompt(ctx, _model_patch(ctx.model, ctx.effort), ".json"))
            return patch_path

        cmd = [tui_bin, "run", "--output-format", "stream-json", "--cwd", ctx.repo, "--permission-mode", permission]
        if a.resume is not None:
            cmd.extend(["--session-id", a.resume])
        if ctx.model and ctx.effort:
            # dst appends its own --provider/--model overlay without reasoningEffort, so use a patch instead.
            cmd.extend(["--patch", str(ensure_patch())])
        elif ctx.model:
            provider, model = split_model_spec(ctx.model)
            cmd.extend(["--provider", provider, "--model", model])

        stream = _DshStream(ctx, ui)
        with ctx.events_file.open("w", encoding="utf-8") as ev_out:
            rc = execute(ctx, cmd, cwd=ctx.repo, feed_bytes=prompt,
                         sink=jsonl_sink(ctx, ev_out, stream.handle),
                         heartbeat=lambda: ui.heartbeat(a.heartbeat, stream.steps, ctx))

            # `dsh-tui run` rejects unvalidated DSH runtimes before starting any subprocess; retry natively.
            if (stream.adapter_unavailable and rc == 3 and not stream.session_seen and not stream.steps
                    and not ctx.work_started and not stream.last_text and not ctx.sid and not ctx.failure_kind
                    and not ctx.canceled and not ctx.timed_out):
                native_cmd = [*_native_dsh_cmd(ctx.repo), "--profile", "headless"]
                if ctx.model:
                    native_cmd.extend(["--patch", str(ensure_patch())])
                native_cmd.extend(["--", "--json", "--permission-mode", permission])
                if a.resume is not None:
                    native_cmd.extend(["--session-id", a.resume])
                native_cmd.append("-")
                ui.sub("info", "dsh-tui run 未验证当前 DSH 版本，改用原生 dsh headless" if ctx.uses_cjk else
                       "dsh-tui run does not validate this DSH runtime; using native dsh headless")
                # Both logs span attempts so failure.md keeps the dst rejection reason.
                with ctx.stderr_file.open("a", encoding="utf-8") as log:
                    log.write("\n--- dsh-tui run unavailable (exit 3), fallback to native dsh headless ---\n")
                ctx.record_status("")
                stream = _DshStream(ctx, ui)
                rc = execute(ctx, native_cmd, cwd=ctx.repo, feed_bytes=prompt,
                             sink=jsonl_sink(ctx, ev_out, stream.handle),
                             heartbeat=lambda: ui.heartbeat(a.heartbeat, stream.steps, ctx),
                             stderr_mode="a")

    report = stream.final_text if stream.completed else ""
    failed = stream.failed
    if rc == 0 and not failed and not report.strip() and not ctx.failure_kind:
        ctx.failure_kind = "missing_report"
        detail = "dsh-TUI 未返回包含正文的完整答复" if ctx.uses_cjk else "dsh-TUI did not return a complete final answer"
        ctx.record_status(detail, error=True)
        ui.status("warn", "missing final report")
        failed = True
    rc = write_report(ctx, report, rc or int(failed), ui, "result", partial=stream.last_text)
    return rc, stream.steps, ""
