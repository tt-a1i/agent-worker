"""Progress UI, run records, report validation and failure diagnostics."""
from __future__ import annotations

import contextlib
import errno
import json
import ntpath
import os
import pathlib
import re
import shutil
import signal
import sys
import tempfile
import time
import unicodedata

from scripts.config import BACKEND_SPECS, ISOLATED_BACKENDS, PI_EFFORTS, WINDOWS, resolve_model_effort

TEST_BUILD_RE = re.compile(
    r"\b(vitest|jest|pytest|unittest|ctest|cargo\s+(?:test|check|clippy|build)|go\s+test|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|build|check|lint|typecheck)|"
    r"swift\s+(?:build|test)|xcodebuild|tsc\b|run-tests|just\s+(?:t|l|test|check)|make\s+(?:test|check|build))\b"
)
PROGRESS_HINT = "工具调用之间的过渡进度说明必须使用一句简短中文（不带 Markdown 标题或列表）；最终报告语言按用户任务要求。"
PROGRESS_HINT_EN = (
    "Between tool calls, keep transitional progress notes to one brief sentence in the prompt's language "
    "(no Markdown headings or lists); write the final report in the language requested by the task."
)
DEFAULT_WRITE_BOUNDARIES = (
    "除非任务明确要求，否则不要执行 git commit 或 git push，"
    "不要读取或修改密钥/凭证，不要安装未请求的依赖，也不要在仓库内创建报告文件（最终回复会自动保存）。"
)
DEFAULT_WRITE_BOUNDARIES_EN = (
    "Unless explicitly requested by the task, do not run git commit or git push, "
    "do not read or modify secrets/credentials, do not install unrequested dependencies, "
    "and do not create report files inside the repository (your final response is saved automatically)."
)
ANSI_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|\x1b?\Z)"
                     r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c|\x1b?\Z)"
                     r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|\Z)|\x1b[ -/]+(?:[0-~]|\Z)|\x1b(?:[@-Z\\-_]|\Z)")
RULE_LINE = "─" * 50
BODY_WIDTH = 58
TIMELINE_RAIL = "      │"
TOKEN_RE = re.compile(r"[A-Za-z0-9_./:@+-]+| +|[^A-Za-z0-9_./:@+-]")
WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "StrReplaceFile", "WriteFile")
BASH_TOOLS = ("Bash", "Shell")
TASK_TOOLS = ("Task", "Agent", "Subagent")

LAST_OUTPUT_LIMIT = 2048
THINK_INTERVAL = 12.0
AUTH_CONNECTION_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?(?: (?:status|error))?|api error|status(?: code)?)[:= ]+(?:401|403)\b"
    r"|\b(?:401 Unauthorized|403 Forbidden|authentication[ _](?:failed|required|error)|not logged in)\b"
    r"|\b(?:invalid_api_key|no api[ _-]key found)\b"
    r"|\b(?:(?:invalid|incorrect|missing|expired) api[ _-]key|api[ _-]key (?:is )?(?:invalid|missing|required|not set))\b"
    r"|\b(?:(?:api|proxy|provider|upstream) connection (?:refused|failed|timed out)|econnrefused)\b"
    r"|\b(?:failed to connect to (?:the )?(?:api|proxy|provider)|(?:unknown|unsupported|unconfigured) model provider)\b",
    re.IGNORECASE,
)
LOWERCASE_EDIT_TOOLS = frozenset({
    "edit", "write", "multi_edit", "multiedit", "notebook_edit",
    "str_replace", "strreplacefile", "write_file", "writefile", "create_file", "patch", "apply_patch",
})
LOWERCASE_BASH_TOOLS = frozenset({"bash", "shell", "exec", "command"})
LOWERCASE_TASK_TOOLS = frozenset({"task", "agent", "subagent", "dispatch"})


def fmt_elapsed(t0: float) -> str:
    sec = max(0, int(time.monotonic() - t0))
    minutes, seconds = divmod(sec, 60)
    if minutes < 100:
        return f"{minutes:02d}:{seconds:02d}"
    hours, remaining_minutes = divmod(minutes, 60)
    if hours < 10:
        return f"{hours}h{remaining_minutes:02d}m"
    return f"{min(hours, 99):02d}h+ "


