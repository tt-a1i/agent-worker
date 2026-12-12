#!/usr/bin/env python3
"""Unified worker runner: stream progress from coding CLIs and save reports to out.md."""
from __future__ import annotations

import argparse
import codecs
import contextlib
import ctypes
import datetime
import errno
import json
import math
import ntpath
import os
import pathlib
import platform
import queue
import random
import re
import selectors
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from ctypes import wintypes
from urllib.parse import urlsplit
from urllib.request import url2pathname

try:
    import tomllib
except ImportError:  # Python 3.9–3.10
    tomllib = None

TEST_BUILD_RE = re.compile(
    r"\b(vitest|jest|pytest|unittest|ctest|cargo\s+(?:test|check|clippy|build)|go\s+test|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|build|check|lint|typecheck)|"
    r"swift\s+(?:build|test)|xcodebuild|tsc\b|run-tests|just\s+(?:t|l|test|check)|make\s+(?:test|check|build))\b"
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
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
READ_ONLY_REVIEW = (
    "这是只读审查。禁止创建、修改或删除仓库中的任何文件，也禁止创建、修改或删除快照或临时产物。"
    "只做只读检查，并在最终回复中报告发现。"
)
READ_ONLY_REVIEW_EN = (
    "This is a read-only review. Do not create, modify, or delete any files, snapshots, or temporary artifacts "
    "in the repository. Inspect only and report your findings in your final response."
)
ANSI_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|\x1b?\Z)"
                     r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c|\x1b?\Z)"
                     r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|\Z)|\x1b[ -/]+(?:[0-~]|\Z)|\x1b(?:[@-Z\\-_]|\Z)")
RULE_LINE = "─" * 50
BODY_WIDTH = 58
TIMELINE_RAIL = "      │"
TOKEN_RE = re.compile(r"[A-Za-z0-9_./:@+-]+| +|[^A-Za-z0-9_./:@+-]")
WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

BACKENDS = ("codex", "claude", "qoder", "kimi", "devin", "minimax", "pi", "opencode")
TITLES = {
    "codex": "Codex", "claude": "Claude", "qoder": "Qoder", "kimi": "Kimi", "devin": "Devin",
    "minimax": "MiniMax", "pi": "Pi", "opencode": "OpenCode",
}
BIN_NAMES = {
    "codex": "codex", "claude": "claude", "qoder": "qodercli", "kimi": "kimi", "devin": "devin",
    "minimax": "mcode", "pi": "pi", "opencode": "opencode",
}
NESTED_HOST_ENV = {
    "qoder": ("QODER_AGENT_SDK_ENTRYPOINT",),
    "claude": ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"),
    "pi": ("PI_SESSION_ID", "PI_SESSION_FILE", "PI_PROVIDER", "PI_MODEL", "PI_REASONING_LEVEL"),
    "opencode": ("OPENCODE", "OPENCODE_SESSION_ID"),
}
WINDOWS = os.name == "nt"
FALLBACK_BINS = {
    "codex": [],
    "claude": ["~/.npm-global/bin/claude", "~/.local/bin/claude"],
    "qoder": ["~/.qoder/entry/qodercli", "~/.local/bin/qodercli"],
    "kimi": ["~/.kimi-code/bin/kimi", "~/.local/bin/kimi"],
    "devin": [
        "/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin",
        "~/.local/bin/devin",
    ],
    "minimax": ["~/.npm-global/bin/mcode", "~/.local/bin/mcode", "~/.minimax/bin/mcode"],
    "pi": ["~/.bun/bin/pi", "~/.npm-global/bin/pi", "~/.local/bin/pi"],
    "opencode": [
        "/opt/homebrew/bin/opencode", "/usr/local/bin/opencode", "~/.opencode/bin/opencode",
        "~/.local/bin/opencode", "~/.bun/bin/opencode", "~/.npm-global/bin/opencode",
    ],
}
if WINDOWS:
    for backend, candidates in FALLBACK_BINS.items():
        name = BIN_NAMES[backend]
        candidates[:] = [
            rf"%LOCALAPPDATA%\Programs\{backend}\{name}.exe",
            rf"%USERPROFILE%\.local\bin\{name}.exe",
            rf"%APPDATA%\npm\{name}.cmd",
        ]
    FALLBACK_BINS["qoder"].insert(0, r"%USERPROFILE%\.qoder\entry\qodercli.exe")
    FALLBACK_BINS["kimi"].insert(0, r"%USERPROFILE%\.kimi-code\bin\kimi.exe")
    FALLBACK_BINS["devin"][:0] = [
        rf"%LOCALAPPDATA%\devin\cli\bin\devin.{ext}" for ext in ("exe", "cmd")
    ]
    FALLBACK_BINS["minimax"][:0] = [
        rf"%USERPROFILE%\.minimax\bin\mcode.{ext}" for ext in ("exe", "cmd")
    ]
    FALLBACK_BINS["pi"].insert(0, r"%USERPROFILE%\.bun\bin\pi.exe")
    FALLBACK_BINS["opencode"][:0] = [
        r"%USERPROFILE%\.opencode\bin\opencode.exe",
        r"%USERPROFILE%\.opencode\bin\opencode.cmd",
        r"%USERPROFILE%\.bun\bin\opencode.exe",
    ]

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "StrReplaceFile", "WriteFile")
BASH_TOOLS = ("Bash", "Shell")
TASK_TOOLS = ("Task", "Agent", "Subagent")

LAST_OUTPUT_LIMIT = 2048
CANCEL_GRACE = 5.0
DRAIN_DEADLINE = 0.5
KIMI_FORK_TIMEOUT = 30.0
KIMI_PROMPT_FILE_THRESHOLD = 4_000 if WINDOWS else 96_000
DEVIN_POLL_INTERVAL = 1.0
THINK_INTERVAL = 12.0
DEFAULT_CONFIG_PATH = "~/.config/agent-worker/config.json"
ISOLATED_BACKENDS = ("codex", "claude", "qoder")
REVIEW_PROTECTION = {
    "codex": "sandbox", "pi": "tools",
    "claude": "prompt", "qoder": "prompt", "kimi": "prompt", "devin": "prompt",
    "minimax": "prompt", "opencode": "prompt",
}
PI_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
OPENCODE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AUTH_CONNECTION_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?(?: (?:status|error))?|api error|status(?: code)?)[:= ]+(?:401|403)\b"
    r"|\b(?:401 Unauthorized|403 Forbidden|authentication[ _](?:failed|required|error)|not logged in)\b"
    r"|\b(?:invalid_api_key|no api[ _-]key found)\b"
    r"|\b(?:(?:invalid|incorrect|missing|expired) api[ _-]key|api[ _-]key (?:is )?(?:invalid|missing|required|not set))\b"
    r"|\b(?:(?:api|proxy|provider|upstream) connection (?:refused|failed|timed out)|econnrefused)\b"
    r"|\b(?:failed to connect to (?:the )?(?:api|proxy|provider)|(?:unknown|unsupported|unconfigured) model provider)\b",
    re.IGNORECASE,
)
CODEX_PROVIDER_STRINGS = ("base_url", "env_key", "env_key_instructions", "experimental_bearer_token", "wire_api")
CODEX_PROVIDER_TABLES = ("http_headers", "env_http_headers", "query_params", "auth", "aws")
CODEX_PROVIDER_FLAGS = ("requires_openai_auth", "supports_websockets")
CODEX_PROVIDER_LIMITS = ("request_max_retries", "stream_max_retries", "stream_idle_timeout_ms")
TOML_SINGLE_LINE_STRING = r'"(?:[^"\\\n]|\\[^\n])*"' r"|'[^'\n]*'"
TOML_MULTILINE_STRING = r'"""(?:[^"\\]|\\[\s\S]|"(?!""))*"{3,5}' r"|'''[\s\S]*?'{3,5}"
TOML_STRING_RE = re.compile(rf"{TOML_MULTILINE_STRING}|{TOML_SINGLE_LINE_STRING}")
TOML_VALUE_TOKEN_RE = re.compile(rf"{TOML_STRING_RE.pattern}|#[^\n]*|[\[\]{{}}\n\"']")
TOML_KEY = rf"(?:[A-Za-z0-9_-]+|{TOML_SINGLE_LINE_STRING})"
TOML_KEY_PATH = rf"{TOML_KEY}(?:[ \t]*\.[ \t]*{TOML_KEY})*"
TOML_TABLE_RE = re.compile(
    rf"(?:\[[ \t]*({TOML_KEY_PATH})[ \t]*\]|\[\[[ \t]*({TOML_KEY_PATH})[ \t]*\]\])[ \t]*(?:#.*)?"
)
TOML_ASSIGNMENT_RE = re.compile(rf"({TOML_KEY_PATH})[ \t]*=[ \t]*")
TOML_SPACE_RE = re.compile(r"[ \t]*")
TOML_ARRAY_SPACE_RE = re.compile(r"(?:[ \t\n]+|#[^\n]*)*")
TOML_SCALAR_RE = re.compile(r"[^#,}\]\n]*")
TOML_DECIMAL = r"[+-]?(?:0|[1-9](?:_?[0-9])*)"
TOML_INTEGER_RE = re.compile(
    rf"{TOML_DECIMAL}|0x[0-9a-fA-F](?:_?[0-9a-fA-F])*|0o[0-7](?:_?[0-7])*|0b[01](?:_?[01])*"
)
TOML_FLOAT_RE = re.compile(rf"{TOML_DECIMAL}(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9](?:_?[0-9])*)|"
                           rf"{TOML_DECIMAL}\.[0-9](?:_?[0-9])*|[+-]?(?:inf|nan)")
