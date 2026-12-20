"""Backend capabilities, executable lookup, configuration and Codex provider detection."""
from __future__ import annotations

import argparse
import datetime
import errno
import json
import os
import pathlib
import re
import stat
from dataclasses import dataclass

try:
    import tomllib
except ImportError:  # Python 3.9–3.10
    tomllib = None


@dataclass(frozen=True)
class BackendSpec:
    title: str
    binary: str
    review_protection: str = "prompt"
    supports_isolation: bool = False
    supports_effort: bool = True
    supports_fork: bool = True
    supports_ephemeral: bool = True


BACKEND_SPECS = {
    "codex": BackendSpec("Codex", "codex", "sandbox", supports_isolation=True),
    "claude": BackendSpec("Claude", "claude", supports_isolation=True),
    "qoder": BackendSpec("Qoder", "qodercli", supports_isolation=True),
    "kimi": BackendSpec("Kimi", "kimi", supports_effort=False, supports_ephemeral=False),
    "devin": BackendSpec("Devin", "devin", supports_effort=False, supports_fork=False, supports_ephemeral=False),
    "minimax": BackendSpec("MiniMax", "mcode", supports_fork=False, supports_ephemeral=False),
    "pi": BackendSpec("Pi", "pi", "tools"),
    "opencode": BackendSpec("OpenCode", "opencode"),
    "agy": BackendSpec("Antigravity", "agy", supports_fork=False, supports_ephemeral=False),
    "dsh": BackendSpec("dsh-TUI", "dsh-tui", supports_fork=False, supports_ephemeral=False),
}
BACKENDS = tuple(BACKEND_SPECS)
ISOLATED_BACKENDS = tuple(name for name, spec in BACKEND_SPECS.items() if spec.supports_isolation)

NESTED_HOST_ENV = {
    "qoder": ("QODER_AGENT_SDK_ENTRYPOINT",),
    "claude": ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"),
    "pi": ("PI_SESSION_ID", "PI_SESSION_FILE", "PI_PROVIDER", "PI_MODEL", "PI_REASONING_LEVEL"),
    "opencode": ("OPENCODE", "OPENCODE_SESSION_ID"),
    "agy": (
        "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_TRAJECTORY_ID",
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_SOURCE_METADATA",
    ),
    "dsh": (
        "DSH_SESSION_ID",
        "DSH_PTY_SESSION_ID",
        "DSH_SHELL",
        "DSH_PROFILE",
        "DSH_PROFILE_DIR",
        "DSH_TUI_RESUME_SESSION",
        "DSH_TUI_BACKEND",
        "DSH_TUI_PRESET",
        "DSH_TUI_PROFILE",
        "DSH_TUI_WORKSPACE_TARGET",
        "DSH_TUI_RESTART_CHILD",
    ),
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
    "agy": ["~/.local/bin/agy", "/opt/homebrew/bin/agy", "/usr/local/bin/agy"],
    "dsh": [
        "~/.local/bin/dsh-tui", "~/Library/pnpm/dsh-tui", "~/.local/share/pnpm/dsh-tui",
        "~/.npm-global/bin/dsh-tui", "/opt/homebrew/bin/dsh-tui", "/usr/local/bin/dsh-tui",
        "~/.local/bin/dst", "~/Library/pnpm/dst", "~/.local/share/pnpm/dst", "~/.npm-global/bin/dst",
    ],
}
if WINDOWS:
    for backend, candidates in FALLBACK_BINS.items():
        name = BACKEND_SPECS[backend].binary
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
    FALLBACK_BINS["dsh"][:0] = [
        r"%LOCALAPPDATA%\pnpm\dsh-tui.cmd",
        r"%LOCALAPPDATA%\pnpm\dst.cmd",
        r"%APPDATA%\npm\dst.cmd",
    ]


DEFAULT_CONFIG_PATH = "~/.config/agent-worker/config.json"
PI_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
OPENCODE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
DSH_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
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

    program = BACKEND_SPECS[backend].binary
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


def resolve_model_effort(args, is_review: bool) -> tuple[str, str]:
    backend = args.backend
    if backend == "codex":
        return args.model or "", args.effort or ("high" if is_review else "medium")
    if backend == "claude":
        return args.model or "opus", args.effort or ("high" if is_review else "medium")
    if backend == "qoder":
        return args.model or "DeepSeek-Flash", args.effort or "high"
    if backend == "devin":
        return args.model or "swe-2-1-high", ""
    if backend == "minimax":
        return args.model or "", args.effort or ("high" if is_review else "medium")
    if backend == "agy":
        if args.model:
            return args.model, args.effort or ""
        if args.effort:
            return "gemini-4-neon", args.effort
        return "gemini-4-neon-high", ""
    if backend in ("pi", "opencode", "dsh"):
        return args.model or "", args.effort or ""
    return args.model or "", ""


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