CREDENTIAL_RE = re.compile(
    r"\b(?:sk-[a-z0-9_-]{6,}|gh[pousr]_[a-z0-9_]{6,}|github_pat_[a-z0-9_]{6,})"
    r"|(\bbearer[ \t]+)[a-z0-9._~+/=-]+"
    r"""|(\b(?:[\w-]+[_-])?(?:api[_-]?key|access[_-]?key|token|key|secret|password)["']?[ \t]*[:=][ \t]*["']?)"""
    r"""(?:bearer[ \t]+)?[^\[\s"',;&}\]]+""",
    re.IGNORECASE,
)


def redact(text: str) -> str:
    return CREDENTIAL_RE.sub(lambda m: (m[1] or m[2] or "") + "[REDACTED]", ANSI_RE.sub("", text))


def duration(seconds: float) -> str:
    minutes, sec = divmod(max(0, int(seconds)), 60)
    return (f"{minutes}m" if minutes else "") + (f"{sec}s" if sec or not minutes else "")


def safe_print(text: str = "") -> float:
    try:
        print(redact(text), flush=True)
    except BrokenPipeError:
        pass
    return time.monotonic()


def short_path(p: str, root: str) -> str:
    windows_path = WINDOWS or WINDOWS_ABSOLUTE_RE.match(p) or WINDOWS_ABSOLUTE_RE.match(root)
    path = ntpath if windows_path else os.path
    pure = pathlib.PureWindowsPath if windows_path else pathlib.PurePosixPath

    def canonical(value: str) -> str:
        try:
            return path.realpath(value)
        except (OSError, ValueError):
            return path.abspath(value)

    real_p = canonical(p)

    def relative_to(base: str):
        try:
            if path.commonpath([path.normcase(real_p), path.normcase(base)]) == path.normcase(base):
                return path.relpath(real_p, base)
        except ValueError:  # Different Windows drives
            pass
        return None

    rp = relative_to(canonical(root))
    if rp is not None:
        parts = pure(rp).parts
        return path.join(*parts[-3:]) if len(parts) > 4 else rp
    parts = pure(p).parts
    if len(parts) <= 3:
        return p
    temp_dir = tempfile.gettempdir()
    temp_relative = relative_to(canonical(temp_dir))
    if temp_relative is not None:
        return path.join(temp_dir, *pure(temp_relative).parts[-2:])
    return path.join(*parts[-3:])


def char_width(ch: str) -> int:
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    cp = ord(ch)
    if cp >= 0x1F300 or (0x2600 <= cp <= 0x27BF) or (0x2300 <= cp <= 0x23FF):
        return 2
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def disp_width(text: str) -> int:
    return sum(char_width(c) for c in text)


def _split_long_token(tok: str, max_w: int) -> list[str]:
    out: list[str] = []
    cur: list[str] = []
    w = 0
    for ch in tok:
        cw = char_width(ch)
        if cur and w + cw > max_w:
            out.append("".join(cur))
            cur = [ch]
            w = cw
        else:
            cur.append(ch)
            w += cw
    if cur:
        out.append("".join(cur))
    return out


def wrap_display_lines(text: str, max_w: int) -> list[str]:
    out: list[str] = []
    for para in text.splitlines():
        para = para.strip()
        if not para:
            continue
        cur = ""
        cur_w = 0
        for tok in TOKEN_RE.findall(para):
            if tok.isspace():
                if cur and cur_w + 1 <= max_w:
                    cur += " "
                    cur_w += 1
                continue
            tw = disp_width(tok)
            if tw > max_w:
                if cur.rstrip():
                    out.append(cur.rstrip())
                    cur, cur_w = "", 0
                pieces = _split_long_token(tok, max_w)
                out.extend(pieces[:-1])
                cur = pieces[-1]
                cur_w = disp_width(cur)
            elif cur and cur_w + tw > max_w:
                out.append(cur.rstrip())
                cur = tok
                cur_w = tw
            else:
                cur += tok
                cur_w += tw
        if cur.rstrip():
            out.append(cur.rstrip())
    return out


def clean_progress_text(text: str) -> str:
    cleaned = redact(text).strip()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("…", "...")
    cleaned = re.sub(r"`([^`\n]+)`", r"\1", cleaned)
    cleaned = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", cleaned)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    return "\n".join(lines)