TOML_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
TOML_HOUR_MINUTE = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
TOML_TIME = rf"{TOML_HOUR_MINUTE}:[0-5][0-9](?:\.[0-9]+)?"
TOML_DATETIME_RE = re.compile(rf"{TOML_DATE}[Tt ]{TOML_TIME}(?:[Zz]|[+-]{TOML_HOUR_MINUTE})?")
TOML_ESCAPES = {'"': '"', "\\": "\\", "b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r"}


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


class _BackendNotFound(FileNotFoundError):
    pass


def _missing_bin_message(program: str) -> str:
    return f"❌ 找不到可执行文件 {program}，请确认已安装并在 PATH 中"


def _find_on_path(program: str) -> tuple[str | None, str | None]:
    pathsep = ";" if WINDOWS else os.pathsep
    candidates = [program]
    if WINDOWS:
        extensions = [ext for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(pathsep) if ext]
        if not any(program.lower().endswith(ext.lower()) for ext in extensions):
            candidates = [program + ext for ext in extensions]
    inaccessible = None
    for entry in os.environ.get("PATH", "").split(pathsep):
        if not entry or os.path.normpath(entry) == ".":
            continue
        directory = os.path.abspath(entry)
        for name in candidates:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                if WINDOWS or os.access(candidate, os.X_OK):
                    return candidate, None
                inaccessible = inaccessible or candidate
    return None, inaccessible


def resolve_bin(backend: str, *, cwd=None) -> str:
    env = (
        os.environ.get(f"AGENT_WORKER_{backend.upper()}_BIN")
        or os.environ.get(f"CLI_WORKER_{backend.upper()}_BIN")
    )
    if env:
        program = os.path.expanduser(env)
        if os.path.dirname(program):
            path = os.path.abspath(os.path.join(cwd, program) if cwd is not None else program)
            try:
                os.stat(path)
            except (FileNotFoundError, NotADirectoryError):
                raise _BackendNotFound(errno.ENOENT, os.strerror(errno.ENOENT), path) from None
            except PermissionError:
                # Let the launch report a permission error as it did before.
                pass
            return path
        found, inaccessible = _find_on_path(program)
        if found or inaccessible:
            return found or inaccessible
        raise _BackendNotFound(errno.ENOENT, os.strerror(errno.ENOENT), program)

    program = BIN_NAMES[backend]
    found, inaccessible = _find_on_path(program)
    if found:
        return found
    for cand in FALLBACK_BINS[backend]:
        p = os.path.expanduser(os.path.expandvars(cand) if WINDOWS else cand)
        if not os.path.isabs(p):
            continue
        try:
            regular = stat.S_ISREG(os.stat(p).st_mode)
        except PermissionError:
            inaccessible = inaccessible or p
            continue
        except OSError:
            continue
        if regular and (WINDOWS or os.access(p, os.X_OK)):
            return p
        if regular:
            inaccessible = inaccessible or p
    if inaccessible:
        return inaccessible
    raise _BackendNotFound(errno.ENOENT, os.strerror(errno.ENOENT), program)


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


class LineSink:
    def __init__(self, process_line):
        self.process_line = process_line
        self.buf = bytearray()

    def feed(self, chunk: bytes) -> None:
        self.buf.extend(chunk)
        while True:
            idx = self.buf.find(b"\n")
            if idx < 0:
                return
            line = bytes(self.buf[:idx])
            del self.buf[: idx + 1]
            self.process_line(line)

    def finish(self) -> None:
        if self.buf:
            self.process_line(bytes(self.buf))
            self.buf.clear()


class RawSink:
    def __init__(self, *, limit=None):
        self.data = bytearray()
        self.limit = limit

    def feed(self, chunk: bytes) -> None:
        if self.limit is not None:
            chunk = chunk[:max(0, self.limit - len(self.data))]
        self.data.extend(chunk)

    def finish(self) -> None:
        pass


def jsonl_sink(ctx, events_file, handle_event) -> LineSink:
    """Decode one JSONL line at a time, log it verbatim, and hand dict events to the backend."""

    def process_line(line: bytes) -> None:
        raw = line.decode("utf-8", errors="replace").strip()
        if not raw:
            return
        events_file.write(raw + "\n")
        events_file.flush()
        try:
            ev = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if isinstance(ev, dict):
            ctx.last_event_at = time.monotonic()
            try:
                handle_event(ev)
            except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError) as exc:
                # Keep draining the CLI and saving its output even if its protocol changed.
                if ctx.failure_kind != "invalid_event":
                    log_error(ctx, f"❌ {ctx.title} 事件格式异常 ({type(exc).__name__})，请检查 events.jsonl")
                ctx.failure_kind = "invalid_event"

    return LineSink(process_line)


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
        self.title = TITLES[self.backend]
        self.repo = os.path.abspath(args.repo)
        self.repo_name = os.path.basename(self.repo.rstrip("/\\")) or self.repo
        self.mode = "resume" if args.resume else "fork" if args.fork else "review" if is_review else "exec"
        self.review_protection = REVIEW_PROTECTION[self.backend] if is_review else None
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