def format_timeline_block(icon: str, text: str, ts: str | None = None) -> str:
    lines = wrap_display_lines(clean_progress_text(text), BODY_WIDTH) or [""]
    if len(lines) > 4:
        lines = lines[:3] + [lines[3][: max(1, len(lines[3]) - 3)].rstrip() + "..."]

    icon_prefix = f"{icon} "
    indent = " " * disp_width(icon_prefix)
    rail = TIMELINE_RAIL if ts is None else f"{ts} │"
    rendered = [f"{rail} {icon_prefix}{lines[0]}"]
    rendered.extend(f"{TIMELINE_RAIL} {indent}{line}" for line in lines[1:])
    return "\n".join(rendered)


def truncate_display_width(text: str, max_w: int) -> str:
    if disp_width(text) <= max_w:
        return text
    limit = max(1, max_w - 3)
    out: list[str] = []
    w = 0
    for ch in text:
        cw = char_width(ch)
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
    return "".join(out).rstrip() + "..."


def summarize_thought(text: str, max_w: int = BODY_WIDTH) -> str:
    cleaned = clean_progress_text(text)
    if not cleaned:
        return ""
    first = cleaned.splitlines()[0].strip()
    first = re.sub(r"^(?:#+\s*|[-*•]\s*|\d+[.)]\s*)", "", first).strip()
    if not first:
        return ""
    if disp_width(first) > max_w:
        for sep in ("。", "！", "？", ". ", "; ", "；"):
            idx = first.find(sep)
            if idx > 0:
                cand = first[: idx + (1 if sep in "。！？；" else 0)].strip()
                if 10 <= disp_width(cand) <= max_w:
                    return cand
        return truncate_display_width(first, max_w)
    return first


def content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "".join(parts)
    return ""


def extract_thinking(msg_or_ev: dict) -> str:
    rc = msg_or_ev.get("reasoning_content")
    if isinstance(rc, str) and rc.strip():
        return rc
    content = msg_or_ev.get("content")
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("thinking", "think", "reasoning"):
                val = block.get("thinking") or block.get("think") or block.get("text") or ""
                if isinstance(val, str) and val.strip():
                    parts.append(val)
        return "\n".join(parts)
    return ""


def parse_tool_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def fmt_cost(total_cost_usd, total_credits) -> str:
    if isinstance(total_cost_usd, (int, float)) and total_cost_usd > 0:
        return f" · ${total_cost_usd:.2f}"
    if isinstance(total_credits, (int, float)):
        return f" · {total_credits:.2f} credits"
    return ""


def handle_tools(tools, ctx, ui, steps_ref: dict, seen: set) -> None:
    for idx, tc in enumerate(tools or []):
        if not isinstance(tc, dict):
            continue
        tid = str(tc.get("id") or "")
        key = tid or f"anon:{idx}:{json.dumps(tc, sort_keys=True, ensure_ascii=False)}"
        if key in seen:
            continue
        seen.add(key)
        steps_ref["steps"] += 1
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        tname = fn.get("name") or tc.get("name") or ""
        args = parse_tool_args(fn.get("arguments", tc.get("arguments", {})))
        if tname in EDIT_TOOLS:
            fp = args.get("path") or args.get("file_path") or ""
            if fp:
                ui.sub("✏️", short_path(str(fp), ctx.repo))
        elif tname in BASH_TOOLS:
            cmdstr = args.get("command", "")
            if isinstance(cmdstr, str) and TEST_BUILD_RE.search(cmdstr):
                if tid:
                    ctx.active_tests.setdefault(tid, time.monotonic())
                ui.sub("🧪", "运行测试/检查中…")
        elif tname in TASK_TOOLS:
            desc = args.get("description") or args.get("subagent_type") or "subagent"
            ui.sub("🤝", f"子代理: {desc}")


class UI:
    def __init__(self, thinking_mode: str = "auto"):
        self.t0 = time.monotonic()
        self.last_print = self.t0
        self.last_narrative = self.t0
        self.thinking_mode = thinking_mode
        self.last_thought = ""
        self.has_body = False
        self.last_sub = None

    def note(self, msg: str) -> None:
        self.last_narrative = time.monotonic()
        self.last_thought = ""
        self.status("💬", msg)

    def thought(self, raw: str) -> None:
        if self.thinking_mode == "off":
            return
        summary = summarize_thought(raw)
        if not summary or summary == self.last_thought:
            return
        now = time.monotonic()
        if self.thinking_mode == "auto" and (now - self.last_narrative) < THINK_INTERVAL:
            return
        self.last_thought = summary
        self.last_narrative = now
        self.status("💭", summary)

    def sub(self, icon: str, msg: str) -> None:
        clean_msg = msg.replace("…", "...")
        if self.last_sub == (icon, clean_msg):
            return
        if self.has_body:
            self.last_print = safe_print(format_timeline_block(icon, clean_msg))
        else:
            self.status(icon, clean_msg)
        self.last_sub = (icon, clean_msg)

    def status(self, icon: str, msg: str, *, wrap: bool = True) -> None:
        if self.has_body:
            safe_print(TIMELINE_RAIL)
        elapsed = self.elapsed()
        line = format_timeline_block(icon, msg, elapsed) if wrap else f"{elapsed} │ {icon} {msg}"
        self.last_print = safe_print(line)
        self.has_body = True
        self.last_sub = None

    def heartbeat(self, seconds: int, steps: int, ctx: Ctx) -> None:
        now = time.monotonic()
        if seconds <= 0 or now - self.last_print < seconds:
            return
        if ctx.backend == "devin" and not ctx.sid:
            detail = "Devin 会话尚未确认 · 暂时无法获取工具进度"
        elif ctx.active_tests:
            detail = f"测试运行中 {duration(now - min(ctx.active_tests.values()))}"
        else:
            idle = now - (ctx.last_event_at if ctx.last_event_at is not None else self.t0)
            if ctx.last_event_at is None or idle >= 120:
                detail = f"{duration(idle)} 未收到后端事件，进程仍在运行"
            else:
                detail = f"最近事件 {duration(idle)} 前"
        self.status("⏳", f"已执行 {steps} 步 · {detail}", wrap=False)

    def elapsed(self) -> str:
        return fmt_elapsed(self.t0)


def checkout_root(repo: pathlib.Path) -> pathlib.Path:
    repo = repo.resolve()
    return next((p for p in (repo, *repo.parents) if (p / ".git").exists()), repo)


def inside_checkout(path: pathlib.Path, repo: pathlib.Path) -> bool:
    return any(part == repo or (part.is_dir() and repo.is_dir() and part.samefile(repo))
               for part in (path, *path.parents))


def check_review_output(path: pathlib.Path, root: pathlib.Path) -> None:
    # Check both the directory entry (replace/unlink) and its destination (open).
    if (inside_checkout(path, root) or inside_checkout(path.resolve(), root)
            or (path.is_file() and path.stat().st_nlink > 1)):
        raise ValueError(f"--strict-read-only requires output paths outside the checkout without hard links: {path}")