def _windows_user_sid(advapi32, local_free) -> str:
    get_token_information = advapi32.GetTokenInformation
    get_token_information.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    token = wintypes.HANDLE(-4)  # GetCurrentProcessToken() pseudo-handle
    token_user = 1
    size = wintypes.DWORD()
    get_token_information(token, token_user, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    user = ctypes.create_string_buffer(size.value)
    if not get_token_information(token, token_user, user, size, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())

    convert_sid = advapi32.ConvertSidToStringSidW
    convert_sid.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    sid = ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER starts with the SID pointer.
    sid_text = ctypes.c_void_p()
    if not convert_sid(sid, ctypes.byref(sid_text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(sid_text)
    finally:
        local_free(sid_text)


def _create_windows_prompt_dir(path: pathlib.Path) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    local_free = kernel32.LocalFree
    local_free.argtypes = (wintypes.HLOCAL,)
    local_free.restype = wintypes.HLOCAL

    # CreateDirectoryW ignores the security descriptor on volumes without ACLs.
    volume = ctypes.create_unicode_buffer(32768)
    get_volume_path = kernel32.GetVolumePathNameW
    get_volume_path.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    get_volume_info = kernel32.GetVolumeInformationW
    get_volume_info.argtypes = (
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD,
    )
    flags = wintypes.DWORD()
    if not get_volume_path(str(path.parent), volume, len(volume)) or not get_volume_info(
        volume.value, None, 0, None, None, ctypes.byref(flags), None, 0,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    if not flags.value & 0x08:  # FILE_PERSISTENT_ACLS
        raise OSError(f"Windows 临时目录所在的文件系统不支持 ACL: {path.parent}")

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

    sid = _windows_user_sid(advapi32, local_free)
    # Set the owner explicitly and let only that user access the directory and its files.
    sddl = f"O:{sid}D:P(A;OICI;GA;;;{sid})"
    convert_sd = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert_sd.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD),
    )
    create_directory = kernel32.CreateDirectoryW
    create_directory.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(SecurityAttributes))
    descriptor = ctypes.c_void_p()
    if not convert_sd(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        if not create_directory(str(path), ctypes.byref(attrs)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        local_free(descriptor)


@contextlib.contextmanager
def private_prompt(ctx: Ctx, text: str, suffix: str):
    directory = ctx.out_dir
    if WINDOWS:
        directory = pathlib.Path(tempfile.gettempdir()) / f"worker.prompt.{uuid.uuid4().hex}"
        try:
            _create_windows_prompt_dir(directory)
        except (OSError, AttributeError) as exc:
            raise OSError(f"无法创建仅当前用户可访问的提示词目录: {exc}") from exc
    path = directory / f".prompt.{os.getpid()}{suffix}"
    try:
        write_private_text(path, text)
        yield path
    finally:
        if WINDOWS:
            shutil.rmtree(directory)
        else:
            path.unlink(missing_ok=True)


def resolve_model_effort(args, is_review: bool) -> tuple[str, str]:
    backend = args.backend
    if backend == "codex":
        return args.model or "", args.effort or ("high" if is_review else "medium")
    if backend == "claude":
        return (args.model or ("opus" if is_review else "sonnet"),
                args.effort or ("high" if is_review else "medium"))
    if backend == "qoder":
        return args.model or "Step-5", args.effort or ("high" if is_review else "medium")
    if backend == "devin":
        return args.model or "swe-2-1-high", ""
    if backend == "minimax":
        return args.model or "", args.effort or ("high" if is_review else "medium")
    if backend in ("pi", "opencode"):
        return args.model or "", args.effort or ""
    return args.model or "", ""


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


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _win_function(kernel32, name, result, *args):
    fn = getattr(kernel32, name)
    fn.restype = result
    fn.argtypes = args
    return fn


class _WindowsJob:
    def __init__(self):
        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                ("scheduling", wintypes.DWORD),
            ]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = wintypes.HANDLE
        create = _win_function(kernel32, "CreateJobObjectW", handle, ctypes.c_void_p, wintypes.LPCWSTR)
        configure = _win_function(kernel32, "SetInformationJobObject", wintypes.BOOL,
                                  handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        self._assign = _win_function(kernel32, "AssignProcessToJobObject", wintypes.BOOL, handle, handle)
        self._close = _win_function(kernel32, "CloseHandle", wintypes.BOOL, handle)
        self.handle = create(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def attach(self, proc) -> None:
        if not self._assign(self.handle, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self.handle:
            self._close(self.handle)
            self.handle = None


def _resume_windows_process(pid: int) -> None:
    """Resume the primary thread of a suspended Popen process."""
    class ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD),
            ("thread_id", wintypes.DWORD), ("owner_pid", wintypes.DWORD),
            ("base_priority", wintypes.LONG), ("delta_priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, boolean = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
    snapshot = _win_function(kernel32, "CreateToolhelp32Snapshot", handle, dword, dword)
    first = _win_function(kernel32, "Thread32First", boolean, handle, ctypes.POINTER(ThreadEntry))
    next_thread = _win_function(kernel32, "Thread32Next", boolean, handle, ctypes.POINTER(ThreadEntry))
    open_thread = _win_function(kernel32, "OpenThread", handle, dword, boolean, dword)
    resume = _win_function(kernel32, "ResumeThread", dword, handle)
    close = _win_function(kernel32, "CloseHandle", boolean, handle)
    threads = snapshot(0x04, 0)  # TH32CS_SNAPTHREAD
    if threads == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ThreadEntry()
        entry.size = ctypes.sizeof(entry)
        found = first(threads, ctypes.byref(entry))
        while found:
            if entry.owner_pid == pid:
                thread = open_thread(0x02, False, entry.thread_id)  # THREAD_SUSPEND_RESUME
                if not thread:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if resume(thread) == 0xFFFFFFFF:
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    close(thread)
                return
            entry.size = ctypes.sizeof(entry)
            found = next_thread(threads, ctypes.byref(entry))
        raise OSError(f"Could not find the primary thread of process {pid}")
    finally:
        close(threads)


def _is_batch(path: str) -> bool:
    return ntpath.splitext(path)[1].lower() in (".cmd", ".bat")


def _windows_batch_command(cmd, env):
    script = os.path.abspath(cmd[0])
    if not stat.S_ISREG(os.stat(script).st_mode):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), script)
    if any("\r" in arg or "\n" in arg for arg in cmd[1:]):
        raise OSError(errno.EINVAL, "Windows batch arguments must be single-line")
    # Keep metacharacters quoted both on entry and when the shim forwards %*.
    # The Windows C runtime reads paired quotes as one literal quote and
    # halves backslashes immediately before a quote.
    def quote(arg):
        escaped = re.sub(r'(\\*)("|\Z)', r'\1\1\2\2', arg)
        return '"' + escaped + '"'

    args = " ".join(quote(arg) for arg in cmd[1:])
    # Expand the whole command once so percent signs inside its values stay literal.
    env.update(AGENT_WORKER_BATCH_SCRIPT=script, AGENT_WORKER_BATCH_ARGS=args)
    shell = env.get("COMSPEC") or os.path.join(env["SYSTEMROOT"], "System32", "cmd.exe")
    command = f'"{shell}" /d /s /v:off /c ""%AGENT_WORKER_BATCH_SCRIPT%" %AGENT_WORKER_BATCH_ARGS%"'
    if len(f'"{script}" {args}'.encode("utf-16-le")) // 2 >= 8191:
        raise OSError(errno.E2BIG, "Windows batch command exceeds the cmd.exe length limit")
    return command, shell


class _WindowsLaunchError(OSError):
    pass


def nested_host_env_keys(backend: str | None, env=None) -> list[str]:
    markers = NESTED_HOST_ENV.get(backend, ())
    if not markers:
        return []
    source = os.environ if env is None else env
    return [key for key in source if (key.upper() if WINDOWS else key) in markers]


def _popen_worker(cmd, *, backend: str | None = None, **kwargs):
    env = kwargs.get("env")
    drop_keys = nested_host_env_keys(backend, env)
    if WINDOWS or drop_keys:
        env = (os.environ if env is None else env).copy()
        for key in drop_keys:
            env.pop(key, None)
        if WINDOWS:
            env = {key.upper(): value for key, value in env.items()}
            env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        kwargs["env"] = env
    if not WINDOWS:
        return subprocess.Popen(cmd, start_new_session=True, **kwargs), None
    if _is_batch(cmd[0]):
        cwd = kwargs.get("cwd")
        cwd = os.getcwd() if cwd is None else os.fspath(cwd)
        if cwd.startswith(("\\\\", "//")):
            raise _WindowsLaunchError(f"cmd.exe 不支持 UNC 工作目录: {cwd}")
        cmd, kwargs["executable"] = _windows_batch_command(cmd, env)

    try:
        job = _WindowsJob()
    except (OSError, AttributeError) as exc:
        raise _WindowsLaunchError(f"无法创建 Windows Job Object: {exc}") from exc
    # Assign before the CLI or a batch shim can spawn a child. Popen closes the
    # initial thread handle, so reopen that thread by ID to resume it.
    try:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x04  # CREATE_SUSPENDED
        proc = subprocess.Popen(cmd, creationflags=flags, **kwargs)
        try:
            job.attach(proc)
            _resume_windows_process(proc.pid)
        except BaseException as exc:
            try:
                proc.kill()
                proc.wait()
            finally:
                for pipe in (proc.stdin, proc.stdout):
                    if pipe is not None:
                        pipe.close()
            if isinstance(exc, OSError):
                raise _WindowsLaunchError(f"无法在 Windows Job Object 中启动进程: {exc}") from exc
            raise
    except BaseException:
        job.close()
        raise
    return proc, job


def _terminate_tree(proc, job, force=False) -> None:
    """Signal a Windows process group, or forcefully reclaim its descendants."""
    if force:
        job.close()
        return
    try:
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    except OSError:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass


class _SelectorPipe:
    def __init__(self, pipe):
        self.fd = pipe.fileno()
        os.set_blocking(self.fd, False)
        self.selector = selectors.DefaultSelector()
        try:
            self.selector.register(pipe, selectors.EVENT_READ)
        except BaseException:
            self.selector.close()
            raise

    def pump(self, sink, wait: float) -> bool:
        try:
            self.selector.select(timeout=wait)
        except (OSError, ValueError):
            return True
        for _ in range(16):
            try:
                chunk = os.read(self.fd, 65536)
            except (BlockingIOError, InterruptedError):
                return False
            except OSError:
                return True
            if not chunk:
                return True
            sink.feed(chunk)
        return False

    def close(self) -> None:
        self.selector.close()


class _ThreadedPipe:
    def __init__(self, pipe):
        self.chunks = queue.Queue(maxsize=16)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._read, args=(pipe,), daemon=True)
        self.thread.start()

    def _enqueue(self, chunk: bytes) -> None:
        while not self.stopped.is_set():
            try:
                self.chunks.put(chunk, timeout=0.05)
                return
            except queue.Full:
                continue

    def _read(self, pipe) -> None:
        # The reader owns the pipe. Closing it from the main thread can block
        # behind a read if a descendant still holds the write end.
        try:
            with pipe:
                fd = pipe.fileno()
                while not self.stopped.is_set():
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    self._enqueue(chunk)
        except OSError:
            pass
        finally:
            self._enqueue(b"")

    def pump(self, sink, wait: float) -> bool:
        for _ in range(16):
            try:
                chunk = self.chunks.get(timeout=wait)
            except queue.Empty:
                return False
            if not chunk:
                return True
            sink.feed(chunk)
            wait = 0
        return False

    def close(self) -> None:
        self.stopped.set()


def execute(ctx: Ctx, cmd, *, cwd=None, feed_bytes=None, sink, tick=None, heartbeat=None,
            select_timeout: float = 5.0, timeout=None, stderr_mode: str = "w") -> int:
    rc = 0
    start = time.monotonic()
    deadline = getattr(ctx, "deadline", None)
    if timeout is not None:
        local_deadline = start + timeout
        deadline = local_deadline if deadline is None else min(deadline, local_deadline)
    with ctx.stderr_file.open(stderr_mode, encoding="utf-8") as err_out:
        if deadline is not None and time.monotonic() >= deadline:
            ctx.timed_out = True
            return 124
        try:
            proc, job = _popen_worker(
                cmd,
                backend=getattr(ctx, "backend", None),
                cwd=cwd,
                stdin=subprocess.PIPE if feed_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err_out,
            )
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                msg, rc = _missing_bin_message(cmd[0]), 127
                ctx.missing_bin = True
            elif isinstance(exc, PermissionError):
                msg, rc = f"❌ 无权限执行 {cmd[0]}: {exc}", 126
            else:
                msg = f"❌ 启动失败 {cmd[0]}: {exc}"
                rc = 2 if isinstance(exc, _WindowsLaunchError) else 127
            err_out.write(msg + "\n")
            print(redact(msg), file=sys.stderr, flush=True)
            return rc

        pgid = proc.pid
        cancel_deadline = None
        cancel_forwarded = False
        killed = False
        timed_out = False
        timeout_term_deadline = None

        def force_kill() -> None:
            if WINDOWS:
                _terminate_tree(proc, job, force=True)
            else:
                _killpg(pgid, signal.SIGKILL)

        def forward_sig(signum: int, _frame: object) -> None:
            nonlocal cancel_deadline, killed
            if timed_out:
                return
            ctx.canceled = True
            ctx.cancel_sig = int(signum)
            if cancel_deadline is not None:
                cancel_deadline = time.monotonic()
                if not WINDOWS:
                    killed = True
                    force_kill()
            else:
                cancel_deadline = time.monotonic() + CANCEL_GRACE
                if not WINDOWS:
                    _killpg(pgid, signum)

        old_handlers = {}
        for name in ("SIGINT", "SIGTERM", "SIGBREAK" if WINDOWS else "SIGHUP"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                old_handlers[sig] = signal.signal(sig, forward_sig)
            except (ValueError, OSError):
                pass

        reader = None
        eof = False
        try:
            if feed_bytes is not None:
                def feed_stdin() -> None:
                    assert proc.stdin is not None
                    try:
                        proc.stdin.write(feed_bytes)
                        proc.stdin.flush()
                    except (BrokenPipeError, OSError):
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except (BrokenPipeError, OSError):
                            pass

                threading.Thread(target=feed_stdin, daemon=True).start()

            assert proc.stdout is not None
            reader = _ThreadedPipe(proc.stdout) if WINDOWS else _SelectorPipe(proc.stdout)

            drain_deadline = None
            while True:
                now = time.monotonic()
                if cancel_deadline is not None and not killed:
                    if now >= cancel_deadline:
                        killed = True
                        force_kill()
                    elif WINDOWS and not cancel_forwarded:
                        cancel_forwarded = True
                        _terminate_tree(proc, job)
                if timeout_term_deadline is not None and not killed and now >= timeout_term_deadline:
                    killed = True
                    timeout_term_deadline = None
                    force_kill()
                wait = min(select_timeout, 0.2)
                deadline_active = deadline is not None and cancel_deadline is None and not timed_out
                if deadline_active:
                    wait = min(wait, max(0.0, deadline - now))
                if timeout_term_deadline is not None:
                    wait = min(wait, max(0.0, timeout_term_deadline - now))
                if not eof:
                    if drain_deadline is not None:
                        wait = min(wait, 0.1, max(0.0, drain_deadline - now))
                    eof = reader.pump(sink, wait)
                else:
                    # stdout closed but the leader may still be running: keep polling.
                    time.sleep(min(wait, 0.05))

                if tick is not None:
                    tick()
                if heartbeat is not None:
                    heartbeat()

                # The process group can still be active after its leader exits,
                # and its remaining output is part of the run's budget.
                if deadline_active and cancel_deadline is None and time.monotonic() >= deadline:
                    timed_out = True
                    ctx.timed_out = True
                    if WINDOWS:
                        force_kill()
                        killed = True
                    else:
                        _killpg(pgid, signal.SIGTERM)
                        timeout_term_deadline = time.monotonic() + 1.0

                exited = proc.poll() is not None
                if exited and eof:
                    break
                if exited:
                    # A grandchild inherited stdout: drain briefly, then stop waiting.
                    if drain_deadline is None:
                        drain_deadline = time.monotonic() + DRAIN_DEADLINE
                    elif time.monotonic() >= drain_deadline:
                        break
            wrc = proc.wait()
            rc = 124 if timed_out else wrc
            sink.finish()
        finally:
            try:
                if reader is not None:
                    reader.close()
            finally:
                try:
                    if WINDOWS:
                        if not killed:
                            force_kill()
                    elif not killed:
                        # The leader may already be gone while a descendant is still running.
                        _killpg(pgid, signal.SIGTERM)
                        grace_until = time.monotonic() + 1.0
                        if deadline is not None:
                            grace_until = min(grace_until, deadline)
                        while not killed and time.monotonic() < (cancel_deadline or grace_until):
                            try:
                                os.killpg(pgid, 0)
                            except ProcessLookupError:
                                break
                            except PermissionError:
                                pass
                            time.sleep(0.05)
                        _killpg(pgid, signal.SIGKILL)
                    proc.wait()
                finally:
                    try:
                        if isinstance(reader, _ThreadedPipe):
                            reader.thread.join(timeout=0.1)
                        elif proc.stdout is not None:
                            proc.stdout.close()
                    except OSError:
                        pass
                    finally:
                        for sig, old in old_handlers.items():
                            try:
                                signal.signal(sig, old)
                            except (ValueError, OSError):
                                pass

    if rc < 0:
        rc = 128 + abs(rc)
    if tick is not None:
        tick()
    return 128 + ctx.cancel_sig if ctx.canceled else rc


def run_codex(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    stage = ctx.stage_file

    cmd = [resolve_bin("codex"), "exec", "-C", ctx.repo]
    auto_provider = detect_codex_provider() if a.include_user_config is None else ""
    if auto_provider:
        ctx.include_user_config = True
        ui.status("ℹ️", f"检测到自定义 Codex provider ({auto_provider})，已自动保留用户配置", wrap=False)
    if not ctx.include_user_config:
        cmd.append("--ignore-user-config")
    if ctx.is_review:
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
    if auto_provider or a.thinking != "off":
        cmd.extend(["-c", "model_reasoning_summary=concise"])
    if not ctx.is_review:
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
        action = {"spawn_agent": "委派", "send_input": "发送指令", "wait": "等待",
                  "close_agent": "关闭"}.get(item.get("tool"), "协作")
        status = "失败" if item.get("status") == "failed" else "完成" if completed else "中"
        states = item.get("agents_states") or {}
        count = len(item.get("receiver_thread_ids") or states)
        targets = f" · {count} 个目标" if count else ""
        if states:
            running = sum(agent.get("status") in ("running", "pending_init") for agent in states.values())
            done = sum(agent.get("status") == "completed" for agent in states.values())
            errors = sum(agent.get("status") in ("errored", "interrupted", "not_found") for agent in states.values())
            targets = "".join(f" · {n} 个{label}" for n, label in (
                (running, "运行中"), (done, "已完成"), (errors, "异常"),
            ) if n) or targets
        # Delegate prompts and returned messages belong only in the raw event log.
        ui.sub("🤝", f"子代理 · {action}{status}{targets}")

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
                        ui.sub("🧪", "运行测试/检查中…")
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
                        ui.sub("✏️", sig_str)
                        st["last_files_sig"] = sig_str
            elif itype == "command_execution":
                flush_pending_note()
                st["steps"] += 1
                iid = item.get("id", "")
                rc_cmd = item.get("exit_code")
                if iid in ctx.active_tests:
                    ctx.active_tests.pop(iid)
                    if rc_cmd not in (0, None):
                        ui.sub("⚠️", f"测试未通过 (exit={rc_cmd})，继续修复…")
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
            ui.status("⚠️", f"错误: {detail[:160]}")
        elif etype == "error":
            st["is_error"] = True  # A later turn.completed can confirm recovery.
            detail = str(ev.get("message") or ev)
            ctx.record_status(f"{etype}: {detail}", error=True)
            ui.status("⚠️", f"重试/提示: {detail[:160]}")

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


def run_claude_like(ctx: Ctx, ui: UI) -> tuple[int, int, str]:
    a = ctx.a
    backend = ctx.backend
    cwd = ctx.repo if backend == "claude" else None
    bin_path = resolve_bin(backend, cwd=cwd)
    instructions = worker_instructions(ctx)
    if backend == "claude":
        cmd = [
            bin_path, "-p", "--verbose", "--output-format", "stream-json",
            "--dangerously-skip-permissions", "--model", ctx.model,
            "--effort", ctx.effort, "--append-system-prompt", instructions,
        ]
    else:
        cmd = [
            bin_path, "-p", "-w", ctx.repo, "--dangerously-skip-permissions",
            "--output-format", "stream-json", "-m", ctx.model,
            "--reasoning-effort", ctx.effort, "--append-system-prompt", instructions,
        ]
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
        if ev_sid and ev_sid != a.fork and ev_sid != st["sid"]:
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
                    fp = tinp.get("file_path") or tinp.get("path") or ""
                    if fp:
                        rp = short_path(fp, ctx.repo)
                        if rp != st["last_files_sig"]:
                            ui.sub("✏️", rp)
                            st["last_files_sig"] = rp
                elif tname in BASH_TOOLS:
                    cstr = tinp.get("command", "")
                    if isinstance(cstr, str) and TEST_BUILD_RE.search(cstr):
                        if tid:
                            ctx.active_tests.setdefault(tid, time.monotonic())
                        if (time.monotonic() - st["last_test_announce"]) >= 15.0:
                            ui.sub("🧪", "运行测试/检查中…")
                            st["last_test_announce"] = time.monotonic()
                elif tname in TASK_TOOLS:
                    desc = tinp.get("description") or tinp.get("subagent_type") or "subagent"
                    ui.sub("🤝", f"子代理: {desc}")

        elif etype == "user":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    ctx.active_tests.pop(block.get("tool_use_id"), None)
                    ctx.record_progress()
        elif etype == "result":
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
                ui.status("⚠️", f"{ctx.title} 错误: {detail[:160]}")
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
                ui.status("⚠️", f"模型回退: {eline.strip()}")

    return rc, st["steps"], fmt_cost(st["total_cost_usd"], st["total_credits"])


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


LOWERCASE_EDIT_TOOLS = frozenset({
    "edit", "write", "multi_edit", "multiedit", "notebook_edit",
    "str_replace", "strreplacefile", "write_file", "writefile", "create_file", "patch", "apply_patch",
})
LOWERCASE_BASH_TOOLS = frozenset({"bash", "shell", "exec", "command"})
LOWERCASE_TASK_TOOLS = frozenset({"task", "agent", "subagent", "dispatch"})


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
    ui.status("🔁", f"MiniMax 启动时 SQLite 被锁定，{delay:.1f}s 后重试一次")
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
                                ui.sub("✏️", rp)
                                st["last_files_sig"] = rp
                    elif tname in LOWERCASE_BASH_TOOLS:
                        cstr = tinp.get("command", "")
                        if isinstance(cstr, str) and TEST_BUILD_RE.search(cstr):
                            st["announced_tools"].add(tid)
                            ctx.active_tests.setdefault(tid, time.monotonic())
                            if (time.monotonic() - st["last_test_announce"]) >= 15.0:
                                ui.sub("🧪", "运行测试/检查中…")
                                st["last_test_announce"] = time.monotonic()
                    elif tname in LOWERCASE_TASK_TOOLS:
                        st["announced_tools"].add(tid)
                        desc = tinp.get("description") or tinp.get("agent") or tinp.get("subagent_type") or "subagent"
                        ui.sub("🤝", f"子代理: {desc}")

                if tid in ctx.active_tests and (etype == "item.completed" or tc.get("status") in (2, 3)):
                    ctx.active_tests.pop(tid)
                    rc_cmd = _minimax_exit_code(tc)
                    if rc_cmd not in (0, None):
                        ui.sub("⚠️", f"测试未通过 (exit={rc_cmd})，继续修复…")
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
            ui.status("⚠️", f"错误: {detail[:160]}")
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
                ui.status("⚠️", f"MiniMax 错误 ({status}): {detail[:160]}")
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


def _pi_path(value: str, repo: pathlib.Path) -> pathlib.Path:
    if value.startswith("file://"):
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
        if ctx.is_review:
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
    if ctx.is_review:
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
                ui.sub("⚠️", "测试/检查未通过，继续处理…")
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
        ui.status("⚠️", f"Pi 错误: {str(error)[:160]}")
        rc = rc or 1
    rc = write_report(ctx, final_text, rc, ui, "message_end")
    return rc, st["steps"], fmt_cost(total_cost, None)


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
            ui.status("⚠️", f"OpenCode 错误: {detail[:160]}")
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
                label = f"重试 attempt={attempt}: {detail[:120]}" if attempt is not None else f"重试: {detail[:120]}"
                ui.sub("🔁", label)
            else:
                detail = ev.get("message") or ev.get("description") or ""
                raw_part = ev.get("part")
                if not detail and isinstance(raw_part, dict):
                    detail = raw_part.get("message") or raw_part.get("description") or ""
                detail = str(detail).strip()
                ui.sub("⏳", f"等待后台任务: {detail[:120]}" if detail else "等待后台任务…")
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
                            ui.sub("✏️", short_path(path, ctx.repo))
                elif name in LOWERCASE_TASK_TOOLS:
                    if tool_id:
                        announced_tools.add(tool_id)
                    desc = args.get("description") or args.get("subagent_type") or state.get("title") or "subagent"
                    ui.sub("🤖", f"子代理: {desc}")
                elif name in LOWERCASE_BASH_TOOLS:
                    command = args.get("command")
                    if isinstance(command, str) and TEST_BUILD_RE.search(command):
                        if tool_id:
                            announced_tools.add(tool_id)
                            ctx.active_tests.setdefault(tool_id, time.monotonic())
                        ui.sub("🧪", "运行测试/检查中…")
            if tool_id and tool_id in ctx.active_tests and state.get("status") in ("completed", "error"):
                ctx.active_tests.pop(tool_id)
                exit_code = _opencode_test_exit(state)
                if exit_code not in (0, None):
                    ui.sub("⚠️", f"测试未通过 (exit={exit_code})，继续修复…")
                elif state.get("status") == "error":
                    ui.sub("⚠️", "测试/检查未通过，继续处理…")

    prompt = f"{instructions}\n\n{ctx.prompt}"
    with ctx.events_file.open("w", encoding="utf-8") as ev_out:
        rc = execute(ctx, cmd, cwd=ctx.repo, feed_bytes=prompt.encode("utf-8"),
                     sink=jsonl_sink(ctx, ev_out, handle_event), heartbeat=lambda: ui.heartbeat(a.heartbeat, steps, ctx))

    report = "\n\n".join(pending_text) if stop_reason == "stop" else ""
    if not rc and not failed and not report and not ctx.failure_kind:
        ctx.failure_kind = "missing_report"
        detail = "OpenCode 未返回包含正文的完整答复"
        ctx.record_status(detail, error=True)
        ui.status("⚠️", detail)
        failed = True
    rc = write_report(ctx, report, rc or int(failed), ui, "step_finish")
    return rc, steps, fmt_cost(total_cost, None)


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
            ui.status("⚠️", f"Devin 会话数据库读取异常: {str(exc)[:160]}")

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


def positive_seconds(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a finite number of seconds greater than zero")
    return value


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=f"Run a local coding CLI ({'/'.join(BACKENDS)}) with live progress and isolated logs."
    )
    ap.add_argument("backend", nargs="?", choices=BACKENDS, help="Worker backend to run or diagnose")
    ap.add_argument("--doctor", action="store_true", help="Check configuration and CLI versions without running a task")
    ap.add_argument("-C", "-w", "--cd", "--cwd", dest="repo", default=".", help="Target repository / working directory")
    ap.add_argument("-d", "--out-dir", default="", help="Output directory (defaults to a new directory in the system temp folder)")
    ap.add_argument("-o", "--out-file", "--output", default="", help="Override final report path (defaults to <out-dir>/out.md)")
    ap.add_argument("--timeout", type=positive_seconds, metavar="SECONDS",
                    help="Optional hard time limit in seconds (omit by default to avoid cutting active runs short)")
    ap.add_argument("-m", "--model", default="", help="Model (backend-aware defaults when omitted)")
    ap.add_argument("-e", "--effort", help="Reasoning effort (OpenCode requires -m without #variant)")
    ap.add_argument("--tier", default="default", help="Codex service_tier (keep default unless user explicitly asks)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("-r", "--resume", default=None, metavar="SID", help="Resume an existing session (Pi also accepts a JSONL path)")
    mode.add_argument("--fork", default=None, metavar="SID", help="Fork an existing session (Pi also accepts a JSONL path)")
    mode.add_argument("--review", action="store_true", help="Review mode / review default model")
    ap.add_argument("--strict-read-only", action="store_true",
                    help="Require --review or a diff target, Codex sandbox or Pi read tools, and external outputs")
    target = ap.add_mutually_exclusive_group()
    target.add_argument("--base", help="Codex: review diff against base branch (implies --review)")
    target.add_argument("--commit", help="Codex: review a specific commit SHA (implies --review)")
    target.add_argument("--uncommitted", action="store_true", help="Codex: review uncommitted changes (implies --review)")
    ap.add_argument("--skip-git-repo-check", action="store_true", help="Codex: allow running outside a Git repository")
    user_config = ap.add_mutually_exclusive_group()
    user_config.add_argument("--include-user-config", action="store_true", default=None,
                             help="Keep global user config and MCPs")
    user_config.add_argument("--ignore-user-config", dest="include_user_config", action="store_false",
                             help="Force isolated mode and skip Codex provider detection")
    ap.add_argument("--ephemeral", "--no-session-persistence", dest="ephemeral", action="store_true",
                    help="No reusable session (codex/claude/qoder/pi/opencode only; never with --resume/--fork)")
    ap.add_argument("--thinking", choices=("auto", "on", "off"), default="auto",
                    help="Single-line 💭 reasoning preview (codex/claude/qoder/devin/minimax/pi/opencode): "
                         "auto (after 12s without 💬), on, or off")
    ap.add_argument("--heartbeat", type=int, default=40, help="Seconds of silence before printing a heartbeat")
    ap.add_argument("prompt", nargs="?", default="", help="Prompt text (reads UTF-8 stdin if omitted)")
    return ap


def _windows_pipe_available(fd: int):
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    peek = _win_function(kernel32, "PeekNamedPipe", wintypes.BOOL, wintypes.HANDLE,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                         ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    handle = msvcrt.get_osfhandle(fd)
    available = wintypes.DWORD()

    def bytes_ready():
        if peek(handle, None, 0, None, ctypes.byref(available), None):
            return available.value
        return None  # EOF or a non-pipe handle

    return bytes_ready


def read_stdin_nonblocking() -> str:
    """Return non-whitespace prompt text if any is immediately available."""
    decode = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
    selector = None
    try:
        fd = sys.stdin.fileno()
        regular = stat.S_ISREG(os.fstat(fd).st_mode)
        if not regular:
            if WINDOWS:
                bytes_ready = _windows_pipe_available(fd)
            else:
                selector = selectors.DefaultSelector()
                selector.register(fd, selectors.EVENT_READ)
        idle_deadline = 0.0
        while True:
            size = 4096
            if selector is not None and not selector.select(timeout=0):
                break
            if WINDOWS and not regular:
                available = bytes_ready()
                if available is None:
                    break
                if not available:
                    if time.monotonic() >= idle_deadline:
                        break
                    time.sleep(0.005)
                    continue
                size = min(size, available)
            chunk = os.read(fd, size)
            if not chunk:
                break
            text = decode(chunk)
            if text.strip():
                return text
            # A Windows pipe writer may be waiting for space to send more.
            if WINDOWS and not regular:
                idle_deadline = time.monotonic() + 0.05
    except (OSError, ValueError):
        pass
    finally:
        if selector is not None:
            selector.close()
    return decode(b"", final=True)


def load_local_config(ap: argparse.ArgumentParser) -> tuple[pathlib.Path | None, dict]:
    cfg_raw = os.environ.get("AGENT_WORKER_CONFIG")
    if cfg_raw == "":
        return None, {}
    cfg_path = pathlib.Path(cfg_raw or DEFAULT_CONFIG_PATH).expanduser()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if cfg_raw is not None:
            ap.error(f"config file not found: {cfg_path}")
        return cfg_path, {}
    except (OSError, ValueError) as exc:
        ap.error(f"failed to read config {cfg_path}: {exc}")
    if not isinstance(data, dict):
        ap.error(f"config {cfg_path} must be a JSON object")
    return cfg_path, data


def allowed_backends(ap: argparse.ArgumentParser, cfg_path: pathlib.Path | None,
                     config: dict) -> tuple[list[str], str]:
    env_allowed = os.environ.get("AGENT_WORKER_ALLOWED", "").strip()
    if env_allowed:
        if env_allowed in ("*", "all"):
            return list(BACKENDS), "AGENT_WORKER_ALLOWED"
        allowed = [b.strip() for b in env_allowed.split(",") if b.strip()]
        unknown = [b for b in allowed if b not in BACKENDS]
        if unknown:
            ap.error(f"invalid backend(s) in AGENT_WORKER_ALLOWED: {', '.join(unknown)}")
        return allowed, "AGENT_WORKER_ALLOWED"

    if "allowed_backends" not in config:
        return list(BACKENDS), ""
    raw_list = config["allowed_backends"]
    if not isinstance(raw_list, list) or not all(isinstance(x, str) for x in raw_list):
        ap.error(f"allowed_backends in {cfg_path} must be a list of backend names")
    allowed = [b.strip() for b in raw_list if b.strip()]
    unknown = [b for b in allowed if b not in BACKENDS]
    if unknown:
        ap.error(f"invalid backend(s) in {cfg_path} allowed_backends: {', '.join(unknown)}")
    return allowed, str(cfg_path)


def resolve_user_config(ap: argparse.ArgumentParser, backend: str, override: bool | None,
                        cfg_path: pathlib.Path | None, config: dict) -> bool | None:
    if override is not None:
        return override

    env_value = os.environ.get("AGENT_WORKER_INCLUDE_USER_CONFIG", "").strip()
    if env_value:
        if env_value.lower() in ("1", "true", "all", "*"):
            return True
        if env_value.lower() in ("0", "false", "none"):
            return False
        names = [name.strip() for name in env_value.split(",")]
        if any(name not in BACKENDS for name in names):
            ap.error("AGENT_WORKER_INCLUDE_USER_CONFIG must be a boolean or comma-separated backend names")
        return backend in names

    if "include_user_config" in config:
        value = config["include_user_config"]
        if isinstance(value, bool):
            return value
        if not isinstance(value, list) or any(name not in BACKENDS for name in value):
            ap.error(f"include_user_config in {cfg_path} must be a boolean or list of backend names")
        if backend in value:
            return True
    return None


class _TomlTable(dict):
    declared = False


class _TomlTableArray(list):
    pass


def _toml_string(quoted: str) -> str:
    if quoted.startswith(("'''", '"""')):
        body = quoted[3:-3].removeprefix("\n")
    else:
        body = quoted[1:-1]
    if quoted.startswith("'"):
        return body

    def unescape(match):
        escape = match[0][1:]
        if escape in TOML_ESCAPES:
            return TOML_ESCAPES[escape]
        if "\n" in escape:
            return ""
        if len(escape) in (5, 9):
            code = int(escape[1:], 16)
            if code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
                return chr(code)
        raise ValueError("Invalid TOML string escape")

    return re.sub(r"\\(?:[ \t]*\n[ \t\n]*|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|.|$)", unescape, body)


def _toml_key_parts(path: str) -> tuple[str, ...]:
    return tuple(_toml_string(key) if key.startswith(('"', "'")) else key for key in re.findall(TOML_KEY, path))


def _toml_namespace(table: _TomlTable, path: list[str],
                    dotted: list[_TomlTable] | None = None) -> _TomlTable:
    for key in path:
        value = table.setdefault(key, _TomlTable())
        if dotted is None and isinstance(value, _TomlTableArray):
            value = value[-1]
        if not isinstance(value, _TomlTable) or (dotted is not None and value.declared):
            raise ValueError("Conflicting TOML table")
        if dotted is not None:
            dotted.append(value)
        table = value
    return table


def _toml_assignment(source: str, pos: int, table: _TomlTable, dotted: list[_TomlTable]) -> int:
    match = TOML_ASSIGNMENT_RE.match(source, pos)
    if not match:
        raise ValueError("Invalid TOML assignment")
    *parent, key = _toml_key_parts(match[1])
    dest = _toml_namespace(table, parent, dotted)
    if key in dest:
        raise ValueError("Duplicate TOML key")
    value, end = _toml_value(source, match.end())
    dest[key] = value
    return end


def _toml_value(source: str, pos: int) -> tuple[object, int]:
    string = TOML_STRING_RE.match(source, pos)
    if string:
        return _toml_string(string[0]), string.end()

    if source.startswith(("[", "{"), pos):
        inline = source[pos] == "{"
        close = "}" if inline else "]"
        skip_space = TOML_SPACE_RE if inline else TOML_ARRAY_SPACE_RE
        value = _TomlTable() if inline else []
        pos = skip_space.match(source, pos + 1).end()
        dotted = []
        while not source.startswith(close, pos):
            if inline:
                pos = _toml_assignment(source, pos, value, dotted)
            else:
                entry, pos = _toml_value(source, pos)
                value.append(entry)
            pos = skip_space.match(source, pos).end()
            if source.startswith(close, pos):
                break
            if not source.startswith(",", pos):
                raise ValueError("Expected TOML separator")
            pos = skip_space.match(source, pos + 1).end()
            if inline and source.startswith(close, pos):
                raise ValueError("Unexpected comma in TOML inline table")
        # A regular dict seals the inline table and its descendants.
        return (dict(value) if inline else value), pos + 1

    scalar = TOML_SCALAR_RE.match(source, pos)
    token = scalar[0].rstrip(" \t")
    if token in ("true", "false"):
        value = token == "true"
    elif TOML_INTEGER_RE.fullmatch(token):
        value = int(token, 0 if token.startswith(("0x", "0o", "0b")) else 10)
    elif TOML_FLOAT_RE.fullmatch(token):
        value = float(token)
    elif re.fullmatch(TOML_DATE, token):
        value = datetime.date.fromisoformat(token)
    elif (is_datetime := TOML_DATETIME_RE.fullmatch(token)) or re.fullmatch(TOML_TIME, token):
        # Python 3.9–3.10 accepts exactly six digits of fractional seconds here.
        iso = re.sub(r"\.([0-9]+)", lambda match: "." + match[1][:6].ljust(6, "0"), token)
        if iso.endswith(("Z", "z")):
            iso = iso[:-1] + "+00:00"
        parse_iso = datetime.datetime.fromisoformat if is_datetime else datetime.time.fromisoformat
        value = parse_iso(iso)
    else:
        raise ValueError("Invalid TOML value")
    return value, scalar.end()


def read_codex_provider_fallback(source: str) -> dict:
    """Read TOML 1.0 on Python 3.9–3.10, where tomllib is unavailable."""
    source = source.replace("\r\n", "\n")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", source):
        raise ValueError("Invalid TOML control character")
    config = table = _TomlTable()
    dotted = []
    start = 0
    containers = []
    for token in TOML_VALUE_TOKEN_RE.finditer(source + "\n"):
        text = token[0]
        if text in ('"', "'"):
            raise ValueError("Unterminated TOML string")
        if text in ("[", "{"):
            containers.append("]" if text == "[" else "}")
        elif text in ("]", "}"):
            if not containers or containers.pop() != text:
                raise ValueError("Unmatched TOML delimiter")
        elif text == "\n" and not containers:
            line = source[start:token.start()].strip(" \t")
            start = token.end()
            if not line or line.startswith("#"):
                continue
            if not line.startswith("["):
                end = _toml_assignment(line, 0, table, dotted)
                trailing = line[end:].lstrip(" \t")
                if trailing and not trailing.startswith("#"):
                    raise ValueError("Unexpected text after TOML value")
                continue
            # Dotted assignments may share a prefix in this table section.
            # The prefix becomes closed to redeclaration upon leaving the section.
            for namespace in dotted:
                namespace.declared = True
            dotted.clear()
            match = TOML_TABLE_RE.fullmatch(line)
            if not match:
                raise ValueError("Invalid TOML table")
            *parent, key = _toml_key_parts(match[1] if match[1] is not None else match[2])
            dest = _toml_namespace(config, parent)
            if match[2] is not None:
                array = dest.setdefault(key, _TomlTableArray())
                if not isinstance(array, _TomlTableArray):
                    raise ValueError("Conflicting TOML array table")
                table = _TomlTable()
                array.append(table)
            else:
                table = dest.setdefault(key, _TomlTable())
                if not isinstance(table, _TomlTable) or table.declared:
                    raise ValueError("Conflicting TOML table")
            table.declared = True
    if containers:
        raise ValueError("Unclosed TOML container")
    return config


def detect_codex_provider() -> str:
    try:
        codex_home = pathlib.Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
        source = (codex_home / "config.toml").read_bytes().decode("utf-8")
        config = tomllib.loads(source) if tomllib is not None else read_codex_provider_fallback(source)
    except (OSError, ValueError, RuntimeError):
        return ""

    profiles, selected = config.get("profiles"), config.get("profile")
    selected_profile = profiles.get(selected) if isinstance(profiles, dict) and isinstance(selected, str) else None
    profile = selected_profile if isinstance(selected_profile, dict) else {}
    provider = profile.get("model_provider", config.get("model_provider"))
    if isinstance(provider, str) and provider.strip() and provider.strip().lower() != "openai":
        # Keep arbitrary TOML strings on one line without terminal control characters.
        label = "".join(ch for ch in " ".join(provider.split()) if ch.isprintable())
        return label or "model_provider"
    base_url = profile.get("openai_base_url", config.get("openai_base_url"))
    if isinstance(base_url, str) and base_url.strip():
        return "openai_base_url"
    providers = config.get("model_providers")
    overrides = providers.get("openai") if isinstance(providers, dict) else None
    if isinstance(overrides, dict):
        if (any(isinstance(v, str) and v.strip() for v in (overrides.get(k) for k in CODEX_PROVIDER_STRINGS))
                or any(isinstance(v, dict) and v for v in (overrides.get(k) for k in CODEX_PROVIDER_TABLES))
                or any(isinstance(overrides.get(k), bool) for k in CODEX_PROVIDER_FLAGS)
                or any(type(overrides.get(k)) is int for k in CODEX_PROVIDER_LIMITS)):
            return "model_providers.openai"
    return ""


def probe_version(path: str, *, backend: str | None = None, cwd=None, timeout=5.0) -> str:
    deadline = time.monotonic() + timeout
    proc, job = _popen_worker([path, "--version"], backend=backend, cwd=cwd, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    reader = None
    try:
        sink = RawSink(limit=16 * 1024)
        reader = _ThreadedPipe(proc.stdout) if WINDOWS else _SelectorPipe(proc.stdout)
        eof = False
        while True:
            wait = min(0.1, deadline - time.monotonic())
            if wait <= 0:
                return "版本探测超时"
            if eof:
                if proc.poll() is not None:
                    break
                time.sleep(wait)
            else:
                eof = reader.pump(sink, wait)
        version = ANSI_RE.sub("", sink.data.decode("utf-8", errors="replace")).strip()
        first_line = version.splitlines()[0][:200] if version else ""
        if proc.returncode:
            return f"版本探测失败 (exit {proc.returncode})" + (f" · {first_line}" if first_line else "")
        if backend in ("pi", "opencode"):
            prefix = r"(?:opencode[ \t]+)?" if backend == "opencode" else ""
            match = re.search(rf"^{prefix}(v?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?)[ \t\r]*$",
                              version, re.MULTILINE)
            return match[1] if match else "未返回版本"
        return first_line or "未返回版本"
    finally:
        try:
            if WINDOWS:
                _terminate_tree(proc, job, force=True)
            else:
                _killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        finally:
            if isinstance(reader, _ThreadedPipe):
                reader.close()
                reader.thread.join(timeout=0.1)
            else:
                if reader is not None:
                    reader.close()
                proc.stdout.close()


def run_doctor(ap, args, cfg_path, config, allowed) -> int:
    print(f"Python {platform.python_version()} · {platform.system()} {platform.machine()}")
    print(f"配置文件: {cfg_path or '已禁用'}")
    print(f"allowed_backends: {', '.join(allowed) or '无'}")
    for backend in (args.backend,) if args.backend else BACKENDS:
        include = resolve_user_config(ap, backend, args.include_user_config, cfg_path, config)
        provider = detect_codex_provider() if backend == "codex" else ""
        keep_config = backend not in ISOLATED_BACKENDS or (bool(provider) if include is None else include)
        config_mode = "保留" if keep_config else "隔离"
        if provider and include is None:
            config_mode += "（自动检测）"
        print(f"{TITLES[backend]} · {'已启用' if backend in allowed else '已禁用'} · include_user_config: {config_mode}")
        if backend == "codex":
            print(f"  自定义 provider: {provider or '未检测到'}")
        nested_keys = nested_host_env_keys(backend)
        if nested_keys:
            print(f"  嵌套宿主变量: 已检测到 {', '.join(nested_keys)}（启动时将自动清理）")
        cwd = os.path.abspath(args.repo) if backend in ("claude", "kimi", "devin", "minimax", "pi", "opencode") else None
        try:
            path = resolve_bin(backend, cwd=cwd)
        except _BackendNotFound:
            print(f"  缺失: 请安装 {TITLES[backend]} CLI，并将 {BIN_NAMES[backend]} 加入 PATH"
                  f" 或设置 AGENT_WORKER_{backend.upper()}_BIN。")
            continue
        try:
            version = probe_version(path, backend=backend, cwd=cwd)
        except OSError as exc:
            version = f"版本探测失败 ({exc})"
        print(f"  {path} · {version}")
    return 0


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


def main() -> int:
    if WINDOWS:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    ap = build_parser()
    args = ap.parse_intermixed_args()
    cfg_path, config = load_local_config(ap)
    allowed, allowed_source = allowed_backends(ap, cfg_path, config)
    if args.include_user_config is False and args.backend and args.backend not in ISOLATED_BACKENDS:
        ap.error(f"{args.backend} backend does not support --ignore-user-config")
    if args.effort is not None and args.backend in ("kimi", "devin"):
        ap.error(f"{args.backend} backend does not support -e/--effort")
    if args.skip_git_repo_check and args.backend != "codex":
        ap.error("--skip-git-repo-check is only supported by the codex backend")
    for flag, value in (("--base", args.base), ("--commit", args.commit)):
        if value is not None and not value.strip():
            ap.error(f"{flag} requires a non-empty review target")
    if args.doctor:
        if args.strict_read_only:
            ap.error("--strict-read-only is for reviews, not --doctor")
        if args.prompt:
            ap.error("--doctor does not accept a prompt")
        return run_doctor(ap, args, cfg_path, config, allowed)
    if args.backend is None:
        ap.error("backend is required unless using --doctor")
    if args.backend not in allowed:
        label = "allowed" if allowed_source == "AGENT_WORKER_ALLOWED" else "allowed_backends"
        ap.error(f"backend '{args.backend}' is disabled by {allowed_source} ({label}: {', '.join(allowed) or 'none'})")
    args.include_user_config = resolve_user_config(ap, args.backend, args.include_user_config, cfg_path, config)

    if args.resume is not None and not args.resume.strip():
        ap.error("--resume requires a non-empty session ID")
    if args.fork is not None and not args.fork.strip():
        ap.error("--fork requires a non-empty session ID")

    fixed_review_target = args.base is not None or args.commit is not None or args.uncommitted
    if fixed_review_target and args.backend != "codex":
        ap.error("--base/--commit/--uncommitted are only supported by the codex backend; pass a read-only git diff prompt via stdin instead")
    if (args.resume is not None or args.fork is not None) and fixed_review_target:
        ap.error("--resume/--fork cannot be combined with --base/--commit/--uncommitted (review mode)")
    if args.backend in ("devin", "minimax") and args.fork is not None:
        ap.error(f"{args.backend} backend does not support --fork; use --resume or a fresh run")
    if args.backend != "codex" and args.tier != "default":
        ap.error("--tier is only supported by the codex backend")
    if args.ephemeral and args.backend in ("kimi", "devin", "minimax"):
        ap.error(f"{args.backend} backend does not support --ephemeral")
    if args.ephemeral and (args.resume is not None or args.fork is not None):
        ap.error("--ephemeral cannot be combined with --resume or --fork")
    if args.backend == "pi" and args.effort and args.effort not in PI_EFFORTS:
        ap.error(f"pi backend --effort must be one of: {', '.join(PI_EFFORTS)}")
    if args.backend == "opencode" and args.effort is not None:
        if args.effort not in OPENCODE_EFFORTS:
            ap.error(f"opencode backend --effort must be one of: {', '.join(OPENCODE_EFFORTS)}")
        if not args.model.strip():
            ap.error("opencode backend --effort requires --model")
        if "#" in args.model:
            ap.error("opencode backend --effort cannot be combined with a #variant in --model")

    is_review = bool(args.review or fixed_review_target)
    if args.strict_read_only:
        if not is_review:
            ap.error("--strict-read-only requires --review, --base, --commit or --uncommitted")
        if REVIEW_PROTECTION[args.backend] == "prompt":
            ap.error(f"{args.backend} has prompt-only review protection; --strict-read-only requires codex or pi")

    prompt_text = args.prompt
    if not prompt_text and not sys.stdin.isatty():
        if args.backend == "codex" and fixed_review_target:
            prompt_text = read_stdin_nonblocking()
        else:
            prompt_text = sys.stdin.buffer.read().decode("utf-8", errors="replace")

    if fixed_review_target and prompt_text.strip():
        ap.error(
            "--base/--commit/--uncommitted do not accept a prompt; "
            "drop the target flag and state the diff scope in your --review prompt for a custom read-only review"
        )
    if not prompt_text.strip() and not fixed_review_target:
        ap.error("Prompt is required")

    try:
        ctx = Ctx(args, is_review, fixed_review_target)
    except (ValueError, OSError, RuntimeError) as exc:
        ap.error(str(exc))
    ctx.prompt = prompt_text
    ctx.uses_cjk = bool(CJK_RE.search(prompt_text))
    if is_review and not fixed_review_target and prompt_text.strip():
        review_notice = READ_ONLY_REVIEW if ctx.uses_cjk else READ_ONLY_REVIEW_EN
        ctx.prompt = f"{prompt_text.rstrip()}\n\n{review_notice}\n"
    ui = UI(args.thinking)

    if not os.path.isdir(ctx.repo):
        msg = f"❌ 目标目录不存在或不是目录: {ctx.repo}"
    else:
        msg = ""
        try:
            if ctx.out_file.is_dir():
                msg = f"❌ 输出报告路径不能是目录: {ctx.out_file}"
            else:
                ctx.out_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            msg = f"❌ 无法准备输出报告路径 {ctx.out_file}: {exc}"
    if msg:
        ctx.failure_kind = "preflight"
        log_error(ctx, msg, mode="w")
        return finish_run(ctx, ui, 2)

    mode_label = ctx.mode
    if args.resume or args.fork:
        mode_label += f":{(args.resume or args.fork)[:8]}"

    meta_parts = []
    if ctx.effort:
        meta_parts.append(ctx.effort)
    if ctx.backend == "codex" and args.tier != "default":
        meta_parts.append(args.tier)
    if mode_label != "exec":
        meta_parts.append(mode_label)
    if ctx.review_protection:
        meta_parts.append(ctx.review_protection)
    if args.strict_read_only:
        meta_parts.append("strict-read-only")
    if args.ephemeral:
        meta_parts.append("ephemeral")

    model_display = ctx.model or "default"
    if meta_parts:
        safe_print(f"🚀 {ctx.title} · {model_display} ({' · '.join(meta_parts)}) · {ctx.repo_name}")
    else:
        safe_print(f"🚀 {ctx.title} · {model_display} · {ctx.repo_name}")
    limit = f" · 硬时限 {args.timeout:g}s" if args.timeout is not None else ""
    safe_print(f"运行目录: {ctx.out_dir}{limit}")
    ui.last_print = safe_print(RULE_LINE)

    rc = 2
    steps = 0
    cost = ""
    if args.timeout is not None:
        ctx.deadline = time.monotonic() + args.timeout
    try:
        if ctx.backend == "codex":
            rc, steps, cost = run_codex(ctx, ui)
        elif ctx.backend in ("claude", "qoder"):
            rc, steps, cost = run_claude_like(ctx, ui)
        elif ctx.backend == "kimi":
            rc, steps, cost = run_kimi(ctx, ui)
        elif ctx.backend == "minimax":
            rc, steps, cost = run_minimax(ctx, ui)
        elif ctx.backend == "pi":
            rc, steps, cost = run_pi(ctx, ui)
        elif ctx.backend == "opencode":
            rc, steps, cost = run_opencode(ctx, ui)
        else:
            rc, steps, cost = run_devin(ctx, ui)
    except _BackendNotFound as exc:
        rc = 127
        ctx.missing_bin = True
        log_error(ctx, _missing_bin_message(exc.filename), mode="w")
        try:
            ctx.events_file.write_text("", encoding="utf-8")
        except OSError as clear_exc:
            log_error(ctx, f"❌ 无法清空事件日志 {ctx.events_file}: {clear_exc}")
        write_report(ctx, "", rc, ui, "partial")
    except Exception as exc:
        # Always finalize the run, including errors while draining an unterminated event.
        ctx.failure_kind = "runner_error"
        ctx.record_status(f"运行失败 ({type(exc).__name__})", error=True)
        log_error(ctx, f"❌ {ctx.last_status}: {exc}")
    return finish_run(ctx, ui, rc, steps, cost)


if __name__ == "__main__":
    sys.exit(main())