class Ctx:
    def __init__(self, args, is_review: bool, fixed_review_target: bool):
        self.a = args
        self.backend = args.backend
        self.title = BACKEND_SPECS[self.backend].title
        self.repo = os.path.abspath(args.repo)
        self.repo_name = os.path.basename(self.repo.rstrip("/\\")) or self.repo
        self.mode = "resume" if args.resume else "fork" if args.fork else "review" if is_review else "exec"
        self.review_protection = BACKEND_SPECS[self.backend].review_protection if is_review else None
        if args.strict_read_only:
            root = checkout_root(pathlib.Path(self.repo))
            if args.out_file:
                check_review_output(pathlib.Path(os.path.abspath(args.out_file)), root)
            check_review_output(pathlib.Path(os.path.abspath(args.out_dir or tempfile.gettempdir())), root)
        if args.out_dir:
            self.out_dir = pathlib.Path(os.path.abspath(args.out_dir))
        else:
            self.out_dir = pathlib.Path(tempfile.mkdtemp(prefix=f"worker.{self.backend}."))
        self.out_file = (
            pathlib.Path(os.path.abspath(args.out_file)) if args.out_file else self.out_dir / "out.md"
        )
        self.events_file = self.out_dir / "events.jsonl"
        self.stderr_file = self.out_dir / "stderr.log"
        self.failure_file = self.out_dir / "failure.md"
        self.sid_file = self.out_dir / "sid"
        self.exit_file = self.out_dir / "exit"
        self.result_file = self.out_dir / "result.json"
        records = (self.events_file, self.stderr_file, self.failure_file, self.sid_file, self.exit_file, self.result_file)
        if self.backend in ("codex", "minimax"):
            self.stage_file = self.out_dir / f".out.stage.{os.getpid()}.md"
            records += (self.stage_file,)
        if args.strict_read_only:
            for path in (self.out_file, *records):
                check_review_output(path, root)
        report = self.out_file.resolve()
        for reserved in records:
            target = reserved.resolve()
            # Reserve these names even before the run creates them on a case-insensitive volume.
            same_parent = report.parent == target.parent or (
                report.parent.is_dir() and target.parent.is_dir() and report.parent.samefile(target.parent)
            )
            same_name = report.name.casefold() == target.name.casefold() and same_parent
            if same_name or report == target or (report.is_file() and target.is_file() and report.samefile(target)):
                raise ValueError(f"报告路径与运行记录冲突: {reserved}")
        # Never let a reused -d leak the previous run's terminal state.
        self.out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.result_file.unlink(missing_ok=True)
        self.exit_file.unlink(missing_ok=True)
        self.sid_file.unlink(missing_ok=True)
        if self.failure_file.is_file() or self.failure_file.is_symlink():
            self.failure_file.unlink(missing_ok=True)
        self.is_review = is_review
        self.fixed_review_target = fixed_review_target
        self.prompt = ""
        self.uses_cjk = False
        self.include_user_config = bool(args.include_user_config)
        self.auth_or_connection_error = False
        self.work_started = False
        self.started_at = time.monotonic()
        self.last_event_at = None
        self.last_progress_at = None
        self.active_tests = {}
        self.startup_busy = False
        self.startup_retried = False
        self.report_source = None
        self.failure_kind = None
        self.last_status = ""
        self.last_output = ""
        self.sid = ""
        self.missing_bin = False
        self.canceled = False
        self.timed_out = False
        self.deadline = None
        self.cancel_sig = int(signal.SIGTERM)
        self.model, self.effort = resolve_model_effort(args, is_review)

    def record_progress(self) -> None:
        # Exclude shutdown drains and final report processing from progress.
        if not self.timed_out and not self.canceled:
            self.last_progress_at = time.monotonic()

    def record_session(self, sid: str) -> None:
        if not isinstance(sid, str) or not sid.strip():
            return
        self.sid = sid
        if not self.a.ephemeral:
            self.out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.sid_file.write_text(sid + "\n", encoding="utf-8")

    def record_output(self, text: str, *, last_line: bool = False) -> None:
        visible = ANSI_RE.sub("", text).strip()
        if visible:
            if last_line:
                visible = visible[max(visible.rfind("\n"), visible.rfind("\r")) + 1:]
            # One extra character lets excerpt() detect truncation even for ASCII.
            self.last_output = visible[-(LAST_OUTPUT_LIMIT + 1):]

    def record_status(self, detail: str, *, error: bool = False) -> None:
        detail = ANSI_RE.sub("", detail)
        self.last_status = redact(detail)[-1000:]
        self.auth_or_connection_error = error and bool(AUTH_CONNECTION_RE.search(detail))


def write_private_text(path: pathlib.Path, text: str) -> None:
    path.unlink(missing_ok=True)
    # Windows honors the owner write bit as the file's writable attribute.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def worker_instructions(ctx: Ctx) -> str:
    if ctx.uses_cjk:
        return PROGRESS_HINT if ctx.is_review else f"{PROGRESS_HINT} {DEFAULT_WRITE_BOUNDARIES}"
    return PROGRESS_HINT_EN if ctx.is_review else f"{PROGRESS_HINT_EN} {DEFAULT_WRITE_BOUNDARIES_EN}"


def log_error(ctx: Ctx, msg: str, mode: str = "a") -> None:
    try:
        with ctx.stderr_file.open(mode, encoding="utf-8") as log:
            log.write(msg + "\n")
    except OSError as exc:
        print(redact(f"❌ 无法写入日志 {ctx.stderr_file}: {exc}"), file=sys.stderr, flush=True)
    print(redact(msg), file=sys.stderr, flush=True)


@contextlib.contextmanager
def staged_report(stage: pathlib.Path):
    stage.unlink(missing_ok=True)
    try:
        yield
    finally:
        stage.unlink(missing_ok=True)


def write_report(ctx: Ctx, body: str, rc: int, ui: UI, source: str, *,
                 stage: pathlib.Path | None = None, partial: str = "") -> int:
    """Only a visible, final answer can complete a successful run."""
    if ctx.failure_kind == "invalid_event":
        rc = rc or 1
        ctx.record_status("后端事件格式异常，请检查 events.jsonl", error=True)
    try:
        if stage is not None and stage.is_file():
            staged = stage.read_text(encoding="utf-8")
            if ANSI_RE.sub("", staged).strip():
                body, source = staged, "stage"
                ctx.record_output(body)
        if not ANSI_RE.sub("", body).strip():
            if not rc:
                ctx.failure_kind = "missing_report"
                detail = f"{ctx.title} 未返回可信的非空最终报告"
                ctx.record_status(detail, error=True)
                ui.status("⚠️", detail)
                rc = 1
            body, source = partial, "partial"
        ctx.out_file.parent.mkdir(parents=True, exist_ok=True)
        if stage is not None and source == "stage":
            try:
                stage.replace(ctx.out_file)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                shutil.copy2(stage, ctx.out_file)
        else:
            with ctx.out_file.open("w", encoding="utf-8", newline="") as report:
                report.write(body)
        ctx.report_source = source if body.strip() else None
    except (OSError, UnicodeError) as exc:
        ctx.failure_kind = "report_write"
        log_error(ctx, f"❌ 无法写入报告 {ctx.out_file}: {exc}")
        return rc or 2
    return rc


def failure_action(ctx: Ctx, steps: int, stderr_tail: str) -> str:
    has_progress = bool(ctx.work_started or steps or ctx.sid)
    protected = ctx.review_protection in ("sandbox", "tools")
    if (not ctx.canceled and not ctx.timed_out and not ctx.include_user_config
            and ctx.backend in ISOLATED_BACKENDS and (protected or not has_progress)
            and (ctx.auth_or_connection_error or AUTH_CONNECTION_RE.search(stderr_tail))):
        return "当前为隔离模式，若使用中转或自定义配置，请加 --include-user-config 重试"
    if (ctx.backend in ("pi", "opencode") and not steps and not ctx.work_started and not ctx.canceled and not ctx.timed_out
            and (ctx.auth_or_connection_error or AUTH_CONNECTION_RE.search(stderr_tail))):
        return f"检查 {ctx.title} 所选模型的提供商认证和连接后再继续"
    long_run = ctx.last_progress_at is not None and time.monotonic() - ctx.started_at >= 600
    if ctx.timed_out and (steps >= 20 or long_run):
        review = "，保留原只读评审参数" if ctx.is_review else ""
        return f"先核对工作区改动和最后输出，省略 --timeout，用精简交接启动新会话{review}"
    if not protected and has_progress:
        action = "先检查工作区改动和失败原因"
        if ctx.is_review:
            return action + "，确认安全后再重新评审"
        if ctx.sid and not ctx.a.ephemeral:
            return action + "，再决定是否用 --resume 继续"
        return action + "，确认已完成的步骤后再继续"
    if ctx.timed_out:
        return "检查超时前的输出，再决定是否调整 --timeout"
    if ctx.canceled:
        return "检查取消前的输出，再决定是否继续"
    return "查看下方错误和日志，解决失败原因后再继续"


def read_stderr_tail(path: pathlib.Path, start: int = 0) -> str:
    limit = 4096
    try:
        with path.open("rb") as log:
            size = log.seek(0, os.SEEK_END)
            log.seek(max(size - limit, start))
            content = ANSI_RE.sub("", log.read(limit).decode("utf-8", errors="replace")).strip()
            if size > limit:
                return f"（仅末尾 {limit} 字节）\n" + content
            return content or "（无输出）"
    except OSError:
        return "（无法读取）"


def write_failure(ctx: Ctx, rc: int, state: str, steps: int, elapsed: str, action: str, tail: str) -> bool:
    status = ctx.last_status.strip() or "（无）"
    sid = redact(ctx.sid)[:256] or "（无）"
    extra = ""
    if ctx.timed_out:
        stopped = min(time.monotonic(), ctx.deadline) if ctx.deadline is not None else time.monotonic()
        age = "无有效进展" if ctx.last_progress_at is None else duration(stopped - ctx.last_progress_at)
        extra += f"- 最后有效进展距终止: {age}\n"
    if ctx.startup_retried:
        extra += "- MiniMax 启动时遇到 SQLite 锁 (exit 4)，已重试一次\n"

    def excerpt(block: str, limit: int) -> str:
        encoded = "\n".join(f"    {line}" for line in redact(block).splitlines()).encode("utf-8", errors="replace")
        if len(encoded) > limit:
            prefix = "    …\n    "
            budget = limit - len(prefix.encode("utf-8"))
            return prefix + encoded[-budget:].decode("utf-8", errors="ignore").lstrip()
        return encoded.decode("utf-8")

    body = (f"# 运行失败\n\n- 退出码: {rc}\n- 状态: {state}\n"
            f"- 超时: {'是' if state == '超时' else '否'}\n- 已执行步数: {steps}\n- 耗时: {elapsed}\n"
            f"{extra}- SID: {sid}\n- 下一步: {action}\n\n"
            f"## 最后一条结构化错误或状态\n\n{excerpt(status, 1024)}\n\n"
            f"## stderr.log 尾部\n\n{excerpt(tail, 4096)}\n")
    if ctx.last_output:
        body += f"\n## 中断前最后输出摘录\n\n{excerpt(ctx.last_output, LAST_OUTPUT_LIMIT)}\n"
    try:
        with ctx.failure_file.open("w", encoding="utf-8", newline="\n") as report:
            report.write(body)
        return True
    except OSError as exc:
        log_error(ctx, f"❌ 无法写入失败摘要 {ctx.failure_file}: {exc}")
        return False


def write_result(ctx: Ctx, ui: UI, rc: int, steps: int) -> None:
    # Only controlled labels and counts. Never copy prompts, errors, paths or session IDs.
    status = "canceled" if ctx.canceled else "timeout" if ctx.timed_out else "failed" if rc else "success"
    kind = ctx.failure_kind
    if ctx.canceled or ctx.timed_out:
        kind = status
    elif ctx.missing_bin:
        kind = "missing_binary"
    elif rc and not kind:
        kind = "backend_error"
    effort = ctx.effort or None
    if effort and effort not in (*PI_EFFORTS, "none", "ultra", "persistent"):
        effort = "other"
    record = {
        "backend": ctx.backend, "mode": ctx.mode, "effort": effort,
        "review_protection": ctx.review_protection, "status": status, "exit_code": rc,
        "failure_kind": kind, "steps": steps, "elapsed_seconds": round(time.monotonic() - ui.t0, 3),
        "work_started": bool(ctx.work_started or steps or rc == 0),
        "session_confirmed": bool(ctx.sid and not ctx.a.ephemeral),
        "startup_busy": ctx.startup_busy, "startup_retried": ctx.startup_retried,
        "report_complete": rc == 0, "report_source": ctx.report_source,
    }
    write_private_text(ctx.result_file, json.dumps(record, indent=2) + "\n")


def finish_run(ctx: Ctx, ui: UI, rc: int, steps: int = 0, cost: str = "") -> int:
    if ctx.canceled:
        rc = 128 + ctx.cancel_sig
    elif ctx.timed_out:
        rc = 124
    elif not rc and ctx.report_source in (None, "partial"):
        ctx.failure_kind = "missing_report"
        rc = 1
    try:
        # The checkout or its output directory may have been cleaned by the worker.
        ctx.out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if ctx.sid and not ctx.a.ephemeral and not ctx.sid_file.exists():
            ctx.record_session(ctx.sid)
    except OSError as exc:
        log_error(ctx, f"❌ 无法恢复运行记录: {exc}")
    try:
        write_result(ctx, ui, rc, steps)
    except OSError as exc:
        log_error(ctx, f"❌ 无法写入运行结果 {ctx.result_file}: {exc}")
        rc = rc or 2
    elapsed = ui.elapsed()
    if ui.has_body:
        safe_print(RULE_LINE)
    action = ""
    if rc == 0:
        safe_print(format_timeline_block("✅", f"完成 · {steps} 步{cost}", elapsed))
        safe_print(f"{TIMELINE_RAIL}    报告: {ctx.out_file}")
    else:
        state = "已取消" if ctx.canceled else "超时" if ctx.timed_out else "失败"
        safe_print(format_timeline_block("❌", f"{state} (exit {rc}) · {steps} 步", elapsed))
        if not ctx.missing_bin:
            tail = read_stderr_tail(ctx.stderr_file)
            action = failure_action(ctx, steps, tail)
            if write_failure(ctx, rc, state, steps, elapsed, action, tail):
                safe_print(f"{TIMELINE_RAIL}    失败摘要: {ctx.failure_file}")
        if ctx.stderr_file.is_file():
            safe_print(f"{TIMELINE_RAIL}    日志: {ctx.stderr_file}")
        if action:
            safe_print(f"{TIMELINE_RAIL}    提示: {action}")
    try:
        ctx.exit_file.write_text(f"{rc}\n", encoding="utf-8")
    except OSError as exc:
        log_error(ctx, f"❌ 无法写入退出码 {ctx.exit_file}: {exc}")
    return rc
