#!/usr/bin/env python3
"""Tests for the unified worker runner using mock CLI executables and a temporary Devin SQLite DB."""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_worker.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import config as worker_config
from scripts import reporting, run_worker, runtime
from scripts.backends import agy, codex, devin, dsh, kimi, minimax, opencode

MOCK_HEADER = """#!/usr/bin/env python3
import json, os, signal, sqlite3, subprocess, sys, time
_argv = os.environ.get("MOCK_ARGV")
if _argv:
    with open(_argv, "w", encoding="utf-8") as _fh:
        _args = sys.argv[1:]
        # Capture file-backed instructions while the batch wrapper's temporary file exists.
        if os.environ.get("MOCK_PROMPT_COPY") and "--append-system-prompt-file" in _args:
            _index = _args.index("--append-system-prompt-file") + 1
            with open(_args[_index], encoding="utf-8") as _prompt:
                _args[_index] = _prompt.read()
        _fh.write(json.dumps(_args))
"""

DEVIN_SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, working_directory TEXT, last_activity_at REAL, main_chain_id TEXT);
CREATE TABLE message_nodes (node_id TEXT, parent_node_id TEXT, session_id TEXT, chat_message TEXT);
"""


def tool_node(path, name="Edit", text="正在处理"):
    return json.dumps(
        {
            "role": "assistant",
            "content": text,
            "tool_calls": [
                {"id": "t-" + path, "function": {"name": name, "arguments": json.dumps({"path": path})}}
            ],
        },
        ensure_ascii=False,
    )


_FAKE_PID_SEQ = itertools.count(900_000_000)
_REAL_SUBPROC_RE = re.compile(r"\b(?:sleep\s*\(|subprocess\b|signal\b|os\.kill\b|os\.fork\b|multiprocessing\b)")
_COMPILED_MOCK_CACHE: dict[str, object] = {}


class _NoopJob:
    def close(self) -> None:
        pass


class _CaptureStdin:
    def __init__(self, buf: io.BytesIO, ready: threading.Event):
        self._buf = buf
        self._ready = ready

    def write(self, data: bytes) -> int:
        return self._buf.write(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self._ready.set()


class _InProcessMockProc:
    """Execute a pure-Python test mock in-process while keeping real pipe/sink/runtime plumbing."""

    def __init__(self, source: str, cmd: list[str], *, env: dict[str, str], cwd, stdin_mode, stderr_target):
        self.pid = next(_FAKE_PID_SEQ)
        self._source = source
        self._cmd = [str(part) for part in cmd]
        self._env = env
        self._cwd = None if cwd is None else os.fspath(cwd)
        self._stderr_target = stderr_target
        self._stdin_buf = io.BytesIO()
        self._stdin_ready = threading.Event()
        if stdin_mode == subprocess.PIPE:
            self.stdin = _CaptureStdin(self._stdin_buf, self._stdin_ready)
        else:
            self.stdin = None
            self._stdin_ready.set()
        self._r_fd, self._w_fd = os.pipe()
        self._stdout_file = os.fdopen(self._r_fd, "rb")
        self._ran = False
        self.returncode: int | None = None

    @property
    def stdout(self):
        self._ensure_ran()
        return self._stdout_file

    def _write_pipe(self, data: bytes) -> None:
        w_fd = self._w_fd
        self._w_fd = -1
        if w_fd < 0:
            return
        if len(data) <= 32768:
            try:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    written += os.write(w_fd, view[written:])
            except OSError:
                pass
            finally:
                try:
                    os.close(w_fd)
                except OSError:
                    pass
            return

        def writer() -> None:
            try:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    written += os.write(w_fd, view[written:written + 32768])
            except OSError:
                pass
            finally:
                try:
                    os.close(w_fd)
                except OSError:
                    pass

        threading.Thread(target=writer, daemon=True).start()

    def _ensure_ran(self) -> None:
        if self._ran:
            return
        self._ran = True
        self._stdin_ready.wait(timeout=5.0)
        stdin_bytes = self._stdin_buf.getvalue()
        out_raw = io.BytesIO()
        merge_stderr = self._stderr_target == subprocess.STDOUT
        err_raw = out_raw if merge_stderr else io.BytesIO()
        mock_in = io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding="utf-8", errors="replace")
        mock_out = io.TextIOWrapper(out_raw, encoding="utf-8", errors="replace", write_through=True)
        mock_err = mock_out if merge_stderr else io.TextIOWrapper(err_raw, encoding="utf-8", errors="replace", write_through=True)

        old_argv = sys.argv
        old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
        old_cwd = os.getcwd()
        rc = 0
        try:
            code = _COMPILED_MOCK_CACHE.get(self._source)
            if code is None:
                code = compile(self._source, "<mock>", "exec")
                _COMPILED_MOCK_CACHE[self._source] = code
            with patch.dict(os.environ, self._env, clear=True):
                if self._cwd is not None:
                    os.chdir(self._cwd)
                sys.argv = self._cmd
                sys.stdin, sys.stdout, sys.stderr = mock_in, mock_out, mock_err
                ns = {"__name__": "__main__", "__file__": self._cmd[0]}
                try:
                    exec(code, ns)
                except SystemExit as exc:
                    if exc.code is None:
                        rc = 0
                    elif isinstance(exc.code, int):
                        rc = exc.code
                    else:
                        mock_err.write(f"{exc.code}\n")
                        rc = 1
                except Exception:
                    traceback.print_exc(file=mock_err)
                    rc = 1
                finally:
                    for obj in ns.values():
                        if isinstance(obj, sqlite3.Connection):
                            try:
                                obj.close()
                            except sqlite3.Error:
                                pass
        finally:
            try:
                mock_out.flush()
                if not merge_stderr:
                    mock_err.flush()
            finally:
                sys.argv = old_argv
                sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
                if os.getcwd() != old_cwd:
                    os.chdir(old_cwd)
                mock_in.detach()
                mock_out.detach()
                if not merge_stderr:
                    mock_err.detach()

        out_bytes = out_raw.getvalue()
        if not merge_stderr and self._stderr_target is not None and hasattr(self._stderr_target, "write"):
            err_bytes = err_raw.getvalue()
            if err_bytes:
                self._stderr_target.write(err_bytes.decode("utf-8", errors="replace"))
                self._stderr_target.flush()
        self.returncode = rc
        self._write_pipe(out_bytes)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._ensure_ran()
        return self.returncode

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def send_signal(self, sig) -> None:
        pass


class WorkerTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._tmp.name)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.codex_home = self.dir / "codex-home"
        self.codex_home.mkdir()
        self._counter = 0
        self._mock_sources: dict[str, str] = {}

    def tearDown(self):
        self._tmp.cleanup()

    def path(self, name):
        self._counter += 1
        return self.dir / f"{name}-{self._counter}"

    def write_mock(self, backend, body):
        path = self.path(f"mock-{backend}")
        script = path.with_suffix(".py") if os.name == "nt" else path
        source = MOCK_HEADER + textwrap.dedent(body)
        script.write_text(source, encoding="utf-8")
        if os.name == "nt":
            path = path.with_suffix(".cmd")
            path.write_bytes(f'@echo off\r\n"%MOCK_PYTHON_EXE%" "%~dp0{script.name}" %*\r\n'.encode("ascii"))
        else:
            path.chmod(0o755)
        if not _REAL_SUBPROC_RE.search(body):
            for key in (os.path.abspath(path), os.path.realpath(path)):
                self._mock_sources[key] = source
        return path

    def register_mock_alias(self, new_path, orig_path):
        source = self._mock_sources.get(os.path.abspath(orig_path)) or self._mock_sources.get(os.path.realpath(orig_path))
        if source is not None:
            for key in (os.path.abspath(new_path), os.path.realpath(new_path)):
                self._mock_sources[key] = source

    def env_for(self, backend, mock, env_extra=None):
        env = {
            key: value for key, value in os.environ.items()
            if not (key.startswith(("AGENT_WORKER_", "CLI_WORKER_")) and key.endswith("_BIN"))
            and key not in ("AGENT_WORKER_DEVIN_DB", "CLI_WORKER_DEVIN_DB")
        }
        env["PYTHONIOENCODING"] = "utf-8"
        env["MOCK_PYTHON_EXE"] = sys.executable
        env["CODEX_HOME"] = str(self.codex_home)
        env["AGENT_WORKER_CONFIG"] = ""
        env.pop("AGENT_WORKER_ALLOWED", None)
        env.pop("AGENT_WORKER_INCLUDE_USER_CONFIG", None)
        env["AGENT_WORKER_DEVIN_DB"] = str(self.dir / "isolated-devin.db")
        if backend == "pi":
            env["PI_CODING_AGENT_DIR"] = str(self.dir / "pi-agent")
            env["PI_CODING_AGENT_SESSION_DIR"] = str(self.dir / "pi-sessions")
        if env_extra:
            env.update(env_extra)
        env[f"AGENT_WORKER_{backend.upper()}_BIN"] = str(mock)
        return env

    def run_cli(self, backend, mock, *args, prompt=None, stdin_text=None, env_extra=None,
                timeout=90, repo=None, cwd=None, outdir=None, real_subprocess=False):
        if outdir is None:
            outdir = self.path("out")
        outdir_path = pathlib.Path(outdir)
        if not outdir_path.is_absolute():
            outdir_path = pathlib.Path(cwd or os.getcwd()) / outdir_path
        argv = ["-C", str(repo or self.repo), "-d", str(outdir), *args]
        if prompt is not None:
            argv.append(prompt)
        proc = self.run_argv(
            backend, mock, argv, stdin_text=stdin_text or "",
            env_extra=env_extra, cwd=cwd, timeout=timeout, real_subprocess=real_subprocess,
        )
        return proc, outdir_path

    def _lookup_inproc_mock(self, cmd0: str) -> str | None:
        if not cmd0:
            return None
        abs_path = os.path.abspath(cmd0)
        source = self._mock_sources.get(abs_path) or self._mock_sources.get(os.path.realpath(abs_path))
        if source is None:
            return None
        if not os.path.isfile(abs_path):
            return None
        if os.name != "nt" and not os.access(abs_path, os.X_OK):
            return None
        return source

    def run_argv(self, backend, mock, argv, *, stdin_text="", env_extra=None, cwd=None, timeout=90,
                 real_subprocess=False):
        env = self.env_for(backend, mock, env_extra)
        raw_argv = [backend, *[str(a) for a in argv]] if backend is not None else [str(a) for a in argv]
        return self._exec_cli(
            raw_argv, env=env, stdin_text=stdin_text, cwd=cwd, timeout=timeout,
            real_subprocess=real_subprocess,
        )

    def _exec_cli(self, raw_argv, *, env, stdin_text="", cwd=None, timeout=90, real_subprocess=False):
        full_argv = [str(SCRIPT), *[str(a) for a in raw_argv]]
        if real_subprocess or self._testMethodName.startswith("test_windows_"):
            return subprocess.run(
                [sys.executable, *full_argv],
                input=stdin_text,
                capture_output=True,
                encoding="utf-8",
                env=env,
                cwd=cwd,
                timeout=timeout,
            )

        orig_popen_worker = runtime._popen_worker
        orig_killpg = runtime._killpg
        fake_pids: set[int] = set()

        def patched_popen_worker(cmd, *, backend=None, **kwargs):
            source = self._lookup_inproc_mock(str(cmd[0])) if cmd else None
            if source is None:
                return orig_popen_worker(cmd, backend=backend, **kwargs)
            proc_env = kwargs.get("env")
            drop_keys = runtime.nested_host_env_keys(backend, proc_env)
            eff_env = (os.environ if proc_env is None else proc_env).copy()
            for key in drop_keys:
                eff_env.pop(key, None)
            if runtime.WINDOWS:
                eff_env = {key.upper(): value for key, value in eff_env.items()}
                eff_env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
            proc = _InProcessMockProc(
                source, cmd, env=eff_env, cwd=kwargs.get("cwd"),
                stdin_mode=kwargs.get("stdin"), stderr_target=kwargs.get("stderr"),
            )
            fake_pids.add(proc.pid)
            return proc, (_NoopJob() if runtime.WINDOWS else None)

        def patched_killpg(pgid: int, sig: int) -> None:
            if pgid in fake_pids:
                return
            orig_killpg(pgid, sig)

        out_raw = io.BytesIO()
        err_raw = io.BytesIO()
        stdout_wrap = io.TextIOWrapper(out_raw, encoding="utf-8", errors="replace", write_through=True)
        stderr_wrap = io.TextIOWrapper(err_raw, encoding="utf-8", errors="replace", write_through=True)
        stdin_file = tempfile.TemporaryFile()
        stdin_file.write(stdin_text.encode("utf-8"))
        stdin_file.seek(0)
        stdin_wrap = io.TextIOWrapper(stdin_file, encoding="utf-8", errors="replace")

        old_argv = sys.argv
        old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
        old_cwd = os.getcwd()
        rc = 0
        try:
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(tempfile, "tempdir", None), \
                    patch.object(runtime, "_popen_worker", side_effect=patched_popen_worker), \
                    patch.object(runtime, "_killpg", side_effect=patched_killpg):
                if cwd is not None:
                    os.chdir(cwd)
                sys.argv = full_argv
                sys.stdin, sys.stdout, sys.stderr = stdin_wrap, stdout_wrap, stderr_wrap
                try:
                    rc = run_worker.main()
                except SystemExit as exc:
                    if exc.code is None:
                        rc = 0
                    elif isinstance(exc.code, int):
                        rc = exc.code
                    else:
                        stderr_wrap.write(f"{exc.code}\n")
                        rc = 1
        finally:
            try:
                stdout_wrap.flush()
                stderr_wrap.flush()
            finally:
                sys.argv = old_argv
                sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
                if os.getcwd() != old_cwd:
                    os.chdir(old_cwd)
                stdout_wrap.detach()
                stderr_wrap.detach()
                stdin_wrap.close()

        return subprocess.CompletedProcess(
            [sys.executable, *full_argv],
            rc,
            out_raw.getvalue().decode("utf-8", errors="replace"),
            err_raw.getvalue().decode("utf-8", errors="replace"),
        )

    def read(self, outdir, name):
        return (outdir / name).read_text(encoding="utf-8")

    def init_devin_db(self):
        db = self.path("sessions # % 数据.db")
        conn = sqlite3.connect(str(db))
        conn.executescript(DEVIN_SCHEMA)
        conn.commit()
        conn.close()
        return db

    @staticmethod
    def _pid_alive(pid):
        if os.name == "nt":
            import _winapi

            try:
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
            except OSError as exc:
                if exc.winerror == 87:  # ERROR_INVALID_PARAMETER: PID is gone
                    return False
                raise
            try:
                return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            finally:
                _winapi.CloseHandle(handle)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        stat = out.stdout.strip()
        return bool(stat) and not stat.startswith("Z")

    def assert_pid_reaped(self, pid, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._pid_alive(pid):
                return
            time.sleep(0.05)
        self.assertFalse(self._pid_alive(pid), f"process {pid} still alive")

    # ------------------------------------------------------------------ codex

    def test_codex_exec_stream_and_report(self):
        argv_file = self.dir / "codex-argv.json"
        mock = self.write_mock("codex", """
            events = [
                {"type": "thread.started", "thread_id": "th-123"},
                {"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "pytest -q"}},
                {"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "pytest -q", "exit_code": 0}},
                {"type": "item.completed", "item": {"id": "f1", "type": "file_change", "changes": [{"path": "a.py"}]}},
                {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Final report body"}},
                {"type": "turn.completed"},
            ]
            for ev in events:
                print(json.dumps(ev), flush=True)
        """)
        proc, outdir = self.run_cli("codex", mock, prompt="do it", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "Final report body")
        self.assertEqual(self.read(outdir, "sid").strip(), "th-123")
        info = json.loads(self.read(outdir, "result.json"))
        self.assertEqual(info["effort"], "medium")
        self.assertEqual(info["steps"], 2)
        self.assertIsNone(info["review_protection"])
        self.assertTrue(info["session_confirmed"])
        self.assertNotIn("th-123", self.read(outdir, "result.json"))
        header, first, sub, summary = proc.stdout.splitlines()
        self.assertEqual(header, f"[start] codex default (medium) repo=repo dir={outdir}")
        self.assertRegex(first, r"^\d\d:\d\d \[test\] running$")
        self.assertRegex(sub, r"^\d\d:\d\d \[edit\] a\.py$")
        self.assertEqual(summary[6:], f"[done] ok steps=2 report={outdir / 'out.md'}")
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertIn("--ignore-user-config", argv)
        self.assertIn("model_reasoning_effort=medium", argv)
        self.assertIn("service_tier=default", argv)
        self.assertEqual(list(outdir.glob(".out.stage.*")), [])

    def test_startup_shows_temp_directory_and_explicit_deadline(self):
        mock = self.write_mock("codex", 'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"ok"}}))')
        env = {k: str(self.dir) for k in ("TMPDIR", "TEMP", "TMP")}
        proc = self.run_argv("codex", mock, ["-C", str(self.repo), "--timeout", "60.5", "go"], env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_dir, = self.dir.glob("worker.codex.*")
        self.assertIn(f"timeout=60.5s repo=repo dir={run_dir}", proc.stdout.splitlines()[0])
        self.assertTrue((run_dir / "events.jsonl").exists())

    def test_codex_collab_progress_counts_completed_calls_once(self):
        mock = self.write_mock("codex", """
            for tool in ("spawn_agent", "send_input", "wait", "close_agent"):
                item = {"type":"collab_tool_call", "id":tool, "tool":tool, "sender_thread_id":"parent",
                        "receiver_thread_ids":["child"], "prompt":"private instructions",
                        "agents_states":{"child":{"status":"running","message":"private progress"}}}
                for phase in ("started", "updated", "completed", "completed"):
                    item["status"] = ("failed" if tool == "close_agent" else "completed") if phase == "completed" else "in_progress"
                    print(json.dumps({"type":"item." + phase,"item":item}))
            print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"final"}}))
        """)
        proc, out = self.run_cli("codex", mock, "-e", "ultra", prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(self.read(out, "result.json"))["steps"], 4)
        for cue in ("spawn_agent status=running", "spawn_agent status=completed", "send_input", "wait", "close_agent status=failed"):
            self.assertIn(f"[agent] {cue}", proc.stdout)
        self.assertNotIn("private", proc.stdout)
        self.assertIn("running=1", proc.stdout)
        self.assertEqual(self.read(out, "out.md"), "final")

    def test_failure_and_progress_redact_before_clipping_but_preserve_raw_logs(self):
        mock = self.write_mock("codex", """
            text = "ghp_example123 Bearer " + "A"*100 + " sk-example-secret OPENAI_API_KEY=example456"
            print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":text}}))
            print(json.dumps({"type":"item.started","item":{"type":"web_search"}}))
            print(json.dumps({"type":"turn.failed","error":{"message":"token: example789"}}))
            print(json.dumps({"apiKey": "example000"}), file=sys.stderr)
            print("Authorization: Bearer example999", file=sys.stderr)
        """)
        proc, out = self.run_cli("codex", mock, prompt="go")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        failure = self.read(out, "failure.md")
        for target in (proc.stdout, failure):
            self.assertIn("[REDACTED]", target)
            self.assertNotIn("example", target)
            self.assertNotIn("A"*8, target)
        self.assertIn("ghp_example123", self.read(out, "events.jsonl"))
        self.assertIn("example000", self.read(out, "stderr.log"))

    def test_long_timeout_recommends_concise_fresh_session(self):
        mock = self.write_mock("codex", """
            print(json.dumps({"type":"thread.started","thread_id":"long-session"}))
            for i in range(20):
                print(json.dumps({"type":"item.completed","item":{"type":"web_search","id":str(i)}}), flush=True)
            time.sleep(10)
        """)
        with patch.object(runtime, "TERM_GRACE", 0.1):
            proc, out = self.run_cli("codex", mock, "--timeout", "1.5", prompt="go")
        self.assertEqual(proc.returncode, 124, proc.stderr)
        failure = self.read(out, "failure.md")
        self.assertRegex(failure, r"最后有效进展距终止: \d+s")
        self.assertIn("工作区改动和最后输出", failure)
        self.assertIn("省略 --timeout，用精简交接启动新会话", failure)
        self.assertIn("next=check changes and last output, omit --timeout", proc.stdout)
        self.assertNotIn("--resume", failure + proc.stdout)

    def test_codex_auto_detects_custom_provider_or_base_url(self):
        mock = self.write_mock("codex", 'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"ok"}}))')
        argv_file = self.dir / "argv.json"
        config = self.codex_home / "config.toml"
        for source, label, thinking in (
            ('model_provider = "magpie" # relay\n[model_providers.magpie]\nname = "Magpie"\n', "magpie", "auto"),
            ("model_provider = 'openai'\nopenai_base_url = 'https://relay.example/v1#route' # relay\n",
             "openai_base_url", "off"),
        ):
            with self.subTest(label=label):
                config.write_text(source, encoding="utf-8")
                proc, _ = self.run_cli(
                    "codex", mock, "--thinking", thinking, prompt="go", env_extra={"MOCK_ARGV": str(argv_file)},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = json.loads(argv_file.read_text(encoding="utf-8"))
                self.assertNotIn("--ignore-user-config", argv)
                for setting in ("service_tier=default", "model_reasoning_effort=medium", "model_reasoning_summary=concise"):
                    self.assertEqual(argv[argv.index(setting) - 1], "-c")
                self.assertIn(f"provider={label} user_config=auto", proc.stdout.splitlines()[0])
                self.assertNotIn("relay.example", proc.stdout)

    def test_codex_ignores_default_nested_or_malformed_provider_settings(self):
        mock = self.write_mock("codex", 'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"ok"}}))')
        argv_file = self.dir / "argv.json"
        for source in (
            'model_provider = "OpEnAI"\nopenai_base_url = ""\n',
            '[projects."/repo"]\nmodel_provider = "magpie"\n[mcp_servers.relays]\nopenai_base_url = "https://relay.example"\n',
            'model_provider = "magpie"\nopenai_base_url = "unterminated\n',
        ):
            with self.subTest(source=source):
                (self.codex_home / "config.toml").write_text(source, encoding="utf-8")
                proc, _ = self.run_cli("codex", mock, prompt="go", env_extra={"MOCK_ARGV": str(argv_file)})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("--ignore-user-config", json.loads(argv_file.read_text(encoding="utf-8")))
                self.assertNotIn("user_config=auto", proc.stdout)

    def test_codex_user_config_precedence(self):
        (self.codex_home / "config.toml").write_text('model_provider = "magpie"\n', encoding="utf-8")
        mock = self.write_mock("codex", 'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"ok"}}))')
        argv_file = self.dir / "argv.json"
        config = self.dir / "config.json"
        for setting, env_value, flags, isolated, auto in (
            (False, "", (), True, False),
            (True, "", (), False, False),
            (["claude"], "", (), False, True),
            (["codex"], "", (), False, False),
            (True, "false", (), True, False),
            (True, "claude", (), True, False),
            (False, "codex, claude", (), False, False),
            (False, "*", (), False, False),
            (True, "all", ("--ignore-user-config",), True, False),
            (["claude"], "", ("--ignore-user-config",), True, False),
            (False, "none", ("--include-user-config",), False, False),
        ):
            with self.subTest(setting=setting, env=env_value, flags=flags):
                config.write_text(json.dumps({"include_user_config": setting}), encoding="utf-8")
                proc, _ = self.run_cli("codex", mock, *flags, prompt="go", env_extra={
                    "MOCK_ARGV": str(argv_file),
                    "AGENT_WORKER_CONFIG": str(config),
                    "AGENT_WORKER_INCLUDE_USER_CONFIG": env_value,
                })
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = json.loads(argv_file.read_text(encoding="utf-8"))
                self.assertEqual("--ignore-user-config" in argv, isolated)
                self.assertEqual("user_config=auto" in proc.stdout, auto)

    def test_user_config_flags_are_mutually_exclusive(self):
        proc, _ = self.run_cli(
            "codex", self.dir / "unused", "--include-user-config", "--ignore-user-config", prompt="go",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not allowed with argument --include-user-config", proc.stderr)

    def test_codex_fixed_reviews_keep_native_target_and_empty_stdin(self):
        argv_file = self.dir / "codex-review-argv.json"
        mock = self.write_mock("codex", """
            assert sys.stdin.buffer.read() == b""
            print(json.dumps({"type": "thread.started", "thread_id": "native-sid"}))
            print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "native review"}}))
        """)
        for target in (("--base", "main"), ("--commit", "abc123"), ("--uncommitted",)):
            with self.subTest(target=target):
                proc, outdir = self.run_cli("codex", mock, "--strict-read-only", *target, env_extra={"MOCK_ARGV": str(argv_file)})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.read(outdir, "out.md"), "native review")
                self.assertEqual(self.read(outdir, "sid").strip(), "native-sid")
                self.assertIn("[start] codex default (high) mode=review protection=sandbox strict=true", proc.stdout)
                argv = json.loads(argv_file.read_text(encoding="utf-8"))
                self.assertIn("review", argv)
                self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
                self.assertEqual(argv[argv.index("approval_policy=never") - 1], "-c")
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
                self.assertEqual(argv[-len(target):], list(target))
                self.assertNotIn("-", argv)
        bare_in_repo, _ = self.run_cli("codex", mock, "--base", "main", outdir=self.repo / "bare-native-out")
        self.assertEqual(bare_in_repo.returncode, 2, bare_in_repo.stderr)
        self.assertIn("outside the checkout", bare_in_repo.stderr)

    def test_codex_custom_review_decouples_full_access_from_strict_sandbox(self):
        argv_file = self.dir / "codex-review-prompt-argv.json"
        prompt_file = self.dir / "codex-review-prompt.txt"
        mock = self.write_mock("codex", """
            Path = __import__("pathlib").Path
            Path(os.environ["MOCK_PROMPT"]).write_text(sys.stdin.read(), encoding="utf-8")
            print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "reviewed"}}), flush=True)
            print(json.dumps({"type": "turn.completed"}), flush=True)
        """)
        env = {"MOCK_ARGV": str(argv_file), "MOCK_PROMPT": str(prompt_file)}
        proc, outdir = self.run_cli("codex", mock, "--review", prompt="please review", env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "reviewed")
        self.assertIn("[start] codex default (high) mode=review protection=prompt", proc.stdout)
        self.assertEqual(json.loads(self.read(outdir, "result.json"))["review_protection"], "prompt")
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("review", argv)
        self.assertNotIn("--sandbox", argv)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertIn("model_reasoning_effort=high", argv)
        self.assertIn("read-only queries only", prompt_file.read_text(encoding="utf-8"))

        strict_proc, strict_out = self.run_cli(
            "codex", mock, "--review", "--strict-read-only", prompt="please review", env_extra=env
        )
        self.assertEqual(strict_proc.returncode, 0, strict_proc.stderr)
        self.assertIn("[start] codex default (high) mode=review protection=sandbox strict=true", strict_proc.stdout)
        self.assertEqual(json.loads(self.read(strict_out, "result.json"))["review_protection"], "sandbox")
        strict_argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(strict_argv[-1], "-")
        self.assertEqual(strict_argv[strict_argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(strict_argv[strict_argv.index("approval_policy=never") - 1], "-c")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", strict_argv)

    def test_codex_strict_review_keeps_sandbox_with_custom_provider(self):
        (self.codex_home / "config.toml").write_text('model_provider = "relay"\n', encoding="utf-8")
        argv_file = self.path("argv")
        mock = self.write_mock("codex", """
            print(json.dumps({"type": "thread.started", "thread_id": "private-id"}))
            print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}))
        """)
        proc, outdir = self.run_cli("codex", mock, "--review", "--strict-read-only", "--ephemeral",
                                    prompt="check", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertNotIn("--ignore-user-config", argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual([v for v in argv if v.startswith("approval_policy=")], ["approval_policy=never"])
        self.assertFalse((outdir / "sid").exists())
        self.assertFalse(json.loads(self.read(outdir, "result.json"))["session_confirmed"])

    def test_review_then_resume_uses_confirmed_sid_and_switches_prompt_on_all_backends(self):
        review_hint_en = "This is a read-only review."
        progress_hint_en = "keep transitional progress notes to one brief sentence"
        write_boundary_en = "do not run git commit or git push"
        progress_hint_zh = "工具调用之间的过渡进度说明"
        write_boundary_zh = "不要执行 git commit 或 git push"
        for backend in ("codex", "claude", "qoder", "kimi", "devin", "minimax"):
            with self.subTest(backend=backend):
                prompt_file = self.path("received-prompt")
                argv_file = self.path("received-argv")
                db_path = self.init_devin_db() if backend == "devin" else self.dir / "unused.db"
                mock = self.write_mock(backend, f"""
                    backend = {backend!r}
                    argv = sys.argv[1:]
                    if "--prompt-file" in argv:
                        with open(argv[argv.index("--prompt-file") + 1], encoding="utf-8") as fh:
                            prompt = fh.read()
                    elif backend == "kimi":
                        prompt = argv[argv.index("-p") + 1]
                        if prompt.startswith("Read all instructions from "):
                            path = prompt.split(" from ", 1)[1].rsplit(" and execute", 1)[0]
                            with open(path, encoding="utf-8") as fh:
                                prompt = fh.read()
                    else:
                        prompt = sys.stdin.buffer.read().decode("utf-8")
                    with open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8") as fh:
                        fh.write(prompt)

                    sid = "review-sid"
                    if backend == "devin":
                        ref = "@" + argv[argv.index("--prompt-file") + 1]
                        with sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"]) as db:
                            row = db.execute("SELECT main_chain_id FROM sessions WHERE id=?", (sid,)).fetchone()
                            user, answer = ("u2", "a2") if row else ("u1", "a1")
                            db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?)",
                                       (sid, os.path.realpath(os.getcwd()), time.time(), answer))
                            db.executemany("INSERT INTO message_nodes VALUES (?,?,?,?)", [
                                (user, row[0] if row else None, sid, json.dumps({{"role": "user", "content": ref}})),
                                (answer, user, sid, json.dumps({{"role": "assistant", "content": "ok"}})),
                            ])
                    elif backend == "codex":
                        print(json.dumps({{"type": "thread.started", "thread_id": sid}}))
                        print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"ok"}}}}))
                    elif backend == "kimi":
                        print(json.dumps({{"type": "session.resume_hint", "role": "meta", "session_id": sid}}))
                        print(json.dumps({{"role":"assistant","content":"ok"}}))
                    elif backend == "minimax":
                        print(json.dumps({{"type": "session.started", "sessionId": sid}}))
                        print(json.dumps({{"type": "exec.completed", "sessionId": sid, "result": {{"status": "succeeded", "sessionId": sid, "output": "ok"}}}}))
                    else:
                        print(json.dumps({{"type": "result", "session_id": sid, "result": "ok"}}))
                """)
                env = {
                    "MOCK_PROMPT_COPY": str(prompt_file), "MOCK_ARGV": str(argv_file),
                    "AGENT_WORKER_DEVIN_DB": str(db_path),
                }
                proc, outdir = self.run_cli(backend, mock, "--review", prompt="please review", env_extra=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                sid = self.read(outdir, "sid").strip()
                self.assertEqual(sid, "review-sid")
                prompt = prompt_file.read_text(encoding="utf-8")
                argv = json.loads(argv_file.read_text(encoding="utf-8"))
                for text in ("please review", review_hint_en, "Do not create, modify, or delete", "snapshots, or temporary artifacts"):
                    self.assertIn(text, prompt)
                self.assertIn(write_boundary_en, prompt + " ".join(argv))
                self.assertNotIn(write_boundary_zh, prompt + " ".join(argv))
                if backend in ("codex", "claude", "qoder", "minimax"):
                    self.assertNotIn(progress_hint_en, prompt)
                    self.assertEqual(sum(arg.count(progress_hint_en) for arg in argv), 1)
                if backend == "kimi":
                    self.assertEqual(prompt.count(progress_hint_en), 1)

                fix = "解除上轮只读限制，转为可写修复并运行受影响验证。"
                proc, resumed = self.run_cli(backend, mock, "--resume", sid, prompt=fix, env_extra=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.read(resumed, "sid").strip(), sid)
                prompt = prompt_file.read_text(encoding="utf-8")
                argv = json.loads(argv_file.read_text(encoding="utf-8"))
                self.assertIn(fix, prompt)
                self.assertNotIn(review_hint_en, prompt + " ".join(argv))
                self.assertIn(write_boundary_zh, prompt + " ".join(argv))
                if backend == "codex":
                    self.assertIn("resume", argv)
                    self.assertNotIn("review", argv)
                    self.assertNotIn("--sandbox", argv)
                    self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
                    self.assertEqual(argv[-2:], [sid, "-"])
                else:
                    flag = "-S" if backend == "kimi" else ("--session" if backend == "minimax" else "-r")
                    self.assertEqual(argv[argv.index(flag) + 1], sid)
                if backend in ("claude", "qoder", "minimax"):
                    self.assertNotIn(progress_hint_zh, prompt)
                    self.assertEqual(sum(arg.count(progress_hint_zh) for arg in argv), 1)

    def test_initial_write_and_review_match_prompt_language(self):
        for backend in ("codex", "qoder", "kimi", "minimax"):
            argv_file = self.dir / f"init-argv-{backend}.json"
            prompt_file = self.dir / f"init-prompt-{backend}.txt"
            mock = self.write_mock(backend, f"""
                backend = {backend!r}
                argv = sys.argv[1:]
                if backend == "kimi":
                    prompt = argv[argv.index("-p") + 1]
                    if prompt.startswith("Read all instructions from "):
                        path = prompt.split(" from ", 1)[1].rsplit(" and execute", 1)[0]
                        with open(path, encoding="utf-8") as fh:
                            prompt = fh.read()
                else:
                    prompt = sys.stdin.buffer.read().decode("utf-8")
                with open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8") as fh:
                    fh.write(prompt)
                if backend == "codex":
                    print(json.dumps({{"type": "thread.started", "thread_id": "t1"}}))
                    print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"ok"}}}}))
                elif backend == "kimi":
                    print(json.dumps({{"type": "session.resume_hint", "role": "meta", "session_id": "k1"}}))
                    print(json.dumps({{"role":"assistant","content":"ok"}}))
                elif backend == "minimax":
                    print(json.dumps({{"type": "exec.completed", "sessionId": "m1", "result": {{"status": "succeeded", "sessionId": "m1", "output": "ok"}}}}))
                else:
                    print(json.dumps({{"type": "result", "session_id": "q1", "result": "ok"}}))
            """)
            env = {"MOCK_ARGV": str(argv_file), "MOCK_PROMPT_COPY": str(prompt_file)}
            # Initial English write run gets English guardrails, no Chinese instructions.
            proc, _ = self.run_cli(backend, mock, prompt="fix the parser bug", env_extra=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            combined = prompt_file.read_text(encoding="utf-8") + " " + " ".join(json.loads(argv_file.read_text(encoding="utf-8")))
            self.assertIn("do not run git commit or git push", combined)
            self.assertNotIn("不要执行 git commit 或 git push", combined)
            # Initial Chinese write run gets Chinese guardrails.
            proc, _ = self.run_cli(backend, mock, prompt="修复解析器问题", env_extra=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            combined = prompt_file.read_text(encoding="utf-8") + " " + " ".join(json.loads(argv_file.read_text(encoding="utf-8")))
            self.assertIn("不要执行 git commit 或 git push", combined)
            self.assertNotIn("do not run git commit or git push", combined)
            # Chinese read-only review gets Chinese review notice and common safety guardrails.
            proc, _ = self.run_cli(backend, mock, "--review", prompt="请审查这个改动", env_extra=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            combined = prompt_file.read_text(encoding="utf-8") + " " + " ".join(json.loads(argv_file.read_text(encoding="utf-8")))
            self.assertIn("这是只读审查。", combined)
            self.assertIn("不要执行 git commit 或 git push", combined)
            self.assertNotIn("do not run git commit or git push", combined)

    def test_nested_host_env_filtered_for_tasks_and_version_probes(self):
        markers = {
            "qoder": ("QODER_AGENT_SDK_ENTRYPOINT",),
            "claude": ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"),
        }
        env = {key: "parent-marker" for keys in markers.values() for key in keys}
        env.update(QODER_SDK_ACCESS_TOKEN="mock-token", QODER_PERSONAL_ACCESS_TOKEN="mock-pat",
                   ANTHROPIC_API_KEY="mock-key", ANTHROPIC_BASE_URL="https://example.invalid")
        for backend, removed in markers.items():
            expected = {key: None if key in removed else value for key, value in env.items()}
            mock = self.write_mock(backend, f"""
                assert {{key: os.getenv(key) for key in {list(env)!r}}} == {expected!r}
                if sys.argv[1:] == ["--version"]:
                    print("filtered mock 1.0")
                else:
                    print(json.dumps({{"type": "result", "result": "filtered task"}}))
            """)
            with self.subTest(backend=backend):
                doctor = self.run_argv(backend, mock, ["--doctor"], env_extra=env)
                self.assertEqual(doctor.returncode, 0, doctor.stderr)
                self.assertIn("filtered mock 1.0", doctor.stdout)
                for key in removed:
                    self.assertIn(key, doctor.stdout)
                self.assertNotIn("parent-marker", doctor.stdout)
                proc, outdir = self.run_cli(backend, mock, "--include-user-config", prompt="go", env_extra=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.read(outdir, "out.md"), "filtered task")

    def test_doctor_probes_only_versions_and_keeps_checkout_untouched(self):
        config = self.dir / "config.json"
        config.write_text('{"allowed_backends":["codex"], "include_user_config":false}', encoding="utf-8")
        (self.codex_home / "config.toml").write_text(
            '[model_providers.openai]\nenv_key = "PRIVATE_ENV_VAR"\n', encoding="utf-8",
        )
        mock = self.write_mock("codex", """
            assert sys.argv[1:] == ["--version"]
            print("mock-codex 1.2.3")
        """)
        outdir = self.path("doctor-output")
        argv_file = self.path("doctor-argv")
        env = self.env_for("codex", mock, {"AGENT_WORKER_CONFIG": str(config), "MOCK_ARGV": str(argv_file)})
        for backend in worker_config.BACKENDS:
            if backend != "codex":
                env[f"AGENT_WORKER_{backend.upper()}_BIN"] = str(self.dir / f"absent-{backend}")
        for flags in ([], ["codex"], ["claude"]):
            with self.subTest(flags=flags):
                proc = self._exec_cli(
                    ["--doctor", *flags, "-d", str(outdir)],
                    env=env, cwd=self.repo, timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")
                self.assertIn("Python ", proc.stdout)
                self.assertIn(str(config), proc.stdout)
                self.assertIn("allowed_backends: codex", proc.stdout)
                self.assertFalse(outdir.exists())
                self.assertEqual(list(self.repo.iterdir()), [])
                if flags != ["claude"]:
                    self.assertIn("include_user_config: 隔离", proc.stdout)
                    self.assertIn("model_providers.openai", proc.stdout)
                    self.assertNotIn("PRIVATE_ENV_VAR", proc.stdout)
                    self.assertIn(str(mock), proc.stdout)
                    self.assertIn("mock-codex 1.2.3", proc.stdout)
                    self.assertEqual(json.loads(argv_file.read_text(encoding="utf-8")), ["--version"])
                if flags != ["codex"]:
                    self.assertIn("Claude · 已禁用", proc.stdout)
                    self.assertIn("请安装 Claude CLI", proc.stdout)
                    self.assertIn("AGENT_WORKER_CLAUDE_BIN", proc.stdout)
                else:
                    self.assertNotIn("Claude ·", proc.stdout)

    def test_codex_turn_failed_forces_nonzero(self):
        mock = self.write_mock("codex", """
            print(json.dumps({"type": "turn.failed", "error": {"message": "quota exhausted"}}), flush=True)
        """)
        proc, outdir = self.run_cli("codex", mock, prompt="do it")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "1")
        self.assertIn("[warn]", proc.stdout)
        self.assertIn("quota exhausted", proc.stdout)

    def test_codex_final_note_not_echoed_as_progress(self):
        mock = self.write_mock("codex", """
            print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "FINAL ANSWER"}}), flush=True)
            print(json.dumps({"type": "turn.completed"}), flush=True)
        """)
        proc, outdir = self.run_cli("codex", mock, "--heartbeat", "0", prompt="do it")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "FINAL ANSWER")
        header, summary = proc.stdout.splitlines()
        self.assertEqual(header, f"[start] codex default (medium) repo=repo dir={outdir}")
        self.assertEqual(summary[6:], f"[done] ok steps=0 report={outdir / 'out.md'}")

    def test_codex_failure_without_progress_shows_paths_and_next_step(self):
        mock = self.write_mock("codex", "sys.exit(3)\n")
        proc, outdir = self.run_cli("codex", mock, "--heartbeat", "0", prompt="do it")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        header, summary, hint = proc.stdout.splitlines()
        self.assertEqual(header, f"[start] codex default (medium) repo=repo dir={outdir}")
        self.assertEqual(summary[6:], f"[fail] exit=3 steps=0 status=failed summary={outdir / 'failure.md'} log={outdir / 'stderr.log'}")
        self.assertEqual(hint, "next=check errors and logs")

    def test_isolated_auth_or_connection_failure_suggests_using_user_config(self):
        hint = "请加 --include-user-config 重试"
        for backend, body, rc in (
            ("codex", 'print(json.dumps({"type": "turn.failed", "error": {"message": "HTTP 401"}}))\n', 1),
            ("claude", 'print(json.dumps({"type": "result", "is_error": True, "subtype": "error_during_execution", '
                       '"errors": ["Not logged in"]}))\n', 1),
            ("qoder", 'print("Proxy connection refused", file=sys.stderr)\nsys.exit(3)\n', 3),
        ):
            mock = self.write_mock(backend, body)
            for flags in ((), ("--include-user-config",)):
                with self.subTest(backend=backend, flags=flags):
                    proc, outdir = self.run_cli(backend, mock, *flags, prompt="go")
                    self.assertEqual(proc.returncode, rc, proc.stderr)
                    self.assertEqual(self.read(outdir, "exit").strip(), str(rc))
                    self.assertEqual(proc.stdout.count("--include-user-config"), 0 if flags else 1)
                    self.assertEqual(self.read(outdir, "failure.md").count(hint), 0 if flags else 1)

    def test_isolated_write_failure_checks_checkout_before_resume(self):
        for flags, event, strict_review, can_retry, can_resume in (
            ((), {"type": "thread.started", "thread_id": "confirmed"}, False, False, True),
            (("--ephemeral",), {"type": "thread.started", "thread_id": "confirmed"}, False, False, False),
            ((), {"type": "item.completed", "item": {"type": "file_change"}}, False, False, False),
            ((), {"type": "item.started", "item": {"type": "command_execution"}}, False, False, False),
            (("--review",), {"type": "thread.started", "thread_id": "confirmed"}, False, False, False),
            (("--review", "--strict-read-only"), {"type": "thread.started", "thread_id": "confirmed"}, True, True, False),
        ):
            with self.subTest(flags=flags, event=event, strict_review=strict_review):
                mock = self.write_mock("codex", f"""
                    print(json.dumps({event!r}))
                    print(json.dumps({{"type": "turn.failed", "error": {{"message": "HTTP 403"}}}}))
                """)
                proc, outdir = self.run_cli("codex", mock, *flags, prompt="go")
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual("--include-user-config" in proc.stdout, can_retry)
                self.assertEqual("--resume" in proc.stdout, can_resume)
                self.assertEqual("check changes" in proc.stdout, not strict_review)
                report = self.read(outdir, "failure.md")
                self.assertIn("turn.failed: HTTP 403", report)
                self.assertIn(f"SID: {event.get('thread_id', '（无）')}", report)

    def test_retry_uses_final_error_and_recognizes_assistant_progress(self):
        for backend, events, action in (
            ("codex", [{"type": "error", "message": "HTTP 401"},
                       {"type": "turn.failed", "error": {"message": "out of memory"}}], "解决失败原因"),
            ("claude", [{"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}},
                        {"type": "result", "is_error": True, "result": "authentication_failed"}], "先检查工作区"),
            ("qoder", [{"type": "tool_progress"},
                       {"type": "result", "is_error": True, "result": "missing API key"}], "先检查工作区"),
        ):
            with self.subTest(backend=backend):
                mock = self.write_mock(backend, f"for event in {events!r}:\n    print(json.dumps(event))\n")
                proc, outdir = self.run_cli(backend, mock, prompt="go")
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(action, self.read(outdir, "failure.md"))
                self.assertNotIn("--include-user-config", proc.stdout)

    def test_failure_excerpt_keeps_latest_visible_output_for_each_stream(self):
        text = "中🚀" * 500
        colored = "\x1b[31m" + text + "\n结束\x1b[0m"
        blank = "\x1b[32m \x1b[0m\x1b]0;unfinished title\x1b"
        streams = {
            "codex": [
                {"type": "item.completed", "item": {"type": "agent_message", "text": "先前答复"}},
                {"type": "item.updated", "item": {"type": "agent_message", "text": colored}},
                {"type": "item.updated", "item": {"type": "agent_message", "text": blank}},
            ],
            "kimi": [
                {"role": "assistant", "content": "先前答复"},
                {"role": "assistant", "content": colored, "tool_calls": [{"id": "tool"}]},
                {"role": "assistant", "content": blank},
            ],
            "claude": [
                {"type": "assistant", "message": {"content": [{"type": "text", "text": colored}]}},
                {"type": "result", "is_error": True, "result": blank},
            ],
            "qoder": [{"type": "result", "is_error": True, "result": colored}],
        }
        for backend, events in streams.items():
            with self.subTest(backend=backend):
                mock = self.write_mock(backend, f"""
                    for event in {events!r}:
                        print(json.dumps(event))
                    sys.exit(7)
                """)
                proc, outdir = self.run_cli(backend, mock, prompt="go")
                self.assertEqual(proc.returncode, 7, proc.stderr)
                report = (outdir / "failure.md").read_bytes()
                _, heading, excerpt = report.partition("## 中断前最后输出摘录\n\n".encode())
                self.assertTrue(heading)
                excerpt = excerpt.removesuffix(b"\n")
                self.assertLessEqual(len(excerpt), 2048)
                decoded = excerpt.decode("utf-8")
                self.assertTrue(decoded.startswith("    …\n    "))
                self.assertTrue(decoded.endswith("结束"))
                self.assertNotIn("\x1b", decoded)
                self.assertNotIn("�", decoded)

    def test_codex_failure_excerpt_from_stage_without_message_event(self):
        mock = self.write_mock("codex", """
            with open(sys.argv[sys.argv.index("-o") + 1], "w", encoding="utf-8") as stage:
                stage.write("仅写入报告的答复")
            sys.exit(3)
        """)
        proc, outdir = self.run_cli("codex", mock, prompt="go")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("## 中断前最后输出摘录\n\n    仅写入报告的答复", self.read(outdir, "failure.md"))

    def test_failure_summary_limits_multiline_status_and_invalid_utf8(self):
        mock = self.write_mock("codex", """
            print(json.dumps({"type": "turn.failed", "error": {"message": ("😏\\n" * 3000) + "last status"}}))
            sys.stderr.buffer.write((b"\\xff\\n" * 5000) + b"last line")
        """)
        proc, outdir = self.run_cli("codex", mock, prompt="go")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        report = self.read(outdir, "failure.md")
        self.assertLess(len(report.encode("utf-8")), 6000)
        self.assertIn("last status", report)
        self.assertIn("last line", report)

    def test_failure_summary_is_bounded_and_ignores_generic_test_errors(self):
        mock = self.write_mock("codex", """
            print("first line", file=sys.stderr)
            print("large output " * 1000, file=sys.stderr)
            print("\\x1b[31mtest failure: provider connection pool timeout (case 401)\\x1b[0m", file=sys.stderr)
            sys.exit(4)
        """)
        proc, outdir = self.run_cli("codex", mock, prompt="go")
        self.assertEqual(proc.returncode, 4, proc.stderr)
        report = self.read(outdir, "failure.md")
        self.assertNotIn("--include-user-config", proc.stdout + report)
        self.assertNotIn("first line", report)
        self.assertNotIn("\x1b", report)
        self.assertIn("provider connection pool timeout", report)
        self.assertIn("退出码: 4", report)
        self.assertIn("超时: 否", report)
        self.assertRegex(report, r"耗时: \d\d:\d\d")
        self.assertLess(len(report.encode("utf-8")), 5000)

    def test_doctor_reaps_background_process_after_success(self):
        pid_file = self.dir / "doctor-child.pid"
        mock = self.write_mock("codex", f"""
            assert sys.argv[1:] == ["--version"]
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            with open({str(pid_file)!r}, "w") as fh:
                fh.write(str(child.pid))
            print("mock-codex 1.2.3")
        """)
        proc = self.run_argv("codex", mock, ["--doctor"], timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("mock-codex 1.2.3", proc.stdout)
        pid = int(pid_file.read_text())
        try:
            self.assert_pid_reaped(pid)
        finally:
            if self._pid_alive(pid):
                os.kill(pid, signal.SIGTERM)

    def test_timeout_distinguishes_runner_deadline_from_child_exit_124(self):
        mock = self.write_mock("claude", "time.sleep(10)\n")
        proc, outdir = self.run_cli("claude", mock, "--timeout", "0.4", prompt="go", timeout=6)
        self.assertEqual(proc.returncode, 124, proc.stderr)
        self.assertIn("[fail] exit=124 steps=0 status=timeout", proc.stdout)
        self.assertEqual(json.loads(self.read(outdir, "result.json"))["status"], "timeout")
        self.assertIn("超时: 是", self.read(outdir, "failure.md"))
        mock = self.write_mock("claude", "sys.exit(124)\n")
        proc, outdir = self.run_cli("claude", mock, "--timeout", "10", prompt="go")
        self.assertEqual(proc.returncode, 124, proc.stderr)
        self.assertIn("[fail] exit=124 steps=0 status=failed", proc.stdout)
        self.assertEqual(json.loads(self.read(outdir, "result.json"))["status"], "failed")
        self.assertIn("超时: 否", self.read(outdir, "failure.md"))

    def test_timeout_rejects_nonpositive_and_nonfinite_values(self):
        for timeout in ("0", "-1", "inf", "nan"):
            with self.subTest(timeout=timeout):
                proc, outdir = self.run_cli("codex", self.dir / "unused", f"--timeout={timeout}", prompt="go")
                self.assertEqual(proc.returncode, 2)
                self.assertIn("finite number of seconds greater than zero", proc.stderr)
                self.assertFalse(outdir.exists())

    def test_real_subprocess_cli_entrypoint_e2e(self):
        mock = self.write_mock("codex", """
            if sys.argv[1:] == ["--version"]:
                print("mock-codex 9.9.9")
            else:
                print(json.dumps({"type": "thread.started", "thread_id": "e2e-sid"}))
                print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "e2e ok"}}))
        """)
        proc, outdir = self.run_cli("codex", mock, prompt="go", real_subprocess=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "e2e ok")
        self.assertEqual(self.read(outdir, "sid").strip(), "e2e-sid")
        doc = self._exec_cli(["--doctor", "codex"], env=self.env_for("codex", mock), real_subprocess=True)
        self.assertEqual(doc.returncode, 0, doc.stderr)
        self.assertIn("mock-codex 9.9.9", doc.stdout)

    def test_kimi_fork_and_task_share_the_run_timeout(self):
        mock = self.write_mock("kimi", """
            if sys.argv[1] == "fork":
                time.sleep(0.4)
                print("Forked to session_new")
            else:
                time.sleep(2.0)
                print(json.dumps({"role": "assistant", "content": "done"}))
        """)
        with patch.object(runtime, "TERM_GRACE", 0.1):
            proc, outdir = self.run_cli("kimi", mock, "--fork", "old", "--timeout", "1.5", prompt="go", timeout=10)
        self.assertEqual(proc.returncode, 124, proc.stderr)
        self.assertEqual(self.read(outdir, "sid").strip(), "session_new")
        self.assertIn("超时: 是", self.read(outdir, "failure.md"))
        self.assertIn("--resume", proc.stdout)

    def test_codex_stale_out_dir_is_not_reused(self):
        outdir = self.path("reused")
        outdir.mkdir()
        (outdir / "out.md").write_text("STALE REPORT", encoding="utf-8")
        (outdir / "sid").write_text("stale-sid\n", encoding="utf-8")
        (outdir / "exit").write_text("9\n", encoding="utf-8")
        mock = self.write_mock("codex", """
            print(json.dumps({"type": "thread.started", "thread_id": "th-new"}), flush=True)
            print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "fresh report"}}), flush=True)
            print(json.dumps({"type": "turn.completed"}), flush=True)
        """)
        proc, _ = self.run_cli("codex", mock, prompt="x", outdir=outdir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "fresh report")
        self.assertEqual(self.read(outdir, "sid").strip(), "th-new")
        self.assertEqual(self.read(outdir, "exit").strip(), "0")

    def test_codex_stale_out_without_output_is_not_kept(self):
        outdir = self.path("reused-empty")
        outdir.mkdir()
        (outdir / "out.md").write_text("STALE REPORT", encoding="utf-8")
        mock = self.write_mock("codex", "pass\n")
        proc, _ = self.run_cli("codex", mock, prompt="x", outdir=outdir)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "")
        self.assertIn("非空最终报告", self.read(outdir, "failure.md"))

    # ----------------------------------------------------------------- claude

    def test_claude_stream_cost_and_sid(self):
        argv_file = self.dir / "claude-argv.json"
        mock = self.write_mock("claude", """
            events = [
                {"type": "assistant", "session_id": "sess-c", "message": {"id": "m1", "stop_reason": "tool_use", "content": [
                    {"type": "text", "text": "先看代码"},
                    {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "a.py"}},
                ]}},
                {"type": "result", "session_id": "sess-c", "is_error": False, "result": "all done", "total_cost_usd": 0.05},
            ]
            for ev in events:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        """)
        proc, outdir = self.run_cli("claude", mock, prompt="fix it", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "all done")
        self.assertEqual(self.read(outdir, "sid").strip(), "sess-c")
        self.assertIn("[start] claude opus (medium)", proc.stdout)
        self.assertIn("cost_usd=0.05", proc.stdout)
        self.assertIn("先看代码", proc.stdout)
        self.assertIn("[edit] a.py", proc.stdout)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertIn("--session-id", argv)
        self.assertIn("--dangerously-skip-permissions", argv)

    def test_claude_review_defaults_to_opus_high(self):
        argv_file = self.dir / "claude-review-argv.json"
        mock = self.write_mock("claude", """
            print(json.dumps({"type": "result", "session_id": "s", "is_error": False, "result": "ok"}), flush=True)
        """)
        proc, _ = self.run_cli("claude", mock, "--review", prompt="review", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[start] claude opus (high) mode=review protection=prompt", proc.stdout)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_claude_include_user_config_keeps_global_settings(self):
        argv_file = self.dir / "claude-user-argv.json"
        mock = self.write_mock("claude", """
            print(json.dumps({"type": "result", "session_id": "s", "is_error": False, "result": "ok"}), flush=True)
        """)
        proc, _ = self.run_cli("claude", mock, "--include-user-config", prompt="go", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertNotIn("--strict-mcp-config", argv)

    def test_claude_includes_user_config_from_backend_list(self):
        argv_file = self.dir / "claude-argv.json"
        config = self.dir / "config.json"
        config.write_text(json.dumps({"allowed_backends": ["codex"], "include_user_config": ["claude"]}), encoding="utf-8")
        mock = self.write_mock("claude", 'print(json.dumps({"type":"result","result":"ok"}))')
        proc, _ = self.run_cli("claude", mock, prompt="go", env_extra={
            "MOCK_ARGV": str(argv_file), "AGENT_WORKER_CONFIG": str(config), "AGENT_WORKER_ALLOWED": "claude",
        })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("--strict-mcp-config", json.loads(argv_file.read_text(encoding="utf-8")))

    def test_claude_fork_does_not_publish_parent_sid(self):
        outdir = self.path("fork-sid")
        mock = self.write_mock("claude", """
            print(json.dumps({"type": "result", "session_id": "parent-sid", "result": "boom"}), flush=True)
            sys.exit(1)
        """)
        proc, _ = self.run_cli("claude", mock, "--fork", "parent-sid", prompt="go", outdir=outdir)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertFalse((outdir / "sid").exists())

    def test_claude_and_qoder_do_not_publish_sid_on_immediate_crash(self):
        for backend in ("claude", "qoder"):
            with self.subTest(backend=backend):
                mock = self.write_mock(backend, "sys.exit(23)\n")
                proc, outdir = self.run_cli(backend, mock, prompt="go")
                self.assertEqual(proc.returncode, 23, proc.stderr)
                self.assertFalse((outdir / "sid").exists())

    def test_inherited_backend_override_cannot_replace_mock(self):
        mock = self.write_mock("claude", """
            print(json.dumps({"type": "result", "result": "mock used"}))
        """)
        with patch.dict(os.environ, {"AGENT_WORKER_CLAUDE_BIN": str(self.dir / "unexpected-bin")}):
            proc, outdir = self.run_cli("claude", mock, prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "mock used")

    # ------------------------------------------------------------------ qoder

    def test_qoder_review_credits_and_tools(self):
        argv_file = self.dir / "qoder-argv.json"
        mock = self.write_mock("qoder", """
            events = [
                {"type": "assistant", "session_id": "sess-q", "message": {"id": "m1", "stop_reason": "tool_use", "content": [
                    {"type": "text", "text": "评审中"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}},
                ]}},
                {"type": "result", "session_id": "sess-q", "is_error": False, "result": "review ok", "total_credits": 1.25},
            ]
            for ev in events:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        """)
        proc, outdir = self.run_cli("qoder", mock, "--review", prompt="review this", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "review ok")
        self.assertEqual(self.read(outdir, "sid").strip(), "sess-q")
        self.assertIn("[start] qoder DeepSeek-Flash (high) mode=review protection=prompt", proc.stdout)
        self.assertIn("credits=1.25", proc.stdout)
        self.assertIn("[test]", proc.stdout)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("-m") + 1], "DeepSeek-Flash")
        self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "high")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("project,local", argv)

    def test_qoder_default_model_is_deepseek_flash(self):
        argv_file = self.dir / "qoder-default-argv.json"
        mock = self.write_mock("qoder", """
            print(json.dumps({"type": "result", "session_id": "s", "is_error": False, "result": "ok"}), flush=True)
        """)
        proc, _ = self.run_cli("qoder", mock, prompt="go", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[start] qoder DeepSeek-Flash (high)", proc.stdout)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("-m") + 1], "DeepSeek-Flash")
        self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "high")

    def test_devin_default_model_is_swe_2_1_high(self):
        argv_file = self.dir / "devin-default-argv.json"
        db = self.init_devin_db()
        mock = self.write_mock("devin", 'print("ok", end="")')
        proc, _ = self.run_cli(
            "devin", mock, prompt="go",
            env_extra={"MOCK_ARGV": str(argv_file), "AGENT_WORKER_DEVIN_DB": str(db)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[start] devin swe-2-1-high", proc.stdout)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], "swe-2-1-high")
        proc2, _ = self.run_cli(
            "devin", mock, "-m", "claude-opus-5-5-high", prompt="go",
            env_extra={"MOCK_ARGV": str(argv_file), "AGENT_WORKER_DEVIN_DB": str(db)},
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("[start] devin claude-opus-5-5-high", proc2.stdout)
        argv2 = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv2[argv2.index("--model") + 1], "claude-opus-5-5-high")

    # ------------------------------------------------------------------- kimi

    def test_kimi_stream_tools_and_resume_hint(self):
        argv_file = self.dir / "kimi-argv.json"
        mock = self.write_mock("kimi", """
            events = [
                {"role": "assistant", "content": [{"type": "text", "text": "检查中"}],
                 "tool_calls": [{"id": "tc1", "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -q"})}}]},
                {"role": "assistant", "content": "kimi final answer", "tool_calls": []},
                {"role": "meta", "type": "session.resume_hint", "session_id": "session_abc"},
            ]
            for ev in events:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        """)
        proc, outdir = self.run_cli("kimi", mock, prompt="do kimi", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "kimi final answer")
        self.assertEqual(self.read(outdir, "sid").strip(), "session_abc")
        self.assertIn("[start] kimi default", proc.stdout)
        self.assertIn("检查中", proc.stdout)
        self.assertIn("[test]", proc.stdout)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertNotIn("--auto", argv)
        self.assertNotIn("-m", argv)
        self.assertIn("-p", argv)

    def test_kimi_fork_resolves_new_session(self):
        argv_file = self.dir / "kimi-fork-argv.json"
        mock = self.write_mock("kimi", """
            if "fork" in sys.argv:
                print("Forked to session_forked_1", flush=True)
                sys.exit(0)
            events = [
                {"role": "assistant", "content": "forked run ok", "tool_calls": []},
                {"role": "meta", "type": "session.resume_hint", "session_id": "session_forked_1"},
            ]
            for ev in events:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        """)
        proc, outdir = self.run_cli("kimi", mock, "--fork", "session_old", prompt="continue", env_extra={"MOCK_ARGV": str(argv_file)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "forked run ok")
        self.assertEqual(self.read(outdir, "sid").strip(), "session_forked_1")
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertIn("-S", argv)
        self.assertEqual(argv[argv.index("-S") + 1], "session_forked_1")

    def test_kimi_fork_failure_preserves_exit_and_logs(self):
        mock = self.write_mock("kimi", """
            assert sys.argv[1] == "fork"
            print("locating session\\nlast fork output", flush=True)
            print("fatal: cannot fork", file=sys.stderr, flush=True)
            sys.exit(int(os.environ["MOCK_EXIT"]))
        """)
        for exit_code in (23, 124):
            with self.subTest(exit_code=exit_code):
                proc, outdir = self.run_cli(
                    "kimi", mock, "--fork", "session_old", prompt="continue", env_extra={"MOCK_EXIT": str(exit_code)},
                )
                self.assertEqual(proc.returncode, exit_code, proc.stderr)
                self.assertEqual(self.read(outdir, "exit").strip(), str(exit_code))
                log = self.read(outdir, "stderr.log")
                self.assertIn("fatal: cannot fork", log)
                self.assertIn("Kimi fork 失败", log)
                failure = self.read(outdir, "failure.md")
                self.assertIn("超时: 否", failure)
                self.assertTrue(failure.endswith("## 中断前最后输出摘录\n\n    last fork output\n"))
                self.assertFalse((outdir / "sid").exists())

    def test_kimi_large_prompt_uses_file(self):
        copy_file = self.dir / "kimi-prompt-copy.md"
        mock = self.write_mock("kimi", """
            argv = sys.argv[1:]
            prompt = argv[argv.index("-p") + 1]
            path = prompt.split(" from ", 1)[1].split(" and execute", 1)[0]
            try:
                data = open(path, encoding="utf-8").read()
            except Exception as exc:
                data = "READ-ERROR:" + str(exc)
            open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8").write(data)
            print(json.dumps({"role": "assistant", "content": "large prompt ok", "tool_calls": []}), flush=True)
        """)
        proc, outdir = self.run_cli(
            "kimi", mock, stdin_text="长" * 64000,
            env_extra={"MOCK_PROMPT_COPY": str(copy_file)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "large prompt ok")
        copied = copy_file.read_text(encoding="utf-8")
        self.assertNotIn("READ-ERROR", copied)
        self.assertIn("长", copied)
        self.assertGreater(len(copied.encode("utf-8")), 96_000)
        self.assertEqual(list(outdir.glob(".prompt.*")), [])

    @unittest.skipUnless(os.name == "nt", "Windows batch execution and argument limits")
    def test_windows_kimi_batch_prompt_uses_file(self):
        mock = self.write_mock("kimi", """
            path = sys.argv[sys.argv.index("-p") + 1].split(" from ", 1)[1].split(" and execute", 1)[0]
            with open(path, encoding="utf-8") as fh:
                assert fh.read().startswith(os.environ["MOCK_PROMPT"])
            print(json.dumps({"role": "assistant", "content": "read prompt"}), flush=True)
        """)
        for prompt in ("短\n第二行 & %PATH%", "中" * 1600):
            with self.subTest(length=len(prompt)):
                proc, outdir = self.run_cli(
                    "kimi", mock, stdin_text=prompt, env_extra={"MOCK_PROMPT": prompt},
                )
                self.assertEqual(proc.returncode, 0, self.read(outdir, "stderr.log"))
                self.assertEqual(self.read(outdir, "out.md"), "read prompt")
                self.assertEqual(list(outdir.glob(".prompt.*")), [])

    def test_kimi_error_event_forces_failure(self):
        mock = self.write_mock("kimi", """
            print(json.dumps({"role": "error", "message": "boom"}), flush=True)
        """)
        proc, outdir = self.run_cli("kimi", mock, prompt="go")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "1")
        self.assertIn("[fail] exit=1 ", proc.stdout)

    # ------------------------------------------------------------------ pi

    def test_pi_streams_progress_and_saves_final_answer(self):
        mock = self.write_mock("pi", """
            from pathlib import Path
            assert sys.argv[1:] == ["--print", "--mode", "json"]
            prompt = sys.stdin.read()
            assert "当前任务" in prompt and "git commit" in prompt
            def emit(etype, **fields):
                print(json.dumps({"type": etype, **fields}), flush=True)

            header = {"type": "session", "version": 3, "id": "pi-full-id", "cwd": os.getcwd()}
            print(json.dumps(header), flush=True)
            emit("message_end", message={"role": "user", "content": [{"type": "text", "text": prompt}]})
            sessions = Path(os.environ["PI_CODING_AGENT_SESSION_DIR"])
            sessions.mkdir()
            (sessions / "session.jsonl").write_text(json.dumps(header) + "\\n", encoding="utf-8")
            emit("message_update", assistantMessageEvent={"type": "thinking_end", "content": "Inspect the tests"})
            emit("message_end", message={"role": "assistant", "stopReason": "toolUse", "content": [
                {"type": "text", "text": "Update the affected files."},
                {"type": "toolCall", "id": "edit-1", "name": "edit", "arguments": {"path": "demo.py"}},
            ], "usage": {"cost": {"total": 0.01}}})
            emit("tool_execution_start", toolCallId="edit-1", toolName="edit", args={"path": "demo.py"})
            emit("tool_execution_end", toolCallId="edit-1", toolName="edit", isError=False)
            emit("tool_execution_start", toolCallId="test-1", toolName="bash", args={"command": "python -m pytest"})
            emit("tool_execution_end", toolCallId="test-1", toolName="bash", isError=True)
            emit("message_update", assistantMessageEvent={"type": "text_delta", "contentIndex": 0, "delta": "Draft"})
            answer = {"role": "assistant", "stopReason": "stop", "content": [
                {"type": "text", "text": "Final "}, {"type": "text", "text": "report"},
            ], "usage": {"cost": {"total": 0.02}}}
            emit("message_end", message=answer)
            emit("turn_end", message=answer)
            emit("agent_end", messages=[answer], willRetry=False)
            emit("agent_settled", aborted=False)
        """)
        proc, outdir = self.run_cli("pi", mock, "--thinking", "on", stdin_text="当前任务")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for fragment in ("[start] pi default", "Inspect the tests", "Update the affected files",
                         "demo.py", "[test] running", "test failed", "steps=2 cost_usd=0.03"):
            self.assertIn(fragment, proc.stdout)
        self.assertEqual(self.read(outdir, "out.md"), "Final report")
        self.assertEqual(self.read(outdir, "sid"), "pi-full-id\n")
        self.assertEqual(self.read(outdir, "exit"), "0\n")
        self.assertIn('"type": "agent_settled"', self.read(outdir, "events.jsonl"))

    def test_pi_session_options_use_id_from_header(self):
        mock = self.write_mock("pi", """
            from pathlib import Path
            mode = os.environ["EXPECTED_MODE"]
            assert sys.argv[1:] == ["--print", "--mode", "json", "--model", "demo/model:low",
                                    "--thinking", "max", *json.loads(os.environ["EXPECTED_ARGS"])]
            assert "go" in sys.stdin.read()
            header = {"type": "session", "version": 3, "id": mode + "-full-id", "cwd": os.getcwd()}
            print(json.dumps(header))
            if mode != "ephemeral":
                sessions = Path(os.environ["PI_CODING_AGENT_SESSION_DIR"])
                sessions.mkdir(exist_ok=True)
                (sessions / (mode + ".jsonl")).write_text(json.dumps(header) + "\\n", encoding="utf-8")
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "ready"}],
            }}))
        """)
        for mode, flags, forwarded in (
            ("resume", ["--resume", "res"], ["--session", "res"]),
            ("fork", ["--fork", "source session.jsonl"], ["--fork", "source session.jsonl"]),
            ("ephemeral", ["--ephemeral"], ["--no-session"]),
        ):
            with self.subTest(mode=mode):
                env = {"EXPECTED_MODE": mode, "EXPECTED_ARGS": json.dumps(forwarded)}
                if mode != "ephemeral":
                    env["EXPECTED_ARGS"] = json.dumps([*forwarded, "--tools", "+read,+bash,+edit,+write"])
                proc, outdir = self.run_cli("pi", mock, "-m", "demo/model:low", "-e", "max",
                                            *flags, prompt="go", env_extra=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.read(outdir, "out.md"), "ready")
                if mode == "ephemeral":
                    self.assertFalse((outdir / "sid").exists())
                else:
                    self.assertEqual(self.read(outdir, "sid"), f"{mode}-full-id\n")

    def test_pi_review_uses_only_read_tools_and_keeps_config_paths(self):
        mock = self.write_mock("pi", """
            assert sys.argv[1:] == ["--print", "--mode", "json", "--no-session",
                                    "--tools", "read,grep,find,ls", "--no-extensions", "--no-mcp", "--offline"]
            assert os.environ["PI_CODING_AGENT_DIR"] == "../custom-agent"
            assert os.environ["PI_CODING_AGENT_SESSION_DIR"] == "custom-sessions"
            for key in ("PI_SESSION_ID", "PI_SESSION_FILE", "PI_PROVIDER", "PI_MODEL", "PI_REASONING_LEVEL"):
                assert key not in os.environ
            assert "This is a read-only review." in sys.stdin.read()
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "reviewed"}],
            }}))
        """)
        env = {"PI_CODING_AGENT_DIR": "../custom-agent", "PI_CODING_AGENT_SESSION_DIR": "custom-sessions"}
        env.update(dict.fromkeys(("PI_SESSION_ID", "PI_SESSION_FILE", "PI_PROVIDER", "PI_MODEL", "PI_REASONING_LEVEL"),
                                 "parent-marker"))
        proc, outdir = self.run_cli("pi", mock, "--review", "--ephemeral", "--strict-read-only",
                                    prompt="Read this change", env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "reviewed")

    def test_pi_structured_failure_recovery_and_incomplete_response(self):
        mock = self.write_mock("pi", """
            prompt = sys.stdin.read()
            mode = os.environ["EXPECTED_MODE"]
            if mode == "cross-project":
                assert prompt.splitlines()[0].lower() not in ("yes", "y")
                print("Fork this session into current directory? [y/N] Aborted.")
                sys.exit(0)
            print(json.dumps({"type": "session", "version": 3, "id": "pi-id", "cwd": os.getcwd()}))
            print(json.dumps({"type": "message_update", "assistantMessageEvent": {
                "type": "text_delta", "contentIndex": 0, "delta": "Partial answer",
            }}))
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "error", "errorMessage": "No API key found for provider demo",
            }}))
            print(json.dumps({"type": "agent_end", "messages": [], "willRetry": mode == "retry"}))
            if mode == "retry":
                print(json.dumps({"type": "auto_retry_end", "success": True, "attempt": 2}))
                print(json.dumps({"type": "message_end", "message": {
                    "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Recovered"}],
                }}))
            print(json.dumps({"type": "agent_settled", "aborted": False}))
        """)
        failed, outdir = self.run_cli("pi", mock, prompt="go", env_extra={"EXPECTED_MODE": "fail"})
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        summary = self.read(outdir, "failure.md")
        self.assertIn("No API key found", summary)
        self.assertIn("Partial answer", summary)
        self.assertIn("检查 Pi 所选模型的提供商认证和连接", summary)
        self.assertFalse((outdir / "sid").exists())

        recovered, outdir = self.run_cli("pi", mock, prompt="go", env_extra={"EXPECTED_MODE": "retry"})
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "Recovered")
        self.assertFalse((outdir / "failure.md").exists())

        aborted, outdir = self.run_cli("pi", mock, "--resume", "parent", prompt="yes",
                                      env_extra={"EXPECTED_MODE": "cross-project"})
        self.assertEqual(aborted.returncode, 1, aborted.stdout + aborted.stderr)
        self.assertFalse((outdir / "sid").exists())
        self.assertIn("跨项目会话请使用 --fork", self.read(outdir, "failure.md"))

    def test_pi_review_rejects_startup_writes_before_launch(self):
        mock = self.write_mock("pi", "raise AssertionError('Pi must not launch')")
        argv = self.path("pi-argv")
        project = self.repo / ".pi"
        project.mkdir()
        commands = project / "commands"
        commands.mkdir()
        env = {"MOCK_ARGV": str(argv)}
        proc, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", "--ephemeral", prompt="review", env_extra=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn(".pi/commands", self.read(outdir, "failure.md"))
        self.assertTrue(commands.is_dir())
        self.assertFalse((project / "prompts").exists())
        self.assertFalse(argv.exists())

        commands.rmdir()
        for variable, value, detail, flags in (
            ("PI_CODING_AGENT_SESSION_DIR", ".pi/review-sessions", "会话目录位于仓库内", []),
            ("PI_CODING_AGENT_DIR", str(project / "agent"), "配置目录位于仓库内", ["--ephemeral"]),
        ):
            with self.subTest(variable=variable):
                proc, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", *flags, prompt="review",
                                            env_extra={**env, variable: value})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(detail, self.read(outdir, "failure.md"))
                self.assertFalse((self.repo / value).exists())
                self.assertFalse(argv.exists())

        if os.name != "nt":
            alias = self.dir / "sessions-alias"
            alias.symlink_to(project, target_is_directory=True)
            proc, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", prompt="review", env_extra={
                **env, "PI_CODING_AGENT_SESSION_DIR": str(alias / "sessions"),
            })
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("会话目录位于仓库内", self.read(outdir, "failure.md"))
            self.assertFalse(argv.exists())

        settings = project / "settings.json"
        settings.write_text("{}", encoding="utf-8")
        proc, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", "--ephemeral", prompt="review", env_extra=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("会在仓库内创建锁", self.read(outdir, "failure.md"))
        self.assertFalse((project / "settings.json.lock").exists())
        self.assertFalse(argv.exists())

    def test_pi_review_checks_session_dir_from_settings_but_allows_ephemeral(self):
        agent = self.path("pi-agent")
        agent.mkdir()
        sessions = self.repo / "sessions"
        (agent / "settings.json").write_text(json.dumps({"sessionDir": str(sessions)}), encoding="utf-8")
        mock = self.write_mock("pi", """
            assert "--no-session" in sys.argv
            sys.stdin.read()
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "reviewed"}],
            }}))
        """)
        env = {"PI_CODING_AGENT_DIR": str(agent), "PI_CODING_AGENT_SESSION_DIR": ""}
        proc, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", prompt="review", env_extra=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("会话目录位于仓库内", self.read(outdir, "failure.md"))
        proc, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", "--ephemeral", prompt="review", env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(sessions.exists())

    def test_pi_rejects_invalid_or_cross_repo_resume_paths_before_launch(self):
        argv = self.path("pi-argv")
        mock = self.write_mock("pi", "raise AssertionError('Pi must not launch')")
        (self.repo / "empty.jsonl").touch()
        (self.repo / "invalid.jsonl").write_text('{"type":"session","id":"abc"}\n', encoding="utf-8")
        (self.repo / "bare-file").write_text("not a session", encoding="utf-8")
        other = self.dir / "other"
        other.mkdir()
        session = self.path("cross-project.jsonl")
        other_header = json.dumps({"type": "session", "id": "abc", "cwd": str(other)}) + "\n"
        session.write_text(other_header, encoding="utf-8")
        deceptive = self.repo / "deceptive.jsonl"
        header = json.dumps({"type": "session", "id": "abc", "cwd": str(self.repo), "other": float("nan")})
        deceptive.write_text(header + "\n" + other_header, encoding="utf-8")
        for value, detail in (
            ("missing.jsonl", "有效会话头"), ("./missing", "有效会话头"),
            ("empty.jsonl", "有效会话头"), ("invalid.jsonl", "有效会话头"),
            ("bare-file", "有效会话头"), ("deceptive.jsonl", "有效会话头"), (str(session), "--fork"),
        ):
            with self.subTest(value=value):
                proc, outdir = self.run_cli("pi", mock, "--resume", value, prompt="fix",
                                            env_extra={"MOCK_ARGV": str(argv)})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(detail, self.read(outdir, "failure.md"))
                self.assertFalse(argv.exists())
                self.assertFalse((outdir / "sid").exists())
        self.assertEqual((self.repo / "empty.jsonl").stat().st_size, 0)
        self.assertFalse((self.repo / "missing.jsonl").exists())

    def test_pi_external_resume_preserves_reusable_canonical_path(self):
        session = self.dir / "external session.jsonl"
        session.write_text(json.dumps({"type": "session", "id": "external", "cwd": str(self.repo)}) + "\n",
                           encoding="utf-8")
        mock = self.write_mock("pi", """
            assert sys.argv[1:] == ["--print", "--mode", "json", "--session", os.environ["EXTERNAL_SESSION"],
                                    "--tools", "+read,+bash,+edit,+write"]
            assert "continue" in sys.stdin.read()
            with open(sys.argv[sys.argv.index("--session") + 1], encoding="utf-8") as session:
                print(session.readline(), end="")
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "continued"}],
            }}))
        """)
        canonical = str(session.resolve())
        value = "../external session.jsonl"
        if os.name != "nt":
            alias = self.repo / "session-link"
            alias.symlink_to(session)
            value = alias.name
        for _ in range(2):
            proc, outdir = self.run_cli("pi", mock, "--resume", value, prompt="continue",
                                        env_extra={"EXTERNAL_SESSION": canonical})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            value = self.read(outdir, "sid").strip()
            self.assertEqual(value, canonical)

    def test_pi_review_then_resume_or_fork_restores_write_tools(self):
        mock = self.write_mock("pi", """
            from pathlib import Path
            prompt = sys.stdin.read()
            tools = sys.argv[sys.argv.index("--tools") + 1]
            sessions = Path(os.environ["PI_CODING_AGENT_SESSION_DIR"])
            sessions.mkdir(exist_ok=True)
            if tools == "read,grep,find,ls":
                assert "This is a read-only review." in prompt
                sid = "review-id"
                answer = "reviewed"
            else:
                assert tools == "+read,+bash,+edit,+write"
                assert "This is a read-only review." not in prompt
                assert json.loads((sessions / "review-id.jsonl").read_text(encoding="utf-8"))["tools"] == "read,grep,find,ls"
                option = "--session" if "--session" in sys.argv else "--fork"
                assert sys.argv[sys.argv.index(option) + 1] == "review-id"
                sid = "review-id" if option == "--session" else "fork-id"
                Path("write" + option + ".txt").write_text("fixed", encoding="utf-8")
                answer = "fixed"
            header = {"type": "session", "version": 3, "id": sid, "cwd": os.getcwd(), "tools": tools}
            (sessions / (sid + ".jsonl")).write_text(json.dumps(header), encoding="utf-8")
            print(json.dumps(header))
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": answer}],
            }}))
        """)
        for option, expected_id in (("--resume", "review-id"), ("--fork", "fork-id")):
            with self.subTest(option=option):
                reviewed, outdir = self.run_cli("pi", mock, "--review", "--strict-read-only", prompt="inspect")
                self.assertEqual(reviewed.returncode, 0, reviewed.stdout + reviewed.stderr)
                sid = self.read(outdir, "sid").strip()
                fixed, outdir = self.run_cli("pi", mock, option, sid, prompt="fix the finding")
                self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
                self.assertEqual(self.read(outdir, "sid").strip(), expected_id)
                self.assertEqual((self.repo / ("write" + ("--session" if option == "--resume" else "--fork") + ".txt"))
                                 .read_text(encoding="utf-8"), "fixed")

        prompt_only_mock = self.write_mock("pi", """
            assert sys.argv[1:] == ["--print", "--mode", "json", "--no-session"]
            prompt = sys.stdin.read()
            assert "This is a read-only review." in prompt and "read-only queries only" in prompt
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "prompt-reviewed"}],
            }}))
        """)
        prompt_only, prompt_out = self.run_cli("pi", prompt_only_mock, "--review", "--ephemeral", prompt="inspect live logs")
        self.assertEqual(prompt_only.returncode, 0, prompt_only.stdout + prompt_only.stderr)
        self.assertIn("[start] pi default mode=review protection=prompt ephemeral=true", prompt_only.stdout)
        self.assertEqual(self.read(prompt_out, "out.md"), "prompt-reviewed")

    def test_pi_empty_final_answer_fails(self):
        mock = self.write_mock("pi", """
            sys.stdin.read()
            print(json.dumps({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "stop", "content": json.loads(os.environ["FINAL_CONTENT"]),
            }}))
        """)
        for content in ([], [{"type": "thinking", "thinking": "thinking only"}],
                        [{"type": "text", "text": " \n\t "}]):
            with self.subTest(content=content):
                proc, outdir = self.run_cli("pi", mock, prompt="go",
                                            env_extra={"FINAL_CONTENT": json.dumps(content)})
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("最终答复没有非空白文本", self.read(outdir, "failure.md"))

    def test_pi_help_lists_supported_flags(self):
        proc = self.run_argv("pi", self.path("missing-pi"), ["--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        help_text = " ".join(proc.stdout.split())
        self.assertIn("codex/claude/qoder/pi/opencode only", help_text)
        self.assertIn("codex/claude/qoder/devin/minimax/pi/opencode/dsh", help_text)

    def test_pi_doctor_parses_version_after_warnings_and_accepts_config(self):
        config = self.path("pi-config.json")
        config.write_text('{"allowed_backends":["pi"], "include_user_config":["pi"]}', encoding="utf-8")
        mock = self.write_mock("pi", """
            assert sys.argv[1:] == ["--version"]
            assert "PI_SESSION_ID" not in os.environ
            print('Warning: No models match pattern "demo/model:low"', file=sys.stderr, flush=True)
            print("1.8.0", flush=True)
            print('Warning: No models match pattern "demo/model:high"', file=sys.stderr, flush=True)
        """)
        proc = self.run_argv("pi", mock, ["--doctor"], env_extra={
            "AGENT_WORKER_CONFIG": str(config), "PI_SESSION_ID": "parent-marker",
        })
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("allowed_backends: pi", proc.stdout)
        self.assertIn("Pi · 已启用 · include_user_config: 保留", proc.stdout)
        self.assertIn("PI_SESSION_ID", proc.stdout)
        self.assertIn(f"{mock} · 1.8.0", proc.stdout)
        self.assertNotIn("No models match", proc.stdout + proc.stderr)

    def test_pi_rejects_invalid_capability_arguments(self):
        missing = self.path("missing-pi")
        for options, detail in (
            (["-e", "auto"], "pi backend --effort must be one of"),
            (["--base", "main"], "only supported by the codex backend"),
            (["--ephemeral", "--resume", "parent"], "cannot be combined"),
            (["--ephemeral", "--fork", "parent"], "cannot be combined"),
        ):
            with self.subTest(options=options):
                proc = self.run_argv("pi", missing, [*options, "go"])
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(detail, proc.stderr)

    # ------------------------------------------------------------------ opencode

    def test_opencode_streams_progress_and_saves_only_final_text(self):
        mock = self.write_mock("opencode", """
            assert sys.argv[1:] == ["run", "--standalone", "--format", "json", "--auto", "--thinking"], sys.argv
            assert os.path.normcase(os.path.realpath(os.getcwd())) == os.path.normcase(os.environ["MOCK_REPO"])
            assert os.environ["OPENCODE_CONFIG"] == "custom-config"
            assert os.environ["OPENCODE_CONFIG_CONTENT"] == "custom-content"
            assert "OPENCODE" not in os.environ and "OPENCODE_SESSION_ID" not in os.environ
            prompt = sys.stdin.buffer.read().decode("utf-8")
            assert "当前任务" in prompt and "一句简短中文" in prompt
            for rule in ("git commit", "git push", "密钥/凭证", "未请求的依赖", "仓库内创建报告文件"):
                assert rule in prompt, prompt

            def emit(kind, **part):
                print(json.dumps({"type": kind, "sessionID": "ses_root", "part": part}), flush=True)

            def tool(name, call, args, status="completed", **details):
                emit("tool_use", tool=name, callID=call, state=dict(status=status, input=args, **details))

            print("non-JSON startup warning")
            emit("step_start", id="step1")
            emit("reasoning", text="**Inspect the workspace**")
            emit("text", text="我先查看文件。")
            tool("glob", "glob", {"pattern": "*.py"})
            tool("read", "read", {"filePath": "base.py"})
            tool("edit", "edit", {"filePath": "one.py"}, status="running")
            tool("edit", "edit", {"filePath": "one.py"})
            tool("write", "write", {"FILE_PATH": "two.py"})
            tool("patch", "patch", {"path": "three.py"})
            tool("apply_patch", "apply_patch", {"patchText": "*** Begin Patch\\n*** Update File: four.py\\n"
                                                "*** Move to: moved.py\\n*** Add File: five.py\\n*** End Patch"})
            tool("bash", "test1", {"command": "python3 -m unittest"}, metadata={"exit": 0})
            tool("task", "task", {"description": "Check the fixtures"})
            tool("shell", "test2", {"command": "pytest"}, status="running")
            tool("shell", "test2", {}, metadata={"metadata": {"exit": 2}}, output="2 failed")
            tool("bash", "test3", {"command": "go test ./..."}, status="error")
            emit("text", text="工具步骤结束。")
            emit("step_finish", reason="tool-calls", cost=0.11, tokens={"input": 50})
            emit("step_start", id="step2")
            emit("step_finish", reason="tool-calls", cost=-2)
            emit("step_start", id="step3")
            emit("text", text="# 最终报告")
            emit("text", text="检查完成。")
            emit("step_finish", reason="stop", cost=0.22, tokens={"output": 10})
        """)
        report = self.path("custom-report.md")
        proc, outdir = self.run_cli(
            "opencode", mock, "--thinking", "on", "-o", str(report),
            stdin_text="当前任务\n" + "长" * 40_000,
            env_extra={"MOCK_REPO": os.path.realpath(self.repo), "OPENCODE_CONFIG": "custom-config",
                       "OPENCODE_CONFIG_CONTENT": "custom-content", "OPENCODE": "1",
                       "OPENCODE_SESSION_ID": "parent-session"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for fragment in ("[start] opencode default", "[thought] Inspect the workspace", "[note] 我先查看文件。", "[note] 工具步骤结束。",
                         "[edit] one.py", "[edit] two.py", "[edit] three.py", "[edit] four.py", "[edit] moved.py", "[edit] five.py",
                         "[test] running", "[warn] test failed (exit=2)", "[warn] test failed",
                         "[agent] Check the fixtures", "[done] ok steps=10 cost_usd=0.33"):
            self.assertIn(fragment, proc.stdout)
        self.assertEqual(proc.stdout.count("[edit] one.py"), 1)
        self.assertNotIn("最终报告", proc.stdout)
        self.assertEqual(report.read_text(encoding="utf-8"), "# 最终报告\n\n检查完成。")
        self.assertEqual(self.read(outdir, "sid"), "ses_root\n")
        self.assertIn("non-JSON startup warning", self.read(outdir, "events.jsonl"))
        self.assertFalse((outdir / "failure.md").exists())

    def test_opencode_model_options_and_archived_session(self):
        mock = self.write_mock("opencode", """
            opts = sys.argv[1:]
            assert opts == ["run", "--standalone", "--format", "json", "--auto", "--model",
                            os.environ["EXPECTED_MODEL"], "--archived"], opts
            assert "one brief sentence" in sys.stdin.buffer.read().decode("utf-8")
            print('{"type":"reasoning","sessionID":"ses_archived","part":{"text":"Do not show this"}}')
            print('{"type":"text","sessionID":"ses_archived","part":{"text":"Done."}}')
            print('{"type":"step_finish","sessionID":"ses_archived","part":{"reason":"stop","cost":0}}')
        """)
        for flags, model in (
            (["-m", "demo/model", "-e", "xhigh"], "demo/model#xhigh"),
            (["-m", "demo/model#low"], "demo/model#low"),
            (["-m", "demo/model"], "demo/model"),
        ):
            with self.subTest(flags=flags):
                proc, outdir = self.run_cli("opencode", mock, "--ephemeral", "--thinking", "off", *flags,
                                            prompt="go", env_extra={"EXPECTED_MODEL": model})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("[thought]", proc.stdout)
                self.assertEqual(self.read(outdir, "out.md"), "Done.")
                self.assertFalse((outdir / "sid").exists())
                self.assertNotIn("cost_usd=0.00", proc.stdout)

    def test_opencode_rejects_invalid_options_before_launch(self):
        mock = self.write_mock("opencode", "raise AssertionError('must not launch')")
        for flags, message in (
            (["-e", "high"], "--effort requires --model"),
            (["-m", " ", "-e", "high"], "--effort requires --model"),
            (["-m", "demo/model#low", "-e", "high"], "--effort cannot be combined with a #variant"),
            (["-m", "demo/model", "-e", "off"], "--effort must be one of"),
            (["-m", "demo/model", "-e", ""], "--effort must be one of"),
            (["--ephemeral", "--resume", "ses_old"], "--ephemeral cannot be combined"),
            (["--ephemeral", "--fork", "ses_old"], "--ephemeral cannot be combined"),
            (["--review", "--resume", "ses_old"], "not allowed with argument --review"),
            (["--review", "--fork", "ses_old"], "not allowed with argument --review"),
        ):
            with self.subTest(flags=flags):
                proc = self.run_argv("opencode", mock, [*flags, "go"])
                self.assertEqual(proc.returncode, 2)
                self.assertIn(message, proc.stderr)

    def test_opencode_review_then_resume_or_fork_with_build_agent(self):
        mock = self.write_mock("opencode", """
            opts = sys.argv[1:]
            prompt = sys.stdin.buffer.read().decode("utf-8")
            assert opts[:6] == ["run", "--standalone", "--format", "json", "--auto", "--thinking"], opts
            if "--session" not in opts:
                assert opts[6:] == ["--agent", "plan"], opts
                assert "只读审查" in prompt and "禁止写入计划文件" in prompt
                assert "禁止通过 shell" in prompt and "git commit" in prompt
                sid, answer = "ses_review", "Found a defect."
            else:
                assert opts[6:8] == ["--session", "ses_review"], opts
                assert opts[-2:] == ["--agent", "build"], opts
                assert "git commit" in prompt and "read-only review" not in prompt
                if "--fork" in opts:
                    assert opts[8:-2] == ["--fork"], opts
                    print('{"type":"step_start","sessionID":"ses_review","part":{}}')
                    sid = "ses_forked"
                else:
                    assert opts[8:-2] == [], opts
                    sid = "ses_review"
                answer = "Fixed the defect."
            print(json.dumps({"type": "step_start", "sessionID": sid, "part": {}}))
            print('{"type":"text","sessionID":"ses_child","part":{"text":"Unrelated text"}}')
            print(json.dumps({"type":"text", "sessionID":sid, "part":{"text":answer}}))
            print(json.dumps({"type":"step_finish", "sessionID":sid, "part":{"reason":"stop"}}))
        """)
        reviewed, outdir = self.run_cli("opencode", mock, "--review", prompt="审查改动")
        self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
        sid = self.read(outdir, "sid").strip()
        self.assertEqual(sid, "ses_review")
        self.assertEqual(self.read(outdir, "out.md"), "Found a defect.")
        for option, expected in (("--resume", sid), ("--fork", "ses_forked")):
            with self.subTest(option=option):
                fixed, outdir = self.run_cli("opencode", mock, option, sid, prompt="Fix the defect")
                self.assertEqual(fixed.returncode, 0, fixed.stderr)
                self.assertEqual(self.read(outdir, "sid").strip(), expected)
                self.assertEqual(self.read(outdir, "out.md"), "Fixed the defect.")

    def test_opencode_structured_errors_fail_even_if_child_exits_zero(self):
        mock = self.write_mock("opencode", """
            payload = json.loads(os.environ["MOCK_ERROR"])
            print(json.dumps({"type":"error", "sessionID":"ses_error", "error":payload}))
            print('{"type":"text","sessionID":"ses_error","part":{"text":"Partial output"}}')
            print('{"type":"step_finish","sessionID":"ses_error","part":{"reason":"stop"}}')
        """)
        for payload, message in (
            ({"type": "AuthError", "message": "401 Unauthorized"}, "401 Unauthorized"),
            ({"type": "AuthError", "data": {"message": "invalid_api_key"}}, "invalid_api_key"),
            ("provider connection refused", "provider connection refused"),
        ):
            with self.subTest(payload=payload):
                proc, outdir = self.run_cli("opencode", mock, prompt="go",
                                            env_extra={"MOCK_ERROR": json.dumps(payload)})
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(f"[warn] OpenCode error: {message}", proc.stdout)
                failure = self.read(outdir, "failure.md")
                self.assertIn(message, failure)
                self.assertIn("检查 OpenCode 所选模型的提供商认证和连接", failure)
                self.assertIn("Partial output", failure)
                self.assertEqual(self.read(outdir, "sid"), "ses_error\n")

    def test_opencode_tool_only_step_does_not_become_report(self):
        mock = self.write_mock("opencode", """
            print('{"type":"text","part":{"text":"I will run the tests."}}')
            print('{"type":"step_finish","part":{"reason":"tool-calls"}}')
        """)
        proc, outdir = self.run_cli("opencode", mock, prompt="go")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("[note] I will run the tests.", proc.stdout)
        self.assertEqual(self.read(outdir, "out.md"), "")
        self.assertIn("未返回包含正文的完整答复", self.read(outdir, "failure.md"))

    def test_opencode_reconciled_events_stay_with_their_step_and_session(self):
        mock = self.write_mock("opencode", """
            def emit(kind, msg, **part):
                print(json.dumps({"type": kind, "sessionID": "ses_root",
                                  "part": {"messageID": msg, **part}}))
            print('{"type":"text","sessionID":"ses_other","part":{"text":"Foreign"}}')
            emit("step_start", "msg_first")
            emit("text", "msg_first", text="Retrying.")
            emit("step_finish", "msg_first", reason="length")
            emit("step_start", "msg_final")
            emit("text", "msg_final", text="Done.")
            emit("step_finish", "msg_final", reason="stop")
            emit("text", "msg_first", text="Earlier progress.")
            emit("tool_use", "msg_first", id="earlier", tool="read", state={})
            print('{"type":"error","sessionID":"ses_other","error":{"message":"Foreign error"}}')
        """)
        proc, outdir = self.run_cli("opencode", mock, "--resume", "ses_root", prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "Done.")
        self.assertEqual(self.read(outdir, "sid").strip(), "ses_root")
        self.assertIn("Retrying.", proc.stdout)
        self.assertNotIn("Foreign", proc.stdout)

    def test_opencode_reconcile_replay_after_stop_preserves_report_and_cost(self):
        mock = self.write_mock("opencode", """
            def emit(kind, msg, **part):
                print(json.dumps({"type": kind, "sessionID": "ses_root",
                                  "part": {"messageID": msg, **part}}), flush=True)
            emit("step_start", "msg_first", id="pf1")
            emit("text", "msg_first", text="Working.")
            emit("step_finish", "msg_first", id="sf1", reason="tool-calls", cost=0.11)
            emit("step_start", "msg_final", id="pf2")
            emit("text", "msg_final", text="Final report.")
            emit("step_finish", "msg_final", id="sf2", reason="stop", cost=0.22)
            # Reconcile replays old/final steps (including costs) after stop.
            emit("step_start", "msg_first", id="pf1")
            emit("step_finish", "msg_first", id="sf1", reason="tool-calls", cost=0.11)
            emit("step_start", "msg_final", id="pf2")
            emit("step_finish", "msg_final", id="sf2", reason="stop", cost=0.22)
            print(json.dumps({"type": "step_start", "sessionID": "ses_root", "part": {"id": "pf-empty"}}))
            print(json.dumps({"type": "step_finish", "sessionID": "ses_root",
                              "part": {"id": "sf-empty", "reason": "tool-calls", "cost": 0.50}}))
        """)
        proc, outdir = self.run_cli("opencode", mock, prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "Final report.")
        self.assertIn("cost_usd=0.33", proc.stdout)
        self.assertNotIn("cost_usd=0.44", proc.stdout)
        self.assertNotIn("cost_usd=0.94", proc.stdout)
        self.assertNotIn("Final report.", proc.stdout)
        self.assertFalse((outdir / "failure.md").exists())

    def test_opencode_retry_and_background_wait_are_visible_without_failing(self):
        mock = self.write_mock("opencode", """
            print(json.dumps({"type": "retry", "sessionID": "ses_root", "attempt": 2,
                              "error": {"message": "provider connection refused; retrying"}}), flush=True)
            print(json.dumps({"type": "background_wait", "sessionID": "ses_root"}), flush=True)
            print(json.dumps({"type": "step_start", "sessionID": "ses_root", "part": {"messageID": "m1"}}))
            print(json.dumps({"type": "text", "sessionID": "ses_root",
                              "part": {"messageID": "m1", "text": "Done."}}))
            print(json.dumps({"type": "step_finish", "sessionID": "ses_root",
                              "part": {"messageID": "m1", "reason": "stop"}}))
        """)
        proc, outdir = self.run_cli("opencode", mock, prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "Done.")
        self.assertIn("[info] retry", proc.stdout)
        self.assertIn("attempt=2", proc.stdout)
        self.assertIn("provider connection refused", proc.stdout)
        self.assertIn("[info] waiting for background task", proc.stdout)
        self.assertFalse((outdir / "failure.md").exists())

    def test_opencode_tool_incomplete_first_event_then_completed_and_empty_id(self):
        mock = self.write_mock("opencode", """
            def emit(kind, msg, **part):
                print(json.dumps({"type": kind, "sessionID": "ses_root",
                                  "part": {"messageID": msg, **part}}), flush=True)
            def tool(name, call, args, status="running", **details):
                part = {"tool": name, "state": dict(status=status, input=args, **details)}
                if call is not None:
                    part["callID"] = call
                emit("tool_use", "msg1", **part)
            emit("step_start", "msg1")
            tool("bash", "t-bash", {"command": ""})
            tool("edit", "t-edit", {"filePath": ""})
            tool("bash", "t-bash", {"command": "pytest -q"})
            tool("edit", "t-edit", {"filePath": "fixed.py"})
            tool("bash", None, {"command": "pytest -q"})
            tool("bash", None, {"command": "pytest -q"}, status="completed", metadata={"exit": 9})
            tool("bash", "t-bash", {"command": "pytest -q"}, status="completed", metadata={"exit": 3})
            emit("step_finish", "msg1", reason="tool-calls", cost=0.1)
            emit("step_start", "msg2")
            emit("text", "msg2", text="Done.")
            emit("step_finish", "msg2", reason="stop", cost=0.1)
        """)
        proc, outdir = self.run_cli("opencode", mock, prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "Done.")
        self.assertIn("[edit] fixed.py", proc.stdout)
        self.assertEqual(proc.stdout.count("[edit] fixed.py"), 1)
        self.assertIn("[test] running", proc.stdout)
        self.assertIn("test failed (exit=3)", proc.stdout)
        self.assertNotIn("exit=9", proc.stdout)

    def test_opencode_reasoning_only_and_blank_stop_are_not_reports(self):
        cases = (
            ('{"type":"reasoning","part":{"text":"Only thinking here"}}', "reasoning"),
            ('{"type":"text","part":{"text":"   \\n\\t  "}}', "blank"),
        )
        for event, label in cases:
            with self.subTest(label=label):
                mock = self.write_mock("opencode", f"""
                    print({event!r})
                    print('{{"type":"step_finish","part":{{"reason":"stop"}}}}')
                """)
                proc, outdir = self.run_cli("opencode", mock, prompt="go")
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertEqual(self.read(outdir, "out.md"), "")
                self.assertIn("未返回包含正文的完整答复", self.read(outdir, "failure.md"))

    def test_opencode_doctor_parses_bare_version(self):
        mock = self.write_mock("opencode", """
            assert sys.argv[1:] == ["--version"], sys.argv
            print("2.4.6")
        """)
        proc = self.run_argv("opencode", mock, ["--doctor"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("· 2.4.6", proc.stdout)

    def test_opencode_fork_error_keeps_native_exit_without_recording_parent(self):
        mock = self.write_mock("opencode", """
            print('{"type":"error","sessionID":"ses_parent","error":{"message":"Fork failed"}}')
            sys.exit(7)
        """)
        proc, outdir = self.run_cli("opencode", mock, "--fork", "ses_parent", prompt="go")
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(self.read(outdir, "exit").strip(), "7")
        self.assertFalse((outdir / "sid").exists())
        self.assertIn("Fork failed", self.read(outdir, "failure.md"))

    def test_opencode_doctor_probes_version_and_guides_missing_cli(self):
        mock = self.write_mock("opencode", """
            assert sys.argv[1:] == ["--version"], sys.argv
            assert "OPENCODE" not in os.environ and "OPENCODE_SESSION_ID" not in os.environ
            assert os.environ["OPENCODE_CONFIG"] == "custom-config"
            assert os.environ["OPENCODE_CONFIG_CONTENT"] == "custom-content"
            print("startup warning")
            print("opencode v2.4.6")
        """)
        for binary in (mock, self.path("missing-opencode")):
            with self.subTest(binary=binary):
                proc = self.run_argv("opencode", binary, ["--doctor"], env_extra={
                    "OPENCODE": "1", "OPENCODE_SESSION_ID": "parent-session",
                    "OPENCODE_CONFIG": "custom-config", "OPENCODE_CONFIG_CONTENT": "custom-content",
                })
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("OpenCode · 已启用 · include_user_config: 保留", proc.stdout)
                self.assertIn("OPENCODE, OPENCODE_SESSION_ID", proc.stdout)
                self.assertNotIn("parent-session", proc.stdout)
                if binary == mock:
                    self.assertIn("· v2.4.6", proc.stdout)
                else:
                    self.assertIn("请安装 OpenCode CLI", proc.stdout)
                    self.assertIn("AGENT_WORKER_OPENCODE_BIN", proc.stdout)

    # ------------------------------------------------------------------ agy

    def test_agy_streams_progress_tools_and_saves_only_final_result(self):
        argv_file = self.path("agy-argv.json")
        stdin_file = self.path("agy-stdin.jsonl")
        report = self.path("agy-report.md")
        mock = self.write_mock("agy", """
            raw_in = sys.stdin.buffer.read().decode("utf-8")
            with open(os.environ["MOCK_STDIN_COPY"], "w", encoding="utf-8") as fh:
                fh.write(raw_in)
            cid = "agy-conv-1"
            events = [
                {"event": "init", "conversation_id": cid, "init": {"cwd": os.getcwd(), "permission_mode": "always-proceed"}},
                {"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 0, "state": "DONE", "step_type": "user_input"}},
                {"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "先看"}},
                {"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "核心代码。"}},
                {"event": "step_update", "step_update": {
                    "conversation_id": cid, "step_index": 2, "state": "ACTIVE", "step_type": "tool",
                    "tool_name": "replace_file_content",
                    "tool_info": {"name": "replace_file_content", "parameters": {"TargetFile": os.path.join(os.getcwd(), "src", "app.py")}},
                }},
                {"event": "step_update", "step_update": {
                    "conversation_id": cid, "step_index": 2, "state": "DONE", "step_type": "tool",
                    "tool_name": "replace_file_content",
                    "tool_info": {"name": "replace_file_content", "parameters": {"TargetFile": os.path.join(os.getcwd(), "src", "app.py")}, "output": "ok"},
                }},
                {"event": "step_update", "step_update": {
                    "conversation_id": cid, "step_index": 3, "state": "ACTIVE", "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "pytest -q"}},
                }},
                {"event": "step_update", "step_update": {
                    "conversation_id": cid, "step_index": 3, "state": "DONE", "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "pytest -q"}, "output": "Command exited with code 1."},
                }},
                {"event": "step_update", "step_update": {
                    "conversation_id": cid, "step_index": 4, "state": "DONE", "step_type": "tool",
                    "tool_name": "invoke_subagent",
                    "tool_info": {"name": "invoke_subagent", "parameters": {"Role": "Test Verifier"}},
                    "subagent_info": {"subagents": [{"type_name": "research", "role": "Test Verifier"}]},
                }},
                {"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 5, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Final "}},
                {"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 5, "state": "DONE", "step_type": "agent_response", "text_delta": "AGY report\\n"}},
                {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "Final AGY report\\n", "num_turns": 1}},
            ]
            for ev in events:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        """)
        proc, outdir = self.run_cli(
            "agy", mock, "-o", str(report), prompt="修复 src/app.py 并验证",
            env_extra={"MOCK_ARGV": str(argv_file), "MOCK_STDIN_COPY": str(stdin_file)},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for fragment in (
            "[start] agy gemini-4-neon-high", "[note] 先看核心代码。",
            "[edit] src/app.py", "[test] running", "test failed (exit=1)",
            "[agent] Test Verifier", "steps=3",
        ):
            self.assertIn(fragment, proc.stdout)
        self.assertNotIn("Final AGY report", proc.stdout)
        self.assertEqual(report.read_text(encoding="utf-8"), "Final AGY report\n")
        self.assertEqual(self.read(outdir, "sid").strip(), "agy-conv-1")
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[:6], [
            "--input-format", "stream-json", "--output-format", "stream-json",
            "--dangerously-skip-permissions", "--disable-slash-commands",
        ])
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-high")
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--mode", argv)
        payload = json.loads(stdin_file.read_text(encoding="utf-8").strip())
        self.assertEqual(payload["event"], "user")
        self.assertIn("修复 src/app.py 并验证", payload["message"]["content"])

    def test_agy_model_effort_review_and_resume_options(self):
        mock = self.write_mock("agy", """
            sys.stdin.read()
            print(json.dumps({"event": "result", "result": {"conversation_id": "agy-c2", "status": "SUCCESS", "response": "ok"}}), flush=True)
        """)
        for flags, expected_start, expected_model, expected_effort, expected_conv in (
            ((), "[start] agy gemini-4-neon-high", "gemini-4-neon-high", None, None),
            (("--review",), "[start] agy gemini-4-neon-high mode=review protection=prompt", "gemini-4-neon-high", None, None),
            (("-e", "medium"), "[start] agy gemini-4-neon (medium)", "gemini-4-neon", "medium", None),
            (("-m", "gemini-4-carbon-medium"), "[start] agy gemini-4-carbon-medium", "gemini-4-carbon-medium", None, None),
            (("-m", "gemini-4-carbon", "-e", "high"), "[start] agy gemini-4-carbon (high)", "gemini-4-carbon", "high", None),
            (("--resume", "agy-prev"), "[start] agy gemini-4-neon-high mode=resume", "gemini-4-neon-high", None, "agy-prev"),
        ):
            with self.subTest(flags=flags):
                argv_file = self.path("agy-opt-argv.json")
                proc, _ = self.run_cli("agy", mock, *flags, prompt="go", env_extra={"MOCK_ARGV": str(argv_file)})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(expected_start, proc.stdout)
                argv = json.loads(argv_file.read_text(encoding="utf-8"))
                self.assertEqual(argv[argv.index("--model") + 1], expected_model)
                if expected_effort is None:
                    self.assertNotIn("--effort", argv)
                else:
                    self.assertEqual(argv[argv.index("--effort") + 1], expected_effort)
                if expected_conv is None:
                    self.assertNotIn("--conversation", argv)
                else:
                    self.assertEqual(argv[argv.index("--conversation") + 1], expected_conv)
                self.assertNotIn("--mode", argv)

    def test_agy_rejects_invalid_options_before_launch(self):
        mock = self.write_mock("agy", "raise AssertionError('must not launch')")
        for flags, detail in (
            (["--fork", "agy-1"], "does not support --fork"),
            (["--ephemeral"], "does not support --ephemeral"),
            (["--ignore-user-config"], "does not support --ignore-user-config"),
            (["-e", "ultra"], "agy backend --effort must be one of"),
            (["--strict-read-only", "--review"], "prompt-only"),
        ):
            with self.subTest(flags=flags):
                proc = self.run_argv("agy", mock, [*flags, "go"])
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(detail, proc.stderr)

    def test_agy_structured_errors_and_missing_report_fail(self):
        mock = self.write_mock("agy", """
            sys.stdin.read()
            for ev in json.loads(os.environ["MOCK_EVENTS"]):
                print(json.dumps(ev), flush=True)
        """)
        for label, events, expected_detail, expected_kind, expected_next in (
            ("error-status", [
                {"event": "result", "result": {"conversation_id": "", "status": "ERROR", "response": "", "error": "authentication required"}},
            ], "authentication required", "backend_error", "check provider authentication"),
            ("missing-result", [
                {"event": "init", "conversation_id": "agy-c3"},
                {"event": "step_update", "step_update": {"conversation_id": "agy-c3", "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "halfway text"}},
            ], "未返回可信的非空最终报告", "missing_report", None),
        ):
            with self.subTest(label=label):
                proc, outdir = self.run_cli("agy", mock, prompt="go", env_extra={"MOCK_EVENTS": json.dumps(events)})
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(expected_detail, self.read(outdir, "failure.md"))
                info = json.loads(self.read(outdir, "result.json"))
                self.assertEqual(info["failure_kind"], expected_kind)
                if expected_next:
                    self.assertIn(expected_next, proc.stdout)

    def test_agy_doctor_probes_version_and_strips_nested_env(self):
        mock = self.write_mock("agy", """
            assert sys.argv[1:] == ["--version"], sys.argv
            for key in ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_TRAJECTORY_ID",
                        "ANTIGRAVITY_PROJECT_ID", "ANTIGRAVITY_SOURCE_METADATA"):
                assert key not in os.environ, key
            assert os.environ["ANTIGRAVITY_APP_DATA_DIR"] == "/tmp/agy-data"
            print("1.5.30")
        """)
        for binary in (mock, self.path("missing-agy")):
            with self.subTest(binary=binary):
                proc = self.run_argv("agy", binary, ["--doctor"], env_extra={
                    "ANTIGRAVITY_AGENT": "1",
                    "ANTIGRAVITY_CONVERSATION_ID": "parent-conv",
                    "ANTIGRAVITY_TRAJECTORY_ID": "parent-traj",
                    "ANTIGRAVITY_PROJECT_ID": "parent-proj",
                    "ANTIGRAVITY_SOURCE_METADATA": "{}",
                    "ANTIGRAVITY_APP_DATA_DIR": "/tmp/agy-data",
                })
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("Antigravity · 已启用 · include_user_config: 保留", proc.stdout)
                self.assertIn("ANTIGRAVITY_AGENT", proc.stdout)
                self.assertNotIn("parent-conv", proc.stdout)
                if binary == mock:
                    self.assertIn("· 1.5.30", proc.stdout)
                else:
                    self.assertIn("请安装 Antigravity CLI", proc.stdout)
                    self.assertIn("AGENT_WORKER_AGY_BIN", proc.stdout)

    def test_agy_helpers_extract_paths_and_exit_codes(self):
        self.assertEqual(agy._agy_edit_paths({"TargetFile": "a.py", "path": "b.py"}), ["a.py", "b.py"])
        self.assertEqual(agy._agy_test_exit({"output": "Command exited with code 2.\n"}), 2)
        self.assertIsNone(agy._agy_test_exit({"output": "all good"}))

    # ------------------------------------------------------------------ dsh

    def _write_native_dsh_mock(self, bin_dir, body):
        src = self.write_mock("dsh-native", body)
        if os.name == "nt":
            (bin_dir / "dsh.py").write_bytes(src.with_suffix(".py").read_bytes())
            target = bin_dir / "dsh.cmd"
            target.write_bytes(f'@echo off\r\n"%MOCK_PYTHON_EXE%" "%~dp0dsh.py" %*\r\n'.encode("ascii"))
        else:
            target = bin_dir / "dsh"
            target.write_bytes(src.read_bytes())
            target.chmod(0o755)
        self.register_mock_alias(target, src)
        return target

    def test_dsh_streams_progress_and_saves_final_report(self):
        argv_file = self.path("dsh-argv.json")
        stdin_file = self.path("dsh-stdin.txt")
        report = self.path("dsh-report.md")
        final_report = "# DSH 最终报告\n\n修复完成，所有测试通过。"
        mock = self.write_mock("dsh", """
            assert sys.argv[1:] == [
                "run", "--output-format", "stream-json", "--cwd", os.environ["MOCK_REPO"],
                "--permission-mode", "danger-full-access",
            ], sys.argv
            assert os.path.normcase(os.path.realpath(os.getcwd())) == os.path.normcase(
                os.path.realpath(os.environ["MOCK_REPO"]))
            raw_in = sys.stdin.buffer.read().decode("utf-8")
            with open(os.environ["MOCK_STDIN_COPY"], "w", encoding="utf-8") as fh:
                fh.write(raw_in)
            sid = "dsh-ses-1"

            def emit(kind, **fields):
                print(json.dumps({"type": kind, **fields}, ensure_ascii=False), flush=True)

            print("non-JSON dsh startup banner", flush=True)
            emit("session", sessionId=sid)
            emit("status", phase="step_start")
            emit("thinking", text="**Inspect the workspace**")
            emit("text", text="先查看代码结构。")
            emit("tool_call", callId="c-write", tool="write",
                 input={"file_path": os.path.join(os.getcwd(), "src", "app.py")})
            emit("tool_call", callId="c-edit", tool="edit", input={"file_path": "lib/util.py"})
            emit("tool_call", callId="c-edit", tool="edit", input={"file_path": "lib/util.py"})
            emit("tool_call", callId="c-patch", tool="apply_patch", input={
                "input": "*** Begin Patch\\n*** Update File: pkg/a.py\\n*** Move to: pkg/b.py\\n"
                         "*** Add File: pkg/c.py\\n*** Delete File: pkg/d.py\\n*** End Patch",
            })
            emit("tool_call", callId="c-view", tool="str_replace_editor",
                 input={"command": "view", "path": "README.md"})
            emit("tool_call", callId="c-replace", tool="str_replace_editor",
                 input={"command": "str_replace", "path": "src/config.py"})
            emit("tool_call", callId="c-trunc", tool="write")
            emit("tool_call", callId="c-test1", tool="bash", input={"command": "pytest -q"})
            emit("tool_result", callId="c-test1", status="completed", result="1 failed, 2 passed\\n[exit code: 1]")
            emit("tool_call", callId="c-test2", tool="bash", input={"command": "pytest -q"})
            emit("tool_result", callId="c-test2", status="completed", result="5 passed\\n[exit code: 0]")
            emit("tool_call", callId="c-test3", tool="bash_persistent", input={"command": "python3 -m unittest"})
            emit("tool_result", callId="c-test3", status="completed",
                 result="FAILED (failures=1)\\n[Command finished with exit code 2]")
            emit("tool_call", callId="c-test4", tool="pwsh", input={"command": "pytest tests/"})
            emit("tool_result", callId="c-test4", status="error", result="boom")
            emit("tool_call", callId="c-agent", tool="subagent", input={"description": "Review test coverage"})
            emit("text", text="工具步骤已完成。")
            emit("status", phase="step_start")
            emit("status", phase="turn_end", reason={"kind": "completed"})
            emit("result", ok=True, sessionId=sid, text=os.environ["MOCK_FINAL_REPORT"])
        """)
        prompt_body = "修复 src/app.py 并验证\n" + "详" * 40_000
        proc, outdir = self.run_cli(
            "dsh", mock, "--thinking", "on", "-o", str(report),
            stdin_text=prompt_body,
            env_extra={
                "MOCK_ARGV": str(argv_file),
                "MOCK_REPO": os.path.abspath(self.repo),
                "MOCK_STDIN_COPY": str(stdin_file),
                "MOCK_FINAL_REPORT": final_report,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for fragment in (
            "[start] dsh default",
            "[thought] Inspect the workspace",
            "[note] 先查看代码结构。",
            "[note] 工具步骤已完成。",
            "[edit] src/app.py",
            "[edit] lib/util.py",
            "[edit] pkg/a.py",
            "[edit] pkg/b.py",
            "[edit] pkg/c.py",
            "[edit] pkg/d.py",
            "[edit] src/config.py",
            "[test] running",
            "[warn] test failed (exit=1), fixing...",
            "[warn] test failed (exit=2), fixing...",
            "[warn] test failed, fixing...",
            "[agent] Review test coverage",
            "[done] ok steps=11",
        ):
            self.assertIn(fragment, proc.stdout)
        self.assertEqual(proc.stdout.count("[edit] lib/util.py"), 1)
        self.assertNotIn("[edit] README.md", proc.stdout)
        self.assertNotIn("exit=0", proc.stdout)
        self.assertNotIn("DSH 最终报告", proc.stdout)
        self.assertNotIn("修复完成，所有测试通过", proc.stdout)
        self.assertEqual(report.read_text(encoding="utf-8"), final_report)
        self.assertEqual(self.read(outdir, "sid"), "dsh-ses-1\n")
        self.assertEqual(self.read(outdir, "exit"), "0\n")
        events = self.read(outdir, "events.jsonl")
        self.assertIn("non-JSON dsh startup banner", events)
        self.assertIn('"sessionId": "dsh-ses-1"', events)
        self.assertFalse((outdir / "failure.md").exists())
        self.assertEqual(json.loads(argv_file.read_text(encoding="utf-8")), [
            "run", "--output-format", "stream-json", "--cwd", os.path.abspath(self.repo),
            "--permission-mode", "danger-full-access",
        ])
        stdin_prompt = stdin_file.read_text(encoding="utf-8")
        for rule in ("一句简短中文", "git commit", "git push", "密钥/凭证", "未请求的依赖", "仓库内创建报告文件"):
            self.assertIn(rule, stdin_prompt)
        self.assertTrue(stdin_prompt.endswith("\n\n" + prompt_body))
        info = json.loads(self.read(outdir, "result.json"))
        self.assertEqual(info["backend"], "dsh")
        self.assertEqual(info["mode"], "exec")
        self.assertIsNone(info["effort"])
        self.assertIsNone(info["review_protection"])
        self.assertEqual(info["status"], "success")
        self.assertEqual(info["exit_code"], 0)
        self.assertIsNone(info["failure_kind"])
        self.assertEqual(info["steps"], 11)
        self.assertTrue(info["work_started"])
        self.assertTrue(info["session_confirmed"])
        self.assertTrue(info["report_complete"])
        self.assertEqual(info["report_source"], "result")

    def test_dsh_model_effort_review_and_resume_options(self):
        mock = self.write_mock("dsh", """
            opts = sys.argv[1:]
            prompt = sys.stdin.buffer.read().decode("utf-8")
            prefix = ["run", "--output-format", "stream-json", "--cwd", os.environ["MOCK_REPO"],
                      "--permission-mode", os.environ["EXPECTED_PERM"]]
            assert opts[:7] == prefix, opts
            rest = opts[7:]
            mode = os.environ["EXPECTED_MODE"]
            if mode == "default":
                assert rest == [], opts
            elif mode == "model":
                assert rest == ["--provider", os.environ["EXPECTED_PROVIDER"],
                                "--model", os.environ["EXPECTED_MODEL"]], opts
            elif mode == "patch":
                assert len(rest) == 2 and rest[0] == "--patch", opts
                assert "--provider" not in opts and "--model" not in opts, opts
                patch_path = rest[1]
                assert os.path.isfile(patch_path), patch_path
                if os.name != "nt":
                    assert os.stat(patch_path).st_mode & 0o777 == 0o600, oct(os.stat(patch_path).st_mode)
                with open(patch_path, encoding="utf-8") as fh:
                    patch = json.load(fh)
                assert patch == json.loads(os.environ["EXPECTED_PATCH"]), patch
                with open(os.environ["MOCK_PATCH_PATH_COPY"], "w", encoding="utf-8") as fh:
                    fh.write(patch_path)
            elif mode == "resume":
                assert rest == ["--session-id", "session-1"], opts
            else:
                raise AssertionError(mode)
            if os.environ.get("EXPECT_REVIEW"):
                assert "审查改动" in prompt and "这是只读审查" in prompt, prompt
            sid = "session-1" if mode == "resume" else "dsh-opt-ses"
            print(json.dumps({"type": "session", "sessionId": sid}), flush=True)
            print(json.dumps({"type": "result", "ok": True, "sessionId": sid, "text": "Done."}), flush=True)
        """)
        for flags, start, perm, mode, extra in (
            ((), "[start] dsh default", "danger-full-access", "default", {}),
            (("-m", "kth/model"), "[start] dsh kth/model", "danger-full-access", "model",
             {"EXPECTED_PROVIDER": "kth", "EXPECTED_MODEL": "model"}),
            (("-m", "openrouter/anthropic/claude"), "[start] dsh openrouter/anthropic/claude",
             "danger-full-access", "model", {"EXPECTED_PROVIDER": "openrouter", "EXPECTED_MODEL": "anthropic/claude"}),
            (("-m", "kth/model", "-e", "high"), "[start] dsh kth/model (high)", "danger-full-access", "patch",
             {"EXPECTED_PATCH": json.dumps([{"id": "agent-default-model", "config": {
                 "provider": "kth", "model": "model", "reasoningEffort": "high"}}])}),
            (("--review",), "[start] dsh default mode=review protection=prompt", "read-only", "default",
             {"EXPECT_REVIEW": "1"}),
            (("--resume", "session-1"), "[start] dsh default mode=resume", "danger-full-access", "resume", {}),
        ):
            with self.subTest(flags=flags):
                patch_copy = self.path("dsh-patch-path.txt")
                env = {
                    "MOCK_REPO": os.path.abspath(self.repo),
                    "EXPECTED_PERM": perm,
                    "EXPECTED_MODE": mode,
                    "MOCK_PATCH_PATH_COPY": str(patch_copy),
                    **extra,
                }
                prompt = "审查改动" if "--review" in flags else "go"
                proc, outdir = self.run_cli("dsh", mock, *flags, prompt=prompt, env_extra=env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(start, proc.stdout)
                self.assertEqual(self.read(outdir, "out.md"), "Done.")
                info = json.loads(self.read(outdir, "result.json"))
                if mode == "patch":
                    self.assertEqual(info["effort"], "high")
                    patch_path = pathlib.Path(patch_copy.read_text(encoding="utf-8"))
                    self.assertFalse(patch_path.exists(), patch_path)
                if "--review" in flags:
                    self.assertEqual(info["mode"], "review")
                    self.assertEqual(info["review_protection"], "prompt")
                if mode == "resume":
                    self.assertEqual(info["mode"], "resume")
                    self.assertEqual(self.read(outdir, "sid"), "session-1\n")

    def test_dsh_rejects_invalid_options_before_launch(self):
        launched = self.path("dsh-launched")
        mock = self.write_mock("dsh", """
            with open(os.environ["MOCK_LAUNCHED"], "w", encoding="utf-8") as fh:
                fh.write("launched")
            raise AssertionError("must not launch")
        """)
        for flags, detail in (
            (["-m", "   "], "dsh backend --model must use provider/model"),
            (["-m", "modelonly"], "dsh backend --model must use provider/model"),
            (["-m", "/model"], "dsh backend --model must use provider/model"),
            (["-m", "provider/"], "dsh backend --model must use provider/model"),
            (["-e", "high"], "dsh backend --effort requires --model provider/model"),
            (["-e", "bogus", "-m", "a/b"], "dsh backend --effort must be one of"),
            (["--fork", "s"], "does not support --fork"),
            (["--ephemeral"], "does not support --ephemeral"),
            (["--ignore-user-config"], "does not support --ignore-user-config"),
            (["--strict-read-only", "--review"], "prompt-only"),
        ):
            with self.subTest(flags=flags):
                proc, outdir = self.run_cli("dsh", mock, *flags, prompt="go",
                                            env_extra={"MOCK_LAUNCHED": str(launched)})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(detail, proc.stderr)
                self.assertFalse(outdir.exists())
                self.assertFalse(launched.exists())

    def test_dsh_native_fallback_on_unvalidated_runtime(self):
        unavailable_tui = """
            sys.stdin.read()
            opts = sys.argv[1:]
            if os.environ.get("EXPECTED_TUI_PROVIDER"):
                assert opts[-4:] == ["--provider", os.environ["EXPECTED_TUI_PROVIDER"],
                                     "--model", os.environ["EXPECTED_TUI_MODEL"]], opts
                assert "--patch" not in opts, opts
            if os.environ.get("EXPECTED_TUI_PERM"):
                assert opts[opts.index("--permission-mode") + 1] == os.environ["EXPECTED_TUI_PERM"], opts
            if os.environ.get("EMIT_SESSION_FIRST"):
                print(json.dumps({"type": "session", "sessionId": "dsh-late-ses"}), flush=True)
            print(json.dumps({"type": "error", "code": "ADAPTER_UNAVAILABLE",
                              "message": "DSH runtime is not validated"}), flush=True)
            sys.exit(3)
        """
        native_env = {"DSH_TUI_CLI_DSH_BIN": "", "DSH_TUI_CLI_NODE": ""}

        separator = "\n--- dsh-tui run unavailable (exit 3), fallback to native dsh headless ---\n"

        with self.subTest(case="default"):
            bin_dir = self.path("native-bin")
            bin_dir.mkdir()
            tui = self.write_mock("dsh", """
                assert "fallback task" in sys.stdin.buffer.read().decode("utf-8")
                sys.stderr.write("attempt-1: dst rejected unvalidated runtime\\n")
                print(json.dumps({"type": "error", "code": "ADAPTER_UNAVAILABLE",
                                  "message": "DSH runtime is not validated"}), flush=True)
                sys.exit(3)
            """)
            self._write_native_dsh_mock(bin_dir, """
                assert sys.argv[1:] == [
                    "--profile", "headless", "--", "--json", "--permission-mode", "danger-full-access", "-",
                ], sys.argv
                assert "fallback task" in sys.stdin.buffer.read().decode("utf-8")
                sys.stderr.write("attempt-2: native headless started\\n")
                for ev in (
                    {"type": "session", "sessionId": "native-ses-1"},
                    {"type": "status", "phase": "step_start"},
                    {"type": "tool_call", "callId": "n1", "tool": "bash", "input": {"command": "pytest -q"}},
                    {"type": "tool_result", "callId": "n1", "status": "completed", "result": "3 passed\\n[exit code: 0]"},
                    {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}},
                    {"type": "final", "sessionId": "native-ses-1", "reason": {"kind": "completed"},
                     "text": "Native fallback report."},
                ):
                    print(json.dumps(ev), flush=True)
            """)
            proc, outdir = self.run_cli("dsh", tui, prompt="fallback task",
                                        env_extra={**native_env, "PATH": str(bin_dir)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("[info] dsh-tui run does not validate this DSH runtime; using native dsh headless",
                          proc.stdout)
            self.assertIn("[test] running", proc.stdout)
            raw_events = self.read(outdir, "events.jsonl")
            event_lines = [line for line in raw_events.splitlines() if line.strip()]
            self.assertEqual(len(event_lines), 7)
            self.assertEqual(json.loads(event_lines[0]), {
                "type": "error", "code": "ADAPTER_UNAVAILABLE", "message": "DSH runtime is not validated",
            })
            self.assertEqual(json.loads(event_lines[1]), {"type": "session", "sessionId": "native-ses-1"})
            self.assertTrue(all("schemaVersion" not in line for line in event_lines[1:]))
            self.assertEqual(json.loads(event_lines[-1])["type"], "final")
            self.assertEqual(self.read(outdir, "stderr.log"),
                             "attempt-1: dst rejected unvalidated runtime\n" + separator
                             + "attempt-2: native headless started\n")
            self.assertEqual(self.read(outdir, "out.md"), "Native fallback report.")
            self.assertEqual(self.read(outdir, "sid"), "native-ses-1\n")
            info = json.loads(self.read(outdir, "result.json"))
            self.assertEqual(info["status"], "success")
            self.assertEqual(info["steps"], 1)
            self.assertTrue(info["session_confirmed"])
            self.assertEqual(info["report_source"], "result")
            self.assertFalse((outdir / "failure.md").exists())

        with self.subTest(case="native-stderr-only-failure"):
            bin_dir = self.path("native-bin")
            bin_dir.mkdir()
            tui = self.write_mock("dsh", """
                sys.stdin.read()
                sys.stderr.write("attempt-1: DSH runtime not validated\\n")
                print(json.dumps({"type": "error", "code": "ADAPTER_UNAVAILABLE",
                                  "message": "DSH runtime is not validated"}), flush=True)
                sys.exit(3)
            """)
            self._write_native_dsh_mock(bin_dir, """
                sys.stdin.read()
                sys.stderr.write("attempt-2: native provider crashed\\n")
                sys.exit(1)
            """)
            proc, outdir = self.run_cli("dsh", tui, prompt="go",
                                        env_extra={**native_env, "PATH": str(bin_dir)})
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertEqual(self.read(outdir, "stderr.log"),
                             "attempt-1: DSH runtime not validated\n" + separator
                             + "attempt-2: native provider crashed\n")
            self.assertIn("ADAPTER_UNAVAILABLE", self.read(outdir, "events.jsonl"))
            failure = self.read(outdir, "failure.md")
            self.assertNotIn("fallback: native dsh headless", failure)
            self.assertIn("## 最后一条结构化错误或状态\n\n    （无）", failure)
            self.assertIn("attempt-1: DSH runtime not validated", failure)
            self.assertIn("--- dsh-tui run unavailable (exit 3), fallback to native dsh headless ---", failure)
            self.assertIn("attempt-2: native provider crashed", failure)
            info = json.loads(self.read(outdir, "result.json"))
            self.assertEqual(info["status"], "failed")
            self.assertEqual(info["exit_code"], 1)
            self.assertEqual(info["failure_kind"], "backend_error")
            self.assertFalse(info["report_complete"])

        with self.subTest(case="model-patch"):
            bin_dir = self.path("native-bin")
            bin_dir.mkdir()
            patch_copy = self.path("dsh-native-patch-path.txt")
            tui = self.write_mock("dsh", unavailable_tui)
            self._write_native_dsh_mock(bin_dir, """
                opts = sys.argv[1:]
                assert opts[:3] == ["--profile", "headless", "--patch"], opts
                assert opts[4:] == ["--", "--json", "--permission-mode", "danger-full-access", "-"], opts
                patch_path = opts[3]
                with open(patch_path, encoding="utf-8") as fh:
                    patch = json.load(fh)
                assert patch == [{"id": "agent-default-model", "config": {"provider": "kth", "model": "model"}}], patch
                with open(os.environ["MOCK_PATCH_PATH_COPY"], "w", encoding="utf-8") as fh:
                    fh.write(patch_path)
                sys.stdin.read()
                print(json.dumps({"type": "final", "sessionId": "native-ses-2",
                                  "reason": {"kind": "completed"}, "text": "Native model report."}), flush=True)
            """)
            proc, outdir = self.run_cli("dsh", tui, "-m", "kth/model", prompt="go", env_extra={
                **native_env, "PATH": str(bin_dir), "EXPECTED_TUI_PROVIDER": "kth", "EXPECTED_TUI_MODEL": "model",
                "MOCK_PATCH_PATH_COPY": str(patch_copy),
            })
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(self.read(outdir, "out.md"), "Native model report.")
            self.assertEqual(self.read(outdir, "sid"), "native-ses-2\n")
            self.assertFalse(pathlib.Path(patch_copy.read_text(encoding="utf-8")).exists())

        with self.subTest(case="review"):
            bin_dir = self.path("native-bin")
            bin_dir.mkdir()
            tui = self.write_mock("dsh", unavailable_tui)
            self._write_native_dsh_mock(bin_dir, """
                assert sys.argv[1:] == [
                    "--profile", "headless", "--", "--json", "--permission-mode", "read-only", "-",
                ], sys.argv
                assert "这是只读审查" in sys.stdin.buffer.read().decode("utf-8")
                print(json.dumps({"type": "final", "sessionId": "native-ses-3",
                                  "reason": {"kind": "completed"}, "text": "Review done."}), flush=True)
            """)
            proc, outdir = self.run_cli("dsh", tui, "--review", prompt="审查改动", env_extra={
                **native_env, "PATH": str(bin_dir), "EXPECTED_TUI_PERM": "read-only",
            })
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("mode=review protection=prompt", proc.stdout)
            self.assertIn("[info] dsh-tui run 未验证当前 DSH 版本，改用原生 dsh headless", proc.stdout)
            self.assertEqual(self.read(outdir, "out.md"), "Review done.")

        with self.subTest(case="after-session-no-fallback"):
            bin_dir = self.path("native-bin")
            bin_dir.mkdir()
            native_ran = self.path("native-ran")
            tui = self.write_mock("dsh", unavailable_tui)
            self._write_native_dsh_mock(bin_dir, """
                with open(os.environ["MOCK_NATIVE_RAN"], "w", encoding="utf-8") as fh:
                    fh.write("ran")
                raise AssertionError("native dsh must not run")
            """)
            proc, outdir = self.run_cli("dsh", tui, prompt="go", env_extra={
                **native_env, "PATH": str(bin_dir), "EMIT_SESSION_FIRST": "1",
                "MOCK_NATIVE_RAN": str(native_ran),
            })
            self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
            self.assertFalse(native_ran.exists())
            self.assertNotIn("[info]", proc.stdout)
            self.assertIn("[warn] dsh-TUI error: ADAPTER_UNAVAILABLE: DSH runtime is not validated", proc.stdout)
            self.assertIn("ADAPTER_UNAVAILABLE", self.read(outdir, "events.jsonl"))
            self.assertEqual(self.read(outdir, "sid"), "dsh-late-ses\n")
            info = json.loads(self.read(outdir, "result.json"))
            self.assertEqual(info["status"], "failed")
            self.assertEqual(info["exit_code"], 3)
            self.assertEqual(info["failure_kind"], "backend_error")

        with self.subTest(case="missing-native-dsh"):
            empty_bin = self.path("empty-bin")
            empty_bin.mkdir()
            empty_home = self.path("empty-home")
            empty_home.mkdir()
            tui = self.write_mock("dsh", unavailable_tui)
            with patch.object(dsh, "NATIVE_DSH_FALLBACK_BINS", (str(empty_home / ".local" / "bin" / "dsh"),)):
                proc, outdir = self.run_cli("dsh", tui, prompt="go", env_extra={
                    **native_env, "PATH": str(empty_bin), "HOME": str(empty_home),
                    "USERPROFILE": str(empty_home), "LOCALAPPDATA": str(empty_home), "APPDATA": str(empty_home),
                })
            self.assertEqual(proc.returncode, 127, proc.stdout + proc.stderr)
            self.assertEqual(self.read(outdir, "exit").strip(), "127")
            self.assertIn("找不到可执行文件 dsh", self.read(outdir, "stderr.log"))
            self.assertEqual(self.read(outdir, "events.jsonl"), "")
            self.assertIn("next=check CLI installation and PATH", proc.stdout)
            info = json.loads(self.read(outdir, "result.json"))
            self.assertEqual(info["exit_code"], 127)
            self.assertEqual(info["failure_kind"], "missing_binary")

    def test_dsh_recovers_after_non_completed_turn_end(self):
        mock = self.write_mock("dsh", """
            sys.stdin.read()
            for ev in json.loads(os.environ["MOCK_EVENTS"]):
                print(json.dumps(ev), flush=True)
        """)
        for label, first_reason, terminal in (
            ("max-tokens-result", {"kind": "max-tokens"},
             {"type": "result", "ok": True, "sessionId": "dsh-recover", "text": "recovered final"}),
            ("error-result", {"kind": "error", "error": {"code": "RATE_LIMIT", "message": "slow down"}},
             {"type": "result", "ok": True, "sessionId": "dsh-recover", "text": "recovered final"}),
            ("max-tokens-native-final", {"kind": "max-tokens"},
             {"type": "final", "sessionId": "dsh-recover", "reason": {"kind": "completed"}, "text": "recovered final"}),
        ):
            with self.subTest(label=label):
                events = [
                    {"type": "session", "sessionId": "dsh-recover"},
                    {"type": "status", "phase": "turn_start"},
                    {"type": "status", "phase": "step_start"},
                    {"type": "text", "text": "First turn progress."},
                    {"type": "tool_call", "callId": "r1", "tool": "bash", "input": {"command": "ls"}},
                    {"type": "status", "phase": "turn_end", "reason": first_reason},
                    {"type": "status", "phase": "turn_start"},
                    {"type": "status", "phase": "step_start"},
                    {"type": "text", "text": "recovered final"},
                    {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}},
                    terminal,
                ]
                proc, outdir = self.run_cli("dsh", mock, prompt="go",
                                            env_extra={"MOCK_EVENTS": json.dumps(events)})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("[warn] dsh-TUI error:", proc.stdout)
                self.assertEqual(self.read(outdir, "out.md"), "recovered final")
                self.assertFalse((outdir / "failure.md").exists())
                info = json.loads(self.read(outdir, "result.json"))
                self.assertEqual(info["status"], "success")
                self.assertEqual(info["exit_code"], 0)
                self.assertIsNone(info["failure_kind"])
                self.assertTrue(info["report_complete"])
                self.assertEqual(info["report_source"], "result")

    def test_dsh_structured_errors_and_missing_report_fail(self):
        mock = self.write_mock("dsh", """
            sys.stdin.read()
            for ev in json.loads(os.environ["MOCK_EVENTS"]):
                print(json.dumps(ev), flush=True)
            sys.exit(int(os.environ["MOCK_EXIT"]))
        """)
        for label, events, exit_code, expected_kind, checks in (
            ("turn-end-auth-error", [
                {"type": "status", "phase": "turn_end", "reason": {
                    "kind": "error", "error": {"code": "INVALID_CREDENTIAL", "message": "bad key"}}},
                {"type": "error", "code": "TASK_FAILED", "message": "Task failed"},
                {"type": "error", "code": "TASK_FAILED", "message": "Task failed"},
            ], 1, "backend_error", {
                "failure": ("    error: INVALID_CREDENTIAL: bad key", "检查 dsh-TUI 所选模型的提供商认证和连接"),
                "not_in_failure": ("    TASK_FAILED",),
                "stdout": ("next=check provider authentication and connection",),
            }),
            ("result-task-failed-preserves-turn-end-auth-error", [
                {"type": "status", "phase": "turn_end", "reason": {
                    "kind": "error", "error": {"code": "INVALID_CREDENTIAL", "message": "bad key"}}},
                {"type": "result", "ok": False, "error": {"code": "TASK_FAILED", "message": "Task failed"}},
            ], 1, "backend_error", {
                "failure": ("    error: INVALID_CREDENTIAL: bad key", "检查 dsh-TUI 所选模型的提供商认证和连接"),
                "not_in_failure": ("    TASK_FAILED",),
                "stdout": ("next=check provider authentication and connection",),
                "out_md": "",
                "report_source": None,
            }),
            ("blank-result", [
                {"type": "session", "sessionId": "dsh-blank"},
                {"type": "result", "ok": True, "sessionId": "dsh-blank", "text": "  \n\t "},
            ], 0, "missing_report", {
                "failure": ("dsh-TUI did not return a complete final answer",),
                "stdout": ("missing final report",),
                "out_md": "",
                "report_source": None,
            }),
            ("intermediate-text-without-result", [
                {"type": "session", "sessionId": "dsh-partial"},
                {"type": "status", "phase": "step_start"},
                {"type": "text", "text": "Still investigating the code."},
                {"type": "tool_call", "callId": "c1", "tool": "bash", "input": {"command": "ls"}},
                {"type": "text", "text": "Halfway through."},
                {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}},
            ], 0, "missing_report", {
                "failure": ("dsh-TUI did not return a complete final answer",),
                "stdout": ("[note] Still investigating the code.", "missing final report"),
                "out_md": "Halfway through.",
                "not_in_out_md": ("Still investigating the code.",),
                "report_source": "partial",
            }),
            ("two-notes-then-error", [
                {"type": "session", "sessionId": "dsh-two-notes"},
                {"type": "status", "phase": "step_start"},
                {"type": "text", "text": "First progress note."},
                {"type": "tool_call", "callId": "n1", "tool": "bash", "input": {"command": "ls"}},
                {"type": "text", "text": "Second progress note."},
                {"type": "tool_call", "callId": "n2", "tool": "read", "input": {"file_path": "a.py"}},
                {"type": "error", "code": "E_BOOM", "message": "crashed"},
            ], 1, "backend_error", {
                "failure": ("    E_BOOM: crashed",),
                "stdout": ("[note] First progress note.", "[note] Second progress note."),
                "out_md": "Second progress note.",
                "not_in_out_md": ("First progress note.",),
                "report_source": "partial",
            }),
            ("native-final-error-exit-zero", [
                {"type": "session", "sessionId": "dsh-final-err"},
                {"type": "final", "sessionId": "dsh-final-err",
                 "reason": {"kind": "error", "error": {"code": "PROVIDER_NOT_FOUND", "message": "no such provider"}},
                 "text": "ignored text"},
            ], 0, "backend_error", {
                "failure": ("    error: PROVIDER_NOT_FOUND: no such provider",),
                "stdout": ("next=check provider authentication and connection",),
                "out_md": "",
                "report_source": None,
            }),
            ("native-final-null-reason", [
                {"type": "session", "sessionId": "dsh-null-reason"},
                {"type": "final", "sessionId": "dsh-null-reason", "reason": None, "text": "premature text"},
            ], 0, "backend_error", {
                "failure": ("    final: missing completed reason",),
                "stdout": ("[warn] dsh-TUI error: final: missing completed reason",),
                "out_md": "",
                "report_source": None,
            }),
            ("native-final-missing-reason", [
                {"type": "final", "sessionId": "dsh-no-reason", "text": "premature text"},
            ], 0, "backend_error", {
                "failure": ("    final: missing completed reason",),
                "stdout": ("[warn] dsh-TUI error: final: missing completed reason",),
                "out_md": "",
                "report_source": None,
            }),
            ("failing-result-after-completed", [
                {"type": "session", "sessionId": "dsh-stale-result"},
                {"type": "result", "ok": True, "sessionId": "dsh-stale-result", "text": "stale report"},
                {"type": "result", "ok": False, "sessionId": "dsh-stale-result",
                 "error": {"code": "TASK_FAILED", "message": "late failure"}},
            ], 0, "backend_error", {
                "failure": ("    TASK_FAILED: late failure",),
                "stdout": ("[warn] dsh-TUI error: TASK_FAILED: late failure",),
                "out_md": "",
                "not_in_out_md": ("stale report",),
                "report_source": None,
            }),
            ("failing-final-after-completed", [
                {"type": "session", "sessionId": "dsh-stale-final"},
                {"type": "final", "sessionId": "dsh-stale-final",
                 "reason": {"kind": "completed"}, "text": "stale native report"},
                {"type": "final", "sessionId": "dsh-stale-final",
                 "reason": {"kind": "error", "error": {"code": "E_LATE", "message": "late abort"}},
                 "text": "ignored"},
            ], 0, "backend_error", {
                "failure": ("    error: E_LATE: late abort",),
                "stdout": ("[warn] dsh-TUI error: error: E_LATE: late abort",),
                "out_md": "",
                "not_in_out_md": ("stale native report",),
                "report_source": None,
            }),
        ):
            with self.subTest(label=label):
                proc, outdir = self.run_cli("dsh", mock, prompt="go", env_extra={
                    "MOCK_EVENTS": json.dumps(events), "MOCK_EXIT": str(exit_code),
                })
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                info = json.loads(self.read(outdir, "result.json"))
                self.assertEqual(info["exit_code"], 1)
                self.assertEqual(info["status"], "failed")
                self.assertEqual(info["failure_kind"], expected_kind)
                self.assertFalse(info["report_complete"])
                if "report_source" in checks:
                    self.assertEqual(info["report_source"], checks["report_source"])
                if "out_md" in checks:
                    out_md = self.read(outdir, "out.md")
                    self.assertEqual(out_md, checks["out_md"])
                    for text in checks.get("not_in_out_md", ()):
                        self.assertNotIn(text, out_md)
                failure = self.read(outdir, "failure.md")
                for text in checks["failure"]:
                    self.assertIn(text, failure)
                for text in checks.get("not_in_failure", ()):
                    self.assertNotIn(text, failure)
                for text in checks["stdout"]:
                    self.assertIn(text, proc.stdout)

    def test_dsh_doctor_probes_version_and_strips_nested_env(self):
        nested = {
            "DSH_SESSION_ID": "parent-dsh-sid",
            "DSH_PTY_SESSION_ID": "parent-pty",
            "DSH_SHELL": "1",
            "DSH_PROFILE": "parent-profile",
            "DSH_PROFILE_DIR": "/tmp/parent-profile",
            "DSH_TUI_RESUME_SESSION": "parent-resume-sid",
            "DSH_TUI_BACKEND": "parent-backend",
            "DSH_TUI_PRESET": "parent-preset",
            "DSH_TUI_PROFILE": "parent-tui-profile",
            "DSH_TUI_WORKSPACE_TARGET": "parent-workspace",
            "DSH_TUI_RESTART_CHILD": "1",
        }
        mock = self.write_mock("dsh", """
            assert sys.argv[1:] == ["--version"], sys.argv
            for key in os.environ["EXPECTED_STRIPPED"].split(","):
                assert key not in os.environ, key
            assert os.environ["DSH_HOME"] == "/tmp/dsh-home"
            assert os.environ["DSH_TUI_CLI_DSH_BIN"] == "/tmp/dsh-cli.js"
            print("@deepseek-harness-tui/dsh-tui 0.21.3 (launcher)")
        """)
        for binary in (mock, self.path("missing-dsh")):
            with self.subTest(binary=binary):
                proc = self.run_argv("dsh", binary, ["--doctor"], env_extra={
                    **nested,
                    "EXPECTED_STRIPPED": ",".join(nested),
                    "DSH_HOME": "/tmp/dsh-home",
                    "DSH_TUI_CLI_DSH_BIN": "/tmp/dsh-cli.js",
                })
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("dsh-TUI · 已启用 · include_user_config: 保留", proc.stdout)
                self.assertIn("DSH_SESSION_ID", proc.stdout)
                self.assertIn("DSH_TUI_RESUME_SESSION", proc.stdout)
                self.assertNotIn("parent-dsh-sid", proc.stdout)
                self.assertNotIn("parent-resume-sid", proc.stdout)
                self.assertNotIn("DSH_HOME", proc.stdout)
                if binary == mock:
                    self.assertIn(f"{mock} · @deepseek-harness-tui/dsh-tui 0.21.3 (launcher)", proc.stdout)
                else:
                    self.assertIn("请安装 dsh-TUI CLI", proc.stdout)
                    self.assertIn("AGENT_WORKER_DSH_BIN", proc.stdout)

    # ------------------------------------------------------------------ minimax

    def test_minimax_exec_stream_progress_stage_report_and_options(self):
        argv_file = self.path("minimax-argv.json")
        prompt_file = self.path("minimax-prompt.txt")
        mock = self.write_mock("minimax", """
            argv = sys.argv[1:]
            prompt = sys.stdin.buffer.read().decode("utf-8")
            with open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8") as fh:
                fh.write(prompt)
            out_path = argv[argv.index("-o") + 1]
            sid = "mvs_test_123"
            events = [
                {"type": "exec.started", "sessionId": sid},
                {"type": "session.started", "sessionId": sid},
                {"type": "item.completed", "sessionId": sid, "item": {"id": "m1", "type": "agent_message", "content": "先检查测试并修改目标文件。"}},
                {"type": "item.started", "sessionId": sid, "item": {"id": "t_run", "type": "tool_call", "toolCall": {"id": "t_run", "name": "run_code", "status": 4}}},
                {"type": "item.updated", "sessionId": sid, "item": {"id": "t_run", "type": "tool_call", "toolCall": {"id": "t_run", "name": "run_code", "status": 1, "input": {"code": "await tools.bash(...)"}}}},
                {"type": "item.started", "sessionId": sid, "item": {"id": "t_bash", "type": "tool_call", "toolCall": {"id": "t_bash", "parentToolCallId": "t_run", "name": "bash", "status": 1, "input": {"command": "pytest tests/test_demo.py"}}}},
                {"type": "item.completed", "sessionId": sid, "item": {"id": "t_bash", "type": "tool_call", "toolCall": {"id": "t_bash", "parentToolCallId": "t_run", "name": "bash", "status": 2, "input": {"command": "pytest tests/test_demo.py"}, "output": {"details": {"execution": {"exitCode": 1}}}}}},
                {"type": "item.started", "sessionId": sid, "item": {"id": "t_edit", "type": "tool_call", "toolCall": {"id": "t_edit", "name": "edit", "status": 1, "input": {"file_path": os.path.join(os.getcwd(), "src/app.py")}}}},
                {"type": "item.completed", "sessionId": sid, "item": {"id": "t_edit", "type": "tool_call", "toolCall": {"id": "t_edit", "name": "edit", "status": 2, "input": {"file_path": os.path.join(os.getcwd(), "src/app.py")}}}},
                {"type": "item.completed", "sessionId": sid, "item": {"id": "t_sub", "type": "tool_call", "toolCall": {"id": "t_sub", "name": "subagent", "status": 2, "input": {"description": "check edge cases"}}}},
                {"type": "item.completed", "sessionId": sid, "item": {"id": "m2", "type": "agent_message", "content": "Final stream report"}},
                {"type": "turn.completed", "sessionId": sid},
                {"type": "exec.completed", "sessionId": sid, "result": {"status": "succeeded", "sessionId": sid, "output": "Final stream report"}},
            ]
            for ev in events:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write("# Final Stage Report\\nAll fixed.")
        """)
        env = {"MOCK_ARGV": str(argv_file), "MOCK_PROMPT_COPY": str(prompt_file)}
        proc, outdir = self.run_cli("minimax", mock, "-m", "minimax/MiniMax-M4", prompt="修复 demo 测试", env_extra=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[0], "exec")
        self.assertEqual(argv[argv.index("--prompt-mode") + 1], "coding")
        self.assertEqual(argv[argv.index("--permission") + 1], "full")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertEqual(argv[argv.index("--model") + 1], "minimax/MiniMax-M4")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--input") + 1], "-")
        self.assertEqual(self.read(outdir, "sid").strip(), "mvs_test_123")
        self.assertEqual(self.read(outdir, "out.md"), "# Final Stage Report\nAll fixed.")
        self.assertIn("[start] minimax minimax/MiniMax-M4 (medium)", proc.stdout)
        self.assertIn("[note] 先检查测试并修改目标文件。", proc.stdout)
        self.assertIn("[test] running", proc.stdout)
        self.assertIn("[warn] test failed (exit=1), fixing...", proc.stdout)
        self.assertIn(f"[edit] {pathlib.Path('src', 'app.py')}", proc.stdout)
        self.assertIn("[agent] check edge cases", proc.stdout)
        self.assertIn("steps=4", proc.stdout)
        self.assertEqual(list(outdir.glob(".out.stage.*")), [])

    def test_minimax_failure_status_and_partial_delta_excerpt_and_fallback_report(self):
        # Fallback to exec.completed output when -o file is absent
        mock_ok = self.write_mock("minimax", """
            print(json.dumps({"type": "session.started", "sessionId": "mvs_fb"}))
            print(json.dumps({"type": "exec.completed", "sessionId": "mvs_fb", "result": {"status": "succeeded", "sessionId": "mvs_fb", "output": "Fallback final text"}}))
        """)
        proc_ok, out_ok = self.run_cli("minimax", mock_ok, "--review", prompt="review this")
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertIn("(high) mode=review protection=prompt", proc_ok.stdout)
        self.assertEqual(self.read(out_ok, "out.md"), "Fallback final text")

        # Non-succeeded exec.completed fails even on exit 0 and records delta excerpt in failure.md
        mock_fail = self.write_mock("minimax", """
            print(json.dumps({"type": "session.started", "sessionId": "mvs_err"}))
            print(json.dumps({"type": "item.started", "sessionId": "mvs_err", "item": {"id": "p1", "type": "agent_message", "contentDelta": "partial progress "}}))
            print(json.dumps({"type": "item.updated", "sessionId": "mvs_err", "item": {"id": "p1", "type": "agent_message", "contentDelta": "before limit"}}))
            print(json.dumps({"type": "exec.completed", "sessionId": "mvs_err", "result": {"status": "limit_exceeded", "sessionId": "mvs_err", "error": {"message": "max steps reached"}}}))
        """)
        proc_fail, out_fail = self.run_cli("minimax", mock_fail, prompt="fix bug")
        self.assertEqual(proc_fail.returncode, 1)
        failure = self.read(out_fail, "failure.md")
        self.assertIn("limit_exceeded", failure)
        self.assertIn("max steps reached", failure)
        self.assertIn("partial progress before limit", failure)

    def test_minimax_sqlite_startup_retry_preserves_both_attempts(self):
        mock = self.write_mock("minimax", """
            assert sys.stdin.read() == "go"
            if not os.path.exists("attempt"):
                open("attempt","w").close()
                print("first attempt", file=sys.stderr)
                print(json.dumps({"type":"exec.completed","result":{"status":"failed",
                      "error":{"code":"SQLITE_BUSY","message":"open failed"}}}))
                sys.exit(4)
            print("second attempt", file=sys.stderr)
            print(json.dumps({"type":"exec.completed","result":{"status":"succeeded","output":"recovered"}}))
        """)
        with patch.object(minimax.time, "sleep"):
            proc, out = self.run_cli("minimax", mock, prompt="go")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = json.loads(self.read(out, "result.json"))
        self.assertTrue(info["startup_busy"] and info["startup_retried"])
        self.assertIsNone(info["failure_kind"])
        self.assertEqual(self.read(out, "out.md"), "recovered")
        self.assertIn("[info] MiniMax SQLite busy, retry in", proc.stdout)
        self.assertIn("first attempt", self.read(out, "stderr.log"))
        self.assertIn("second attempt", self.read(out, "stderr.log"))
        self.assertIn("SQLITE_BUSY", self.read(out, "events.jsonl"))
        self.assertEqual(len(self.read(out, "events.jsonl").splitlines()), 2)

    def test_minimax_repeated_lock_stops_after_second_launch(self):
        mock = self.write_mock("minimax", """
            print("database is locked", file=sys.stderr)
            sys.exit(4)
        """)
        with patch.object(minimax.time, "sleep"):
            proc, out = self.run_cli("minimax", mock, prompt="go")
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertEqual(self.read(out, "stderr.log").count("database is locked"), 2)
        self.assertEqual(json.loads(self.read(out, "result.json"))["failure_kind"], "startup_busy")
        self.assertIn("已重试一次", self.read(out, "failure.md"))

    def test_minimax_no_replay_after_work_session_resume_or_unrelated_failure(self):
        for event, flags, code, error in (
            ({"type":"item.started", "item":{"type":"tool_call"}}, [], 4, "SQLITE_BUSY"),
            ({"type":"session.started", "sessionId":"sid"}, [], 4, "SQLITE_LOCKED"),
            ({"type":"exec.completed", "result":{"sessionId":"sid","status":"failed"}}, [], 4, "SQLITE_BUSY"),
            ({}, ["--resume", "old"], 4, "database is locked"),
            ({}, [], 4, "server busy, account locked"),
            ({}, [], 3, "SQLITE_BUSY"),
        ):
            with self.subTest(event=event, flags=flags, code=code, error=error):
                mock = self.write_mock("minimax", f"""
                    print(json.dumps({event!r}))
                    print({error!r}, file=sys.stderr)
                    sys.exit({code})
                """)
                proc, out = self.run_cli("minimax", mock, *flags, prompt="go")
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertFalse(json.loads(self.read(out, "result.json"))["startup_retried"])
                self.assertEqual(len(self.read(out, "events.jsonl").splitlines()), 1)

    def test_minimax_rejects_fork_and_ephemeral(self):
        mock = self.write_mock("minimax", "")
        fork_proc = self.run_argv("minimax", mock, ["--fork", "mvs_123", "hi"])
        self.assertNotEqual(fork_proc.returncode, 0)
        self.assertIn("does not support --fork", fork_proc.stderr)
        eph_proc = self.run_argv("minimax", mock, ["--ephemeral", "hi"])
        self.assertNotEqual(eph_proc.returncode, 0)
        self.assertIn("does not support --ephemeral", eph_proc.stderr)

    # ------------------------------------------------------------------ devin

    def test_devin_prefers_latest_sqlite_main_chain_report_over_stdout(self):
        db = self.init_devin_db()
        outdir = self.path("devin-out")
        argv_file = self.dir / "devin-argv.json"
        copy_file = self.dir / "devin-prompt-copy.txt"
        node1 = tool_node("a.py", text="检查中")
        node2 = tool_node("b.py", text="继续")
        mock = self.write_mock("devin", f"""
            argv = sys.argv[1:]
            prompt_path = argv[argv.index("--prompt-file") + 1]
            open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8").write(open(prompt_path, encoding="utf-8").read())
            db = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            repo = os.path.realpath(os.getcwd())
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", ("sess-devin", repo, time.time(), "n1"))
            user = json.dumps({{"role": "user", "content": prompt_path}})
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("u", None, "sess-devin", user))
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n1", "u", "sess-devin", {node1!r}))
            db.commit()
            sid_path = os.path.join(os.environ["MOCK_OUTDIR"], "sid")
            deadline = time.monotonic() + 5
            while not os.path.exists(sid_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert os.path.exists(sid_path), "prompt-file reference did not confirm the session live"
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n2", "n1", "sess-devin", {node2!r}))
            for key, parent, content in (
                ("previous", "n2", "previous answer"),
                ("final", "previous", [{{"type": "thinking", "thinking": "private"}},
                                       {{"type": "text", "text": "\\x1b[31mDB answer\\x1b[0m"}}, "\\nsecond line",
                                       {{"type": "text", "text": None}}]),
                ("after", "final", "   "),
                ("branch", "n2", "discarded branch answer"),
            ):
                message = json.dumps({{"role": "assistant", "content": content}})
                db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", (key, parent, "sess-devin", message))
            for key, parent, message in (
                ("comment", "after", {{"role": "assistant", "content": "commentary", "phase": "commentary"}}),
                ("context", "comment", {{"role": "user", "content": "injected model context",
                                          "metadata": {{"is_user_input": None}}}}),
            ):
                db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", (key, parent, "sess-devin", json.dumps(message)))
            db.execute("UPDATE sessions SET main_chain_id = ? WHERE id = ?", ("context", "sess-devin"))
            db.commit()
            db.close()
            sys.stdout.buffer.write(b"devin final\\r\\nsecond line")
            sys.stdout.buffer.flush()
        """)
        with patch.object(devin, "DEVIN_POLL_INTERVAL", 0.02):
            proc, outdir = self.run_cli(
                "devin",
                mock,
                prompt="do devin",
                outdir=outdir,
                env_extra={
                    "AGENT_WORKER_DEVIN_DB": str(db),
                    "MOCK_ARGV": str(argv_file),
                    "MOCK_OUTDIR": str(outdir),
                    "MOCK_PROMPT_COPY": str(copy_file),
                },
                timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((outdir / "out.md").read_bytes(), b"DB answer\nsecond line")
        self.assertEqual(self.read(outdir, "sid").strip(), "sess-devin")
        self.assertEqual(json.loads(self.read(outdir, "result.json"))["report_source"], "sqlite")
        events = self.read(outdir, "events.jsonl")
        self.assertIn("a.py", events)
        self.assertIn("b.py", events)
        self.assertNotIn("discarded branch answer", events)
        self.assertNotIn("回退", proc.stderr)
        self.assertIn("[note] 检查中", proc.stdout)
        self.assertIn("[edit] a.py", proc.stdout)
        self.assertIn("[edit] b.py", proc.stdout)
        self.assertIn("steps=2", proc.stdout)
        self.assertIn("[注：", copy_file.read_text(encoding="utf-8"))
        self.assertEqual(list(outdir.glob(".prompt.*")), [])
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dangerous")
        self.assertIn("--prompt-file", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "swe-2-1-high")

    def test_devin_failure_excerpt_uses_only_current_turn_progress(self):
        for prompt, expected in (("go", "即将运行测试"), ("other task", "stdout tail")):
            with self.subTest(prompt=prompt):
                db = self.init_devin_db()
                mock = self.write_mock("devin", f"""
                    db = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
                    with db:
                        db.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                                   ("sid", os.path.realpath(os.getcwd()), time.time(), "tool"))
                        db.executemany("INSERT INTO message_nodes VALUES (?,?,?,?)", [
                            ("user", None, "sid", json.dumps({{"role": "user", "content": {prompt!r}}})),
                            ("tool", "user", "sid", {tool_node("test.py", text="即将运行测试")!r}),
                        ])
                    db.close()
                    print("stdout first line")
                    print("stdout tail")
                    sys.exit(4)
                """)
                proc, outdir = self.run_cli("devin", mock, prompt="go", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)})
                self.assertEqual(proc.returncode, 4, proc.stderr)
                self.assertEqual(self.read(outdir, "out.md").splitlines(), ["stdout first line", "stdout tail"])
                excerpt = self.read(outdir, "failure.md").split("## 中断前最后输出摘录\n\n")[1]
                self.assertEqual(excerpt, f"    {expected}\n")

    def test_devin_stdout_fallback_strips_ansi_and_explains_why(self):
        for mode, reason in (("missing", "会话数据库不可用"), ("empty", "主链中未找到最终文本")):
            with self.subTest(mode=mode):
                db = self.init_devin_db() if mode == "empty" else self.dir / "missing.db"
                mock = self.write_mock("devin", f"""
                    if {mode == 'empty'}:
                        db = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
                        db.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                                   ("session", os.path.realpath(os.getcwd()), time.time(), "empty"))
                        db.executemany("INSERT INTO message_nodes VALUES (?,?,?,?)", [
                            ("user", None, "session", json.dumps({{"role": "user", "content": "go"}})),
                            ("empty", "user", "session", json.dumps({{"role": "assistant", "content": " "}})),
                        ])
                        db.commit()
                        db.close()
                    sys.stdout.buffer.write(b"\\x1b[31mclean\\x1b[0m\\r\\n\\x1b]0;window title\\x07"
                                            b"\\x1bPcontrol payload\\x1b\\\\\\x1b(Breport")
                """)
                proc, outdir = self.run_cli("devin", mock, prompt="go", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual((outdir / "out.md").read_bytes(), b"clean\r\nreport")
                self.assertIn(reason, proc.stderr)
                self.assertIn(reason, self.read(outdir, "stderr.log"))

    def test_devin_ignores_preexisting_sessions(self):
        db = self.init_devin_db()
        repo = os.path.realpath(str(self.repo))
        old_node = tool_node("old_file.py", text="旧会话")
        conn = sqlite3.connect(str(db))
        conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", ("sess-old", repo, time.time(), "o1"))
        conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("o1", None, "sess-old", old_node))
        conn.commit()
        conn.close()
        new_node = tool_node("new_file.py", text="新会话")
        mock = self.write_mock("devin", f"""
            db = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            repo = os.path.realpath(os.getcwd())
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", ("sess-new", repo, time.time(), "n1"))
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("u", None, "sess-new", json.dumps({{"role": "user", "content": "go"}})))
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n1", "u", "sess-new", {new_node!r}))
            db.commit()
            db.close()
            sys.stdout.write("new report")
            sys.stdout.flush()
        """)
        proc, outdir = self.run_cli(
            "devin", mock, prompt="go", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)}, timeout=30
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "sid").strip(), "sess-new")
        self.assertIn("new_file.py", proc.stdout)
        self.assertNotIn("old_file.py", proc.stdout)
        self.assertNotIn("旧会话", proc.stdout)
        self.assertIn("steps=1", proc.stdout)

    def test_devin_main_chain_branch_excluded(self):
        db = self.init_devin_db()
        branch = tool_node("zz_branch.py", text="分支")
        main = tool_node("aaa_main.py", text="主链")
        mock = self.write_mock("devin", f"""
            db = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            repo = os.path.realpath(os.getcwd())
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)", ("sess-tree", repo, time.time(), "n3"))
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n1", None, "sess-tree", json.dumps({{"role": "user", "content": "go"}})))
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n2", "n1", "sess-tree", {branch!r}))
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n3", "n1", "sess-tree", {main!r}))
            db.commit()
            db.close()
            sys.stdout.write("tree report")
            sys.stdout.flush()
        """)
        proc, outdir = self.run_cli(
            "devin", mock, prompt="go", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)}, timeout=30
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("aaa_main.py", proc.stdout)
        self.assertNotIn("zz_branch.py", proc.stdout)
        self.assertIn("steps=1", proc.stdout)
        events = self.read(outdir, "events.jsonl")
        self.assertIn("aaa_main.py", events)
        self.assertNotIn("zz_branch.py", events)

    def test_devin_discards_unconfirmed_events_when_second_session_appears(self):
        db = self.init_devin_db()
        first = tool_node("other.py")
        second = tool_node("local.py")
        mock = self.write_mock("devin", f"""
            conn = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            repo = os.path.realpath(os.getcwd())
            user = json.dumps({{"role": "user", "content": "same prompt"}})
            for sid, chat in (("other", {first!r}), ("local", {second!r})):
                conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", (sid, repo, time.time(), "tool"))
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("user", None, sid, user))
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("tool", "user", sid, chat))
                conn.commit()
                if sid == "other":
                    time.sleep(0.25)
            conn.close()
            print("stdout-only report", end="")
        """)
        with patch.object(devin, "DEVIN_POLL_INTERVAL", 0.05):
            proc, outdir = self.run_cli(
                "devin", mock, prompt="same prompt", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "stdout-only report")
        self.assertFalse((outdir / "sid").exists())
        self.assertEqual(self.read(outdir, "events.jsonl"), "")
        self.assertIn("无法确定本次会话归属", proc.stderr)
        self.assertNotIn("other.py", proc.stdout)
        self.assertNotIn("local.py", proc.stdout)

    def test_devin_matches_prompt_only_on_confirmed_main_chain(self):
        db = self.init_devin_db()
        mock = self.write_mock("devin", """
            prompt_path = sys.argv[sys.argv.index("--prompt-file") + 1]
            conn = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            repo = os.path.realpath(os.getcwd())
            with conn:
                for sid, prompt, answer in (("mine", "go", "my result"), ("other", "different", "other result")):
                    conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", (sid, repo, time.time(), "answer"))
                    conn.executemany("INSERT INTO message_nodes VALUES (?,?,?,?)", [
                        ("user", None, sid, json.dumps({"role": "user", "content": prompt})),
                        ("answer", "user", sid, json.dumps({"role": "assistant", "content": answer})),
                    ])
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)",
                             ("branch", "user", "other", json.dumps({"role": "user", "content": prompt_path})))
            print("stdout fallback", end="")
        """)
        proc, outdir = self.run_cli("devin", mock, prompt="go", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "sid").strip(), "mine")
        self.assertEqual(self.read(outdir, "out.md"), "my result")
        self.assertNotIn("other result", self.read(outdir, "events.jsonl"))

    def test_devin_rejects_mismatched_prompt_or_stale_session(self):
        for age, user in ((0, "someone else's prompt"), (60, "go"), (0, None)):
            with self.subTest(age=age, user=user):
                db = self.init_devin_db()
                mock = self.write_mock("devin", f"""
                    conn = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
                    with conn:
                        conn.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                                     ("other", os.path.realpath(os.getcwd()), time.time() - {age}, "tail"))
                        if {user is not None}:
                            u = json.dumps({{"role": "user", "content": {user!r}}})
                            conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("tail", None, "other", u))
                        else:
                            a = json.dumps({{"role": "assistant", "content": "orphan", "tool_calls": []}})
                            conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("tail", None, "other", a))
                    print("stdout-only report", end="")
                """)
                proc, outdir = self.run_cli(
                    "devin", mock, prompt="go", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.read(outdir, "out.md"), "stdout-only report")
                self.assertFalse((outdir / "sid").exists())
                self.assertEqual(self.read(outdir, "events.jsonl"), "")

    def test_devin_locked_prompt_file_survives_later_concurrent_session(self):
        db = self.init_devin_db()
        outdir = self.path("devin-out")
        node1 = tool_node("first.py", text="第一阶段")
        node2 = tool_node("second.py", text="第二阶段")
        other_node = tool_node("intruder.py", text="隔壁会话")
        mock = self.write_mock("devin", f"""
            argv = sys.argv[1:]
            prompt_path = argv[argv.index("--prompt-file") + 1]
            conn = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            repo = os.path.realpath(os.getcwd())
            with conn:
                conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", ("mine", repo, time.time(), "n1"))
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)",
                             ("u", None, "mine", json.dumps({{"role": "user", "content": prompt_path}})))
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n1", "u", "mine", {node1!r}))
            sid_path = os.path.join(os.environ["MOCK_OUTDIR"], "sid")
            deadline = time.monotonic() + 5
            while not os.path.exists(sid_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            with conn:
                conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", ("other", repo, time.time(), "o1"))
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("o1", None, "other", {other_node!r}))
                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n2", "n1", "mine", {node2!r}))
                conn.execute("UPDATE sessions SET main_chain_id = ? WHERE id = ?", ("n2", "mine"))
            conn.close()
            print("locked ok", end="")
        """)
        with patch.object(devin, "DEVIN_POLL_INTERVAL", 0.02):
            proc, outdir = self.run_cli(
                "devin", mock, prompt="work", outdir=outdir,
                env_extra={"AGENT_WORKER_DEVIN_DB": str(db), "MOCK_OUTDIR": str(outdir)},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "sid").strip(), "mine")
        self.assertIn("first.py", proc.stdout)
        self.assertIn("second.py", proc.stdout)
        self.assertNotIn("intruder.py", proc.stdout)

    def test_devin_resume_skips_baseline_nodes(self):
        db = self.init_devin_db()
        sid = "sess-resume-123456"
        repo = os.path.realpath(str(self.repo))
        old_node = tool_node("history.py", text="历史")
        conn = sqlite3.connect(str(db))
        conn.execute("INSERT INTO sessions VALUES (?,?,?,?)", (sid, repo, time.time() - 60, "n1"))
        conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n1", None, sid, old_node))
        conn.commit()
        conn.close()
        new_node = tool_node("followup.py", text="新步骤")
        mock = self.write_mock("devin", f"""
            db = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
            db.execute("INSERT INTO message_nodes VALUES (?,?,?,?)", ("n2", "n1", {sid!r}, {new_node!r}))
            db.execute("UPDATE sessions SET main_chain_id = ? WHERE id = ?", ("n2", {sid!r}))
            db.commit()
            db.close()
            sys.stdout.write("resume report")
            sys.stdout.flush()
        """)
        proc, outdir = self.run_cli(
            "devin", mock, "--resume", "sess-resume-123", prompt="continue",
            env_extra={"AGENT_WORKER_DEVIN_DB": str(db)}, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "sid").strip(), sid)
        self.assertIn("followup.py", proc.stdout)
        self.assertNotIn("history.py", proc.stdout)
        self.assertIn("steps=1", proc.stdout)
        events = self.read(outdir, "events.jsonl")
        self.assertIn("followup.py", events)
        self.assertNotIn("history.py", events)

    def test_devin_resume_falls_back_when_main_chain_cannot_prove_current_answer(self):
        cases = (
            ("different prompt", [("someone else", [{"content": "another turn's answer"}])]),
            ("duplicate plain prompt", [("continue", [{"content": "first answer"}]),
                                        ("continue", [{"content": "second answer"}])]),
            ("tool call after progress", [("continue", [
                {"content": "I will first inspect this"},
                {"content": "tool text", "metadata": {"finish_reason": "tool_calls"}},
            ])]),
            ("tool result after progress", [("continue", [
                {"content": "I will first inspect this"},
                {"role": "tool", "content": "tool result"},
            ])]),
        )
        for label, turns in cases:
            with self.subTest(label=label):
                db = self.init_devin_db()
                sid = "resume-current"
                with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
                    conn.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                                 (sid, os.path.realpath(self.repo), time.time() - 60, "old"))
                    conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)",
                                 ("old", None, sid, '{"role":"assistant","content":"historical answer"}'))
                mock = self.write_mock("devin", f"""
                    conn = sqlite3.connect(os.environ["AGENT_WORKER_DEVIN_DB"])
                    sid = {sid!r}
                    parent = "old"
                    with conn:
                        for index, (prompt, replies) in enumerate({turns!r}):
                            user = f"user{{index}}"
                            conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)",
                                         (user, parent, sid, json.dumps({{"role": "user", "content": prompt}})))
                            parent = user
                            for position, reply in enumerate(replies):
                                key = f"reply{{index}}-{{position}}"
                                conn.execute("INSERT INTO message_nodes VALUES (?,?,?,?)",
                                             (key, parent, sid, json.dumps({{"role": "assistant", **reply}})))
                                parent = key
                        conn.execute("UPDATE sessions SET main_chain_id = ? WHERE id = ?", (parent, sid))
                    print("stdout fallback", end="")
                """)
                proc, outdir = self.run_cli(
                    "devin", mock, "--resume", sid, prompt="continue", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.read(outdir, "sid").strip(), sid)
                self.assertEqual(self.read(outdir, "out.md"), "stdout fallback")
                self.assertIn("主链中未找到最终文本", proc.stderr)
                self.assertNotIn("historical answer", self.read(outdir, "events.jsonl"))

    def test_devin_resume_does_not_record_unknown_or_ambiguous_sid(self):
        db = self.init_devin_db()
        with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
            conn.executemany("INSERT INTO sessions VALUES (?,?,?,?)", [
                (sid, os.path.realpath(self.repo), time.time() - 60, None) for sid in ("thread-a", "thread-b", "only-a")
            ])
        mock = self.write_mock("devin", 'print("stdout fallback", end="")')
        for sid in ("thread", "only%", "missing"):
            with self.subTest(sid=sid):
                proc, outdir = self.run_cli(
                    "devin", mock, "--resume", sid, prompt="continue", env_extra={"AGENT_WORKER_DEVIN_DB": str(db)},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertFalse((outdir / "sid").exists())
                self.assertEqual(self.read(outdir, "out.md"), "stdout fallback")

    # ------------------------------------------------------------ stream edges

    def test_utf8_multibyte_boundary_integrity(self):
        text = "多字节中文边界" * 3000
        line = json.dumps(
            {"type": "result", "session_id": "sess-u", "is_error": False, "result": text, "total_cost_usd": 0.0},
            ensure_ascii=False,
        ).encode("utf-8")
        mock = self.write_mock("claude", f"sys.stdout.buffer.write({line!r})\nsys.stdout.buffer.flush()\n")
        proc, outdir = self.run_cli("claude", mock, prompt="utf8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), text)
        self.assertGreater(len(line), 8192 * 4)

    def test_eof_line_without_trailing_newline(self):
        mock = self.write_mock("claude", """
            sys.stdout.write(json.dumps({"type": "result", "session_id": "s", "is_error": False, "result": "eof ok"}))
            sys.stdout.flush()
        """)
        proc, outdir = self.run_cli("claude", mock, prompt="eof")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "eof ok")

    def test_is_error_with_zero_exit_becomes_failure(self):
        mock = self.write_mock("claude", """
            print(json.dumps({"type": "result", "session_id": "s", "is_error": True, "result": "boom"}), flush=True)
        """)
        proc, outdir = self.run_cli("claude", mock, prompt="fail")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "1")
        self.assertIn("[fail] exit=1 ", proc.stdout)

    def test_large_prompt_to_failing_child_no_broken_pipe_crash(self):
        mock = self.write_mock("claude", "sys.exit(3)\n")
        proc, outdir = self.run_cli("claude", mock, stdin_text="A" * 120_000)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "3")
        self.assertNotIn("Traceback", proc.stderr)

    # ------------------------------------------------------- process lifecycle

    def test_grandchild_holding_stdout_does_not_hang(self):
        pid_file = self.dir / "grandchild.pid"
        grandchild = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(15)\n"
        mock = self.write_mock("claude", f"""
            p = subprocess.Popen([sys.executable, "-c", {grandchild!r}], stdout=sys.stdout)
            open({str(pid_file)!r}, "w").write(str(p.pid))
            sys.stdout.write(json.dumps({{"type": "result", "result": "leader done"}}))
            sys.stdout.flush()
        """)
        start = time.monotonic()
        with patch.object(runtime, "DRAIN_DEADLINE", 0.1), patch.object(runtime, "TERM_GRACE", 0.1):
            proc, _ = self.run_cli("claude", mock, prompt="go", timeout=20)
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(elapsed, 10.0)
        self.assert_pid_reaped(int(pid_file.read_text()))

    @unittest.skipIf(os.name == "nt", "POSIX process-group signal forwarding")
    def test_sigterm_kills_grandchild_surviving_leader(self):
        pid_file = self.dir / "grandchild.pid"
        cleanup_file = self.dir / "cleanup"
        grandchild = textwrap.dedent(f"""
            import os, signal, time
            signals = 0
            def term(*args):
                global signals
                signals += 1
                if signals == 2:
                    open({str(cleanup_file)!r}, "w").close()
            signal.signal(signal.SIGTERM, term)
            with open({str(pid_file)!r}, "w") as fh:
                fh.write(str(os.getpid()))
            time.sleep(60)
        """)
        mock = self.write_mock("claude", f"""
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            subprocess.Popen([sys.executable, "-c", {grandchild!r}], stdout=subprocess.DEVNULL)
            time.sleep(60)
        """)
        outdir = self.path("sigterm-out")
        cmd = [sys.executable, str(SCRIPT), "claude", "-C", str(self.repo), "-d", str(outdir), "go"]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            env=self.env_for("claude", mock),
        )
        reaped = False
        try:
            deadline = time.monotonic() + 10
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "grandchild never started")
            os.kill(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 4
            while not cleanup_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(cleanup_file.exists(), "the runner never entered group teardown")
            os.kill(proc.pid, signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=4)
            self.assertEqual(proc.returncode, 143, stderr)
            self.assertEqual(self.read(outdir, "exit"), "143\n")
            self.assertIn("[fail] exit=143 steps=0 status=canceled", stdout)
            self.assertIn("状态: 已取消", self.read(outdir, "failure.md"))
            self.assertEqual(json.loads(self.read(outdir, "result.json"))["status"], "canceled")
            self.assertIn(f" log={outdir / 'stderr.log'}", stdout)
            self.assert_pid_reaped(int(pid_file.read_text()))
            reaped = True
        finally:
            if not reaped and pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    # ------------------------------------------------------------------ paths

    def test_relative_out_dir_with_devin(self):
        copy_file = self.dir / "devin-relative-prompt.txt"
        mock = self.write_mock("devin", """
            argv = sys.argv[1:]
            path = argv[argv.index("--prompt-file") + 1]
            try:
                data = open(path, encoding="utf-8").read()
            except Exception as exc:
                data = "READ-ERROR:" + str(exc)
            open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8").write(data)
            sys.stdout.write("relative ok")
            sys.stdout.flush()
        """)
        proc, outdir = self.run_cli(
            "devin", mock, prompt="rel", cwd=self.dir, outdir="relative-out",
            env_extra={"MOCK_PROMPT_COPY": str(copy_file), "AGENT_WORKER_DEVIN_DB": str(self.dir / "none.db")},
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.dir / "relative-out").is_dir())
        copied = copy_file.read_text(encoding="utf-8")
        self.assertNotIn("READ-ERROR", copied)
        self.assertIn("[注：", copied)

    def test_relative_out_dir_with_kimi(self):
        copy_file = self.dir / "kimi-relative-prompt.md"
        mock = self.write_mock("kimi", """
            argv = sys.argv[1:]
            prompt = argv[argv.index("-p") + 1]
            path = prompt.split(" from ", 1)[1].split(" and execute", 1)[0]
            try:
                data = open(path, encoding="utf-8").read()
            except Exception as exc:
                data = "READ-ERROR:" + str(exc)
            open(os.environ["MOCK_PROMPT_COPY"], "w", encoding="utf-8").write(data)
            print(json.dumps({"role": "assistant", "content": "rel kimi ok", "tool_calls": []}), flush=True)
        """)
        proc, outdir = self.run_cli(
            "kimi", mock, stdin_text="长" * 64000, cwd=self.dir, outdir="relative-kimi",
            env_extra={"MOCK_PROMPT_COPY": str(copy_file)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        copied = copy_file.read_text(encoding="utf-8")
        self.assertNotIn("READ-ERROR", copied)
        self.assertGreater(len(copied.encode("utf-8")), 96_000)

    # ------------------------------------------------------------- validation

    def test_intermixed_options_after_prompt(self):
        mock = self.write_mock("claude", """
            print(json.dumps({"type": "result", "session_id": "s", "is_error": False, "result": "intermixed ok"}), flush=True)
        """)
        outdir = self.path("intermixed")
        proc = self.run_argv(
            "claude", mock, ["go", "-C", str(self.repo), "-d", str(outdir)],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.read(outdir, "out.md"), "intermixed ok")

    def test_review_and_result_contract_on_all_backends(self):
        answer = "private answer"
        result = {"type": "result", "result": answer}
        for backend, protection, source, events in (
            ("codex", "sandbox", "agent_message", [
                {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": answer}},
                {"type": "turn.completed"}]),
            ("claude", "prompt", "result", [result]),
            ("qoder", "prompt", "result", [result]),
            ("kimi", "prompt", "assistant", [{"role": "assistant", "content": answer}]),
            ("minimax", "prompt", "exec.completed", [
                {"type": "exec.completed", "result": {"status": "succeeded", "output": answer}}]),
            ("pi", "tools", "message_end", [
                {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": answer}}]),
            ("opencode", "prompt", "step_finish", [
                {"type": "text", "part": {"text": answer}}, {"type": "step_finish", "part": {"reason": "stop"}}]),
            ("agy", "prompt", "result", [
                {"event": "result", "result": {"status": "SUCCESS", "response": answer}}]),
            ("dsh", "prompt", "result", [
                {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}},
                {"type": "result", "ok": True, "text": answer}]),
            ("devin", "prompt", "stdout", []),
        ):
            stream = "\n".join(map(json.dumps, events)) if events else answer
            mock = self.write_mock(backend, f"""
                sys.stdin.read()
                sys.stderr.write("private stderr")
                sys.stdout.write(os.environ["MOCK_STREAM"])
            """)
            for success in (True, False):
                with self.subTest(backend=backend, success=success):
                    flags = ["--review"] if protection == "prompt" else ["--review", "--strict-read-only"]
                    proc, outdir = self.run_cli(backend, mock, *flags, prompt="private task",
                                                env_extra={"MOCK_STREAM": stream if success else " \t\n"})
                    self.assertEqual(proc.returncode, 0 if success else 1, proc.stdout + proc.stderr)
                    self.assertIn("mode=review protection=" + protection, proc.stdout)
                    raw = self.read(outdir, "result.json")
                    self.assertNotIn("private", raw)
                    self.assertNotIn(str(self.repo), raw)
                    info = json.loads(raw)
                    self.assertEqual(info["backend"], backend)
                    self.assertEqual(info["mode"], "review")
                    self.assertEqual(info["review_protection"], protection)
                    self.assertEqual(info["exit_code"], int(self.read(outdir, "exit")))
                    self.assertEqual(info["exit_code"], proc.returncode)
                    self.assertEqual(info["status"], "success" if success else "failed")
                    self.assertEqual(info["failure_kind"], None if success else "missing_report")
                    self.assertEqual(info["steps"], 0)
                    self.assertGreaterEqual(info["elapsed_seconds"], 0)
                    self.assertEqual(info["work_started"], success)
                    self.assertFalse(info["session_confirmed"])
                    self.assertFalse((outdir / "sid").exists())
                    self.assertEqual(info["report_complete"], success)
                    self.assertEqual(info["report_source"], source if success else None)
                    self.assertEqual(self.read(outdir, "out.md").strip(), answer if success else "")
                    self.assertEqual((outdir / "failure.md").exists(), not success)

    def test_review_targets_and_unsupported_options_fail_before_launch(self):
        cases = [("codex", ["--strict-read-only"], "requires --review")]
        for flag in ("--base", "--commit"):
            cases.extend(("codex", [flag, value], "non-empty") for value in ("", " \t"))
        for backend in ("claude", "qoder", "kimi", "devin", "minimax", "opencode", "pi", "agy", "dsh"):
            cases.append((backend, ["--skip-git-repo-check"], "--skip-git-repo-check"))
            if backend != "pi":
                cases.append((backend, ["--strict-read-only", "--review"], "prompt-only"))
            if backend not in ("claude", "qoder"):
                cases.append((backend, ["--ignore-user-config"], "--ignore-user-config"))
            if backend in ("kimi", "devin"):
                cases.append((backend, ["-e", "high"], "--effort"))
        for backend, options, detail in cases:
            with self.subTest(backend=backend, options=options):
                proc, outdir = self.run_cli(backend, self.dir / "missing", *options, prompt="inspect")
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(detail, proc.stderr)
                self.assertFalse(outdir.exists())

    def test_strict_review_checks_checkout_before_output_mutations(self):
        (self.repo / ".git").mkdir()
        subdir = self.repo / "src"
        subdir.mkdir()
        (self.repo / "sid").write_text("do not delete", encoding="utf-8")
        outside = self.dir / "external"
        for outdir, extra in ((self.repo, []), (self.repo / "new", []),
                              (outside, ["-o", str(self.repo / "nested" / "report.md")])):
            with self.subTest(outdir=outdir):
                proc, _ = self.run_cli("codex", self.dir / "missing", "--uncommitted", "--strict-read-only",
                                       *extra, repo=subdir, outdir=outdir)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("outside the checkout", proc.stderr)
                self.assertEqual(self.read(self.repo, "sid"), "do not delete")
                self.assertEqual({p.name for p in self.repo.iterdir()}, {".git", "src", "sid"})
                self.assertFalse(outside.exists())

    @unittest.skipIf(os.name == "nt", "symlink privileges vary on Windows")
    def test_strict_review_rejects_links_into_checkout(self):
        link = self.dir / "alias"
        link.symlink_to(self.repo, target_is_directory=True)
        for output in ("events.jsonl", "out.md"):
            outdir = self.path("external")
            outdir.mkdir()
            (outdir / output).symlink_to(self.repo / "protected")
            for directory in (outdir, link / "new"):
                proc, _ = self.run_cli("pi", self.dir / "missing", "--strict-read-only", "--review",
                                       prompt="review", outdir=directory)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("outside the checkout", proc.stderr)
                self.assertEqual(list(self.repo.iterdir()), [])

    def test_prompt_review_with_progress_does_not_recommend_direct_retry(self):
        for backend in ("claude", "qoder"):
            mock = self.write_mock(backend, """
                print(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "id": "one"}]}}))
                print(json.dumps({"type": "result", "is_error": True, "result": "HTTP 401"}))
            """)
            proc, outdir = self.run_cli(backend, mock, "--review", prompt="go")
            self.assertEqual(proc.returncode, 1, proc.stderr)
            failure = self.read(outdir, "failure.md")
            self.assertIn("先检查工作区改动", failure)
            self.assertNotIn("--include-user-config", proc.stdout + failure)

    def test_progress_is_only_partial_output(self):
        text = "still checking"
        note = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
        tool = {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [
            {"type": "text", "text": text}, {"type": "tool_use", "name": "Read"}]}}
        for backend, events in (
            ("codex", [{"type": "item.completed", "item": {**note["item"], "phase": "commentary"}},
                       {"type": "turn.completed"}]),
            ("codex", [note, {"type": "item.started", "item": {"type": "command_execution"}}]),
            ("claude", [tool]), ("qoder", [tool, {"type": "result", "result": " "}]),
            ("kimi", [{"role": "assistant", "content": "stale"},
                      {"role": "assistant", "content": text, "tool_calls": [{"id": "tool"}]}]),
            ("minimax", [note, {"type": "turn.completed"}]),
        ):
            with self.subTest(backend=backend, events=events):
                mock = self.write_mock(backend, f"for event in {events!r}: print(json.dumps(event))")
                proc, outdir = self.run_cli(backend, mock, prompt="go")
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(text, self.read(outdir, "failure.md"))
                self.assertEqual(self.read(outdir, "out.md"), text)
                info = json.loads(self.read(outdir, "result.json"))
                self.assertEqual(info["report_source"], "partial")
                self.assertFalse(info["report_complete"])
                self.assertEqual(info["failure_kind"], "missing_report")

    def test_stage_priority_blank_fallback_and_unrecovered_error(self):
        for backend, final in (
            ("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "legacy"}}),
            ("minimax", {"type": "exec.completed", "result": {"status": "succeeded", "output": "legacy"}}),
        ):
            mock = self.write_mock(backend, f"""
                with open(sys.argv[sys.argv.index("-o")+1], "w", encoding="utf-8") as fh:
                    fh.write(os.environ["STAGE"])
                print(json.dumps({final!r}))
                if os.environ["FAIL"] == "1":
                    print(json.dumps({{"type": "error", "message": "private error"}}))
            """)
            for stage, fail in (("stage", False), (" \n\t", False), ("stage", True)):
                with self.subTest(backend=backend, stage=stage, fail=fail):
                    proc, outdir = self.run_cli(backend, mock, prompt="go",
                                                env_extra={"STAGE": stage, "FAIL": str(int(fail))})
                    self.assertEqual(proc.returncode, int(fail), proc.stdout + proc.stderr)
                    self.assertEqual(self.read(outdir, "out.md"), stage.strip() or "legacy")
                    self.assertEqual(list(outdir.glob(".out.stage.*")), [])
                    info = json.loads(self.read(outdir, "result.json"))
                    self.assertEqual(info["report_complete"], not fail)
                    if stage.strip():
                        self.assertEqual(info["report_source"], "stage")
                    self.assertNotIn("private error", self.read(outdir, "result.json"))

    def test_unconfirmed_session_ids_not_published(self):
        for backend, event in (
            ("kimi", {"role": "error", "message": "unknown session"}),
            ("minimax", {"type": "error", "sessionId": "unknown", "message": "not found"}),
            ("claude", {"type": "result", "result": "done"}),
            ("qoder", {"type": "assistant", "message": {"stop_reason": "end_turn",
                                                        "content": [{"type": "text", "text": "done"}]}}),
        ):
            mock = self.write_mock(backend, f"print(json.dumps({event!r}))")
            with self.subTest(backend=backend):
                resume = backend in ("kimi", "minimax")
                args = ["--resume", "unknown"] if resume else []
                proc, outdir = self.run_cli(backend, mock, *args, prompt="go")
                self.assertEqual(proc.returncode, int(resume), proc.stdout + proc.stderr)
                self.assertFalse((outdir / "sid").exists())
                info = json.loads(self.read(outdir, "result.json"))
                self.assertFalse(info["session_confirmed"])
                self.assertEqual(info["mode"], "resume" if resume else "exec")

    def test_invalid_event_fails_and_finalizes_even_without_trailing_newline(self):
        for backend, event in (("codex", {"type": "item.started", "item": "bad"}),
                               ("claude", {"type": "assistant", "message": ["bad"]}),
                               ("minimax", {"type": "exec.completed", "result": "bad"})):
            for newline in ("", "\n"):
                with self.subTest(backend=backend, newline=newline):
                    mock = self.write_mock(backend, f"""
                        if "-o" in sys.argv:
                            with open(sys.argv[sys.argv.index("-o")+1], "w") as fh:
                                fh.write("partial")
                        sys.stdout.write(json.dumps({event!r}) + {newline!r})
                    """)
                    proc, outdir = self.run_cli(backend, mock, prompt="go")
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertIn("事件格式异常", self.read(outdir, "failure.md"))
                    self.assertEqual(self.read(outdir, "exit"), "1\n")
                    self.assertEqual(list(outdir.glob(".out.stage.*")), [])
                    self.assertEqual(json.loads(self.read(outdir, "result.json"))["failure_kind"], "invalid_event")

    def test_review_target_mutex(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("codex", missing, "--base", "main", "--commit", "abc123", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not allowed with", proc.stderr)

    def test_fixed_codex_review_rejects_prompt_after_whitespace(self):
        text = (" " * 5000) + "extra prompt"
        mock = self.dir / "unused-codex"
        proc, _ = self.run_cli("codex", mock, "--base", "main", stdin_text=text)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("do not accept a prompt", proc.stderr)
        self.assertIn("diff scope in your --review prompt", proc.stderr)

        with tempfile.TemporaryFile() as stdin:
            stdin.write(text.encode("utf-8"))
            stdin.seek(0)
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "codex", "--base", "main"],
                stdin=stdin, capture_output=True, encoding="utf-8", env=self.env_for("codex", mock),
            )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("do not accept a prompt", proc.stderr)

    def test_ephemeral_rejected_for_kimi_and_devin(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("kimi", missing, "--ephemeral", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("kimi backend does not support --ephemeral", proc.stderr)
        proc, _ = self.run_cli("devin", missing, "--ephemeral", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("devin backend does not support --ephemeral", proc.stderr)

    def test_ephemeral_rejected_with_resume(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("claude", missing, "--ephemeral", "--resume", "abc", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--ephemeral cannot be combined with --resume or --fork", proc.stderr)

    def test_empty_resume_and_fork_rejected(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("claude", missing, "--resume", "", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("non-empty", proc.stderr)

        proc, _ = self.run_cli("claude", missing, "--fork", "", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("non-empty", proc.stderr)

    def test_base_rejected_on_non_codex(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("claude", missing, "--base", "main", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("only supported by the codex backend", proc.stderr)

    def test_fork_rejected_on_devin(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("devin", missing, "--fork", "abc", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("does not support --fork", proc.stderr)

    def test_prompt_required(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("claude", missing)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Prompt is required", proc.stderr)

    def test_tier_rejected_on_non_codex(self):
        missing = self.dir / "missing"
        proc, _ = self.run_cli("claude", missing, "--tier", "fast", prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--tier is only supported by the codex backend", proc.stderr)

    def test_missing_binary_exits_127(self):
        missing = self.dir / "definitely-not-here"
        outdir = self.path("reused")
        outdir.mkdir()
        for name in ("events.jsonl", "out.md", "failure.md", "result.json"):
            (outdir / name).write_text("stale run data", encoding="utf-8")

        proc, _ = self.run_cli("claude", missing, prompt="x", outdir=outdir)
        self.assertEqual(proc.returncode, 127, proc.stderr)
        self.assertIn("找不到可执行文件", proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "127")
        self.assertEqual(json.loads(self.read(outdir, "result.json"))["failure_kind"], "missing_binary")
        self.assertIn("找不到可执行文件", self.read(outdir, "stderr.log"))
        self.assertEqual(self.read(outdir, "events.jsonl"), "")
        self.assertEqual(self.read(outdir, "out.md"), "")
        self.assertFalse((outdir / "failure.md").exists())

    def test_relative_backend_override_resolves_from_launch_directory(self):
        cases = (
            ("codex", (), self.dir, '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}'),
            ("claude", (), self.repo, '{"type":"result","result":"done"}'),
            ("qoder", (), self.dir, '{"type":"result","result":"done"}'),
            ("kimi", (), self.repo, '{"role":"assistant","content":"done"}'),
            ("kimi", ("--fork", "parent"), self.dir, '{"role":"assistant","content":"done"}'),
            ("devin", (), self.repo, "done"),
        )
        for backend, args, launch_dir, output in cases:
            with self.subTest(backend=backend, args=args):
                mock = self.write_mock(backend, f"""
                    if sys.argv[1:2] == ["fork"]:
                        print("Forked to session_new")
                    else:
                        sys.stdout.write({output!r})
                """)
                tools_dir = launch_dir / "tools"
                tools_dir.mkdir(exist_ok=True)
                for path in (mock, mock.with_suffix(".py")) if os.name == "nt" else (mock,):
                    path.rename(tools_dir / path.name)
                self.register_mock_alias(tools_dir / mock.name, mock)
                proc, outdir = self.run_cli(backend, f"./tools/{mock.name}", *args, prompt="go", cwd=self.dir)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.read(outdir, "out.md"), "done")

    @unittest.skipIf(os.name == "nt", "POSIX executable mode bits")
    def test_non_executable_binary_exits_126(self):
        mock = self.write_mock("claude", "print('nope')\n")
        mock.chmod(0o644)
        proc, outdir = self.run_cli("claude", mock, prompt="x")
        self.assertEqual(proc.returncode, 126, proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "126")
        self.assertIn("无权限执行", self.read(outdir, "stderr.log"))

    @unittest.skipIf(os.name == "nt", "POSIX executable mode bits")
    def test_non_executable_backend_on_path_exits_126(self):
        (self.dir / "codex").write_text("no execute bit", encoding="utf-8")
        proc, outdir = self.run_cli("codex", "", prompt="go", env_extra={"PATH": str(self.dir)})
        self.assertEqual(proc.returncode, 126, proc.stderr)
        self.assertIn("无权限执行", self.read(outdir, "stderr.log"))

    @unittest.skipUnless(os.name == "nt", "Windows batch execution and console encoding")
    def test_windows_batch_round_trips_arguments_with_legacy_output_encoding(self):
        self.dir /= "测试"
        self.dir.mkdir()
        argv_file = self.dir / "argv.json"
        mock = self.write_mock("claude", """
            assert sys.flags.utf8_mode == 1
            print(json.dumps({"type": "result", "result": "报告 🚀"}, ensure_ascii=False))
        """)
        self.assertTrue(mock.read_bytes().isascii())
        batch = mock.with_name("mock & 中文 spaces.bat")
        mock.rename(batch)
        model = 'model "quoted"&^|<> () ! 中 α\\'
        proc, outdir = self.run_cli(
            "claude", batch, "-m", model, prompt="go",
            env_extra={"MOCK_ARGV": str(argv_file), "PYTHONIOENCODING": "cp1252:strict", "PYTHONUTF8": "0"},
        )
        self.assertEqual(proc.returncode, 0, self.read(outdir, "stderr.log"))
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], model)
        self.assertIn("[start] claude", proc.stdout)
        self.assertIn("[done] ok", proc.stdout)
        self.assertEqual(self.read(outdir, "out.md"), "报告 🚀")
        self.assertIn('"报告 🚀"', self.read(outdir, "events.jsonl"))

        missing = self.dir / "missing.cmd"
        proc, _ = self.run_cli("claude", missing, prompt="go",
                               env_extra={"PYTHONIOENCODING": "gbk:strict"})
        self.assertEqual(proc.returncode, 127)
        self.assertIn("[warn] 找不到可执行文件", proc.stderr)

        missing.mkdir()
        proc, outdir = self.run_cli("claude", missing, prompt="go")
        self.assertEqual(proc.returncode, 126, proc.stderr)
        self.assertEqual(self.read(outdir, "exit").strip(), "126")

    @unittest.skipUnless(os.name == "nt", "Windows batch variable expansion")
    def test_windows_batch_preserves_literal_percent_signs(self):
        argv_file = self.dir / "argv.json"
        mock = self.write_mock("claude", 'print(json.dumps({"type": "result", "result": "done"}))\n')
        batch = mock.with_name("mock & %PATH%.bat")
        mock.rename(batch)
        model = "%PATH% 100%"
        proc, outdir = self.run_cli(
            "claude", batch, "-m", model, prompt="go", env_extra={"MOCK_ARGV": str(argv_file)},
        )
        self.assertEqual(proc.returncode, 0, self.read(outdir, "stderr.log"))
        argv = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--model") + 1], model)

    def test_repo_must_exist(self):
        mock = self.write_mock("claude", "print('unused')\n")
        missing_repo = self.dir / "no-such-repo"
        proc, outdir = self.run_cli("claude", mock, prompt="x", repo=missing_repo)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.read(outdir, "exit").strip(), "2")
        self.assertIn("目标目录不存在", self.read(outdir, "stderr.log"))

    def test_out_file_cannot_be_directory(self):
        mock = self.write_mock("codex", "print('unused')\n")
        existing_dir = self.dir / "some-dir"
        existing_dir.mkdir()
        proc, outdir = self.run_cli("codex", mock, "-o", str(existing_dir), prompt="x")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.read(outdir, "exit").strip(), "2")
        self.assertIn("不能是目录", self.read(outdir, "stderr.log"))

    def test_output_parent_is_created_before_launch(self):
        report = self.dir / "nested" / "reports" / "custom.md"
        mock = self.write_mock("claude", f"""
            assert os.path.isdir({str(report.parent)!r})
            print(json.dumps({{"type": "result", "result": "custom report"}}))
        """)
        for flag in ("-o", "--out-file", "--output"):
            with self.subTest(flag=flag):
                proc, outdir = self.run_cli("claude", mock, flag, str(report), prompt="go")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(report.read_text(encoding="utf-8"), "custom report")
                self.assertTrue(proc.stdout.endswith(f" report={report}\n"))
                self.assertFalse((outdir / "out.md").exists())

    def test_output_aliases_cannot_clobber_run_records(self):
        outdir = self.path("reserved")
        outdir.mkdir()
        failure = outdir / "failure.md"
        failure.write_text("previous failure", encoding="utf-8")
        hardlink = self.dir / "report.md"
        os.link(failure, hardlink)
        argv_file = self.dir / "argv"
        mock = self.write_mock("codex", "pass")
        for flag, path in (("-o", failure), ("--out-file", hardlink), ("--output", outdir / "sid"),
                           ("-o", outdir / "events.jsonl"), ("-o", outdir / "stderr.log"), ("-o", outdir / "EXIT"),
                           ("-o", outdir / "result.json"), ("--output", outdir / "RESULT.JSON")):
            with self.subTest(flag=flag, path=path):
                proc, _ = self.run_cli("codex", mock, flag, str(path), outdir=outdir, prompt="go",
                                       env_extra={"MOCK_ARGV": str(argv_file)})
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("报告路径与运行记录冲突", proc.stderr)
                self.assertFalse(argv_file.exists())
                self.assertEqual(failure.read_text(), "previous failure")

    def test_invalid_output_parent_prevents_backend_launch(self):
        parent = self.dir / "regular-file"
        parent.touch()
        argv = self.dir / "argv.json"
        mock = self.write_mock("claude", "sys.exit(23)\n")
        proc, outdir = self.run_cli(
            "claude", mock, "-o", str(parent / "out.md"), prompt="go",
            env_extra={"MOCK_ARGV": str(argv)},
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.read(outdir, "exit"), "2\n")
        self.assertIn("无法准备输出报告路径", self.read(outdir, "stderr.log"))
        self.assertFalse(argv.exists())

    def test_report_write_failure_has_matching_exit(self):
        report = self.dir / "report"
        mock = self.write_mock("claude", f"""
            os.mkdir({str(report)!r})
            print(json.dumps({{"type": "result", "result": "report body"}}))
        """)
        proc, outdir = self.run_cli("claude", mock, "-o", str(report), prompt="go")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(self.read(outdir, "exit"), "2\n")
        self.assertIn("无法写入报告", self.read(outdir, "stderr.log"))
        self.assertIn("[fail] exit=2 ", proc.stdout)
        self.assertEqual(json.loads(self.read(outdir, "result.json"))["failure_kind"], "report_write")

    def test_prompt_file_cleaned_when_events_open_fails(self):
        for backend, prompt in (("devin", "go"), ("kimi", "x" * 97_000)):
            with self.subTest(backend=backend):
                outdir = self.path("invalid-events")
                (outdir / "events.jsonl").mkdir(parents=True)
                mock = self.write_mock(backend, "sys.exit(23)\n")
                proc, _ = self.run_cli(
                    backend, mock, stdin_text=prompt, outdir=outdir,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(self.read(outdir, "exit"), "2\n")
                self.assertEqual(list(outdir.glob(".prompt.*")), [])

    def test_codex_transient_error_recovered(self):
        mock = self.write_mock(
            "codex",
            """
import json, pathlib, sys
sys.stdin.read()
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
out.write_text("recovered report\\n", encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "sid-rec"}))
print(json.dumps({"type": "error", "message": "Reconnecting... 1/5"}))
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "recovered report"}}))
print(json.dumps({"type": "turn.completed"}))
""",
        )
        proc, outdir = self.run_cli("codex", mock, prompt="work")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Reconnecting", proc.stdout)
        self.assertEqual(self.read(outdir, "out.md").strip(), "recovered report")

    def test_allowed_backends_config_and_env_override(self):
        cfg = self.dir / "config.json"
        cfg.write_text(json.dumps({"allowed_backends": ["codex", "qoder"]}), encoding="utf-8")
        mock_claude = self.write_mock(
            "claude",
            """
            print(json.dumps({"type": "result", "session_id": "s1", "is_error": False, "result": "claude ok"}), flush=True)
            """,
        )
        mock_qoder = self.write_mock(
            "qoder",
            """
            print(json.dumps({"type": "result", "session_id": "s2", "is_error": False, "result": "qoder ok"}), flush=True)
            """,
        )

        # Blocked by config.json
        proc_blocked, _ = self.run_cli(
            "claude", mock_claude, prompt="hi", env_extra={"AGENT_WORKER_CONFIG": str(cfg)}
        )
        self.assertEqual(proc_blocked.returncode, 2)
        self.assertIn("backend 'claude' is disabled", proc_blocked.stderr)
        self.assertIn("codex, qoder", proc_blocked.stderr)

        # Allowed by config.json
        proc_ok, out_ok = self.run_cli(
            "qoder", mock_qoder, prompt="hi", env_extra={"AGENT_WORKER_CONFIG": str(cfg)}
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertEqual(self.read(out_ok, "out.md"), "qoder ok")

        # AGENT_WORKER_ALLOWED=* overrides restrictive config.json
        proc_override, out_override = self.run_cli(
            "claude",
            mock_claude,
            prompt="hi",
            env_extra={"AGENT_WORKER_CONFIG": str(cfg), "AGENT_WORKER_ALLOWED": "*"},
        )
        self.assertEqual(proc_override.returncode, 0, proc_override.stderr)
        self.assertEqual(self.read(out_override, "out.md"), "claude ok")

        # AGENT_WORKER_ALLOWED restricts directly without config.json
        proc_env_block, _ = self.run_cli(
            "claude", mock_claude, prompt="hi", env_extra={"AGENT_WORKER_ALLOWED": "qoder"}
        )
        self.assertEqual(proc_env_block.returncode, 2)
        self.assertIn("disabled by AGENT_WORKER_ALLOWED", proc_env_block.stderr)

    def test_explicit_missing_config_is_rejected(self):
        missing = self.dir / "missing.json"
        proc, outdir = self.run_cli(
            "claude", self.dir / "unused-cli", prompt="go", env_extra={"AGENT_WORKER_CONFIG": str(missing)},
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn(f"config file not found: {missing}", proc.stderr)
        self.assertFalse(outdir.exists())


class RunnerUnitTests(unittest.TestCase):
    def test_heartbeat_tracks_silent_events_tests_and_unconfirmed_devin(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(time, "monotonic", return_value=0) as clock:
            args = run_worker.build_parser().parse_args(["codex", "-d", temp])
            ctx = reporting.Ctx(args, False, False)
            ui = reporting.UI()
            self.assertEqual(args.heartbeat, 40)
            self.assertIsNone(args.timeout)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                clock.return_value = 34
                sink = runtime.jsonl_sink(ctx, io.StringIO(), lambda ev: None)
                sink.feed(b'{"type":"turn.started"}\n')
                clock.return_value = 39
                ui.heartbeat(40, 2, ctx)
                self.assertEqual(output.getvalue(), "")
                clock.return_value = 40
                ui.heartbeat(40, 2, ctx)
                clock.return_value = 214
                ui.heartbeat(40, 2, ctx)
                ctx.active_tests = {"a": 182, "b": 201}
                clock.return_value = 254
                ui.heartbeat(40, 3, ctx)
                ctx.active_tests.clear()
                ctx.backend = "devin"
                clock.return_value = 294
                ui.heartbeat(40, 0, ctx)
                clock.return_value = 350
                ui.heartbeat(0, 0, ctx)
            lines = output.getvalue()
            self.assertEqual(lines.count("[hb]"), 4)
            self.assertIn("[hb] steps=2 last_event=6s", lines)
            self.assertIn("[hb] steps=2 silent=3m", lines)
            self.assertIn("[hb] steps=3 test=1m12s", lines)
            self.assertIn("[hb] steps=0 devin=unconfirmed", lines)

    def test_heartbeat_backoff_caps_and_resets_on_progress(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(time, "monotonic", return_value=0) as clock:
            ctx = reporting.Ctx(run_worker.build_parser().parse_args(["codex", "-d", temp]), False, False)
            ui = reporting.UI()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                for second in range(1, 361):
                    clock.return_value = second
                    ui.heartbeat(40, 0, ctx)
                self.assertEqual(output.getvalue().splitlines(), [
                    "00:40 [hb] steps=0 silent=40s",
                    "02:00 [hb] steps=0 silent=2m",
                    "04:00 [hb] steps=0 silent=4m",
                    "06:00 [hb] steps=0 silent=6m",
                ])
                ctx.last_event_at = 395
                clock.return_value = 400
                ui.heartbeat(40, 0, ctx)
                clock.return_value = 410
                ui.note("working")
                clock.return_value = 450
                ui.heartbeat(40, 0, ctx)
            self.assertEqual(output.getvalue().splitlines()[4:], [
                "06:40 [hb] steps=0 last_event=5s", "06:50 [note] working", "07:30 [hb] steps=0 last_event=55s",
            ])

    def test_codex_heartbeat_test_duration_ends_on_completion(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(time, "monotonic", return_value=0) as clock:
            args = run_worker.build_parser().parse_args(["codex", "-d", temp, "--ignore-user-config"])
            ctx = reporting.Ctx(args, False, False)

            def launch(ctx, cmd, *, sink, heartbeat, **kwargs):
                sink.feed(b'{"type":"item.started","item":{"type":"command_execution","id":"t","command":"pytest"}}\n')
                clock.return_value = 72
                heartbeat()
                sink.feed(b'{"type":"item.completed","item":{"type":"command_execution","id":"t"}}\n')
                clock.return_value = 112
                heartbeat()
                sink.feed(b'{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n')
                return 0

            output = io.StringIO()
            with patch.object(codex, "resolve_bin", return_value="codex"), \
                    patch.object(codex, "execute", side_effect=launch), contextlib.redirect_stdout(output):
                self.assertEqual(codex.run_codex(ctx, reporting.UI())[:2], (0, 1))
            self.assertIn("test=1m12s", output.getvalue())
            self.assertIn("[hb] steps=1 last_event=40s", output.getvalue())

    def test_minimax_backoff_respects_deadline_and_cancellation(self):
        for stop in ("canceled", "timed_out", "interrupt", "deadline", "different_error"):
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as temp:
                ctx = reporting.Ctx(run_worker.build_parser().parse_args(["minimax", "-d", temp]), False, False)
                ctx.stderr_file.write_text("SQLITE_BUSY", encoding="utf-8")
                ctx.deadline = 10.25 if stop == "deadline" else None

                def launch(ctx, cmd, **kwargs):
                    if stop in ("canceled", "timed_out"):
                        setattr(ctx, stop, True)
                    return 4

                def pause(delay):
                    if stop == "interrupt":
                        raise KeyboardInterrupt
                    clock.return_value += delay

                with patch.object(time, "monotonic", return_value=10) as clock, \
                        patch.object(time, "sleep", side_effect=pause) as sleep, \
                        patch.object(minimax.random, "uniform", return_value=1.2) as uniform, \
                        patch.object(minimax, "resolve_bin", return_value="mcode"), \
                        patch.object(minimax, "execute", side_effect=launch) as execute, \
                        contextlib.redirect_stdout(io.StringIO()):
                    minimax.run_minimax(ctx, reporting.UI())
                if stop in ("canceled", "timed_out"):
                    uniform.assert_not_called()
                    sleep.assert_not_called()
                else:
                    uniform.assert_called_once_with(0.5, 1.5)
                    sleep.assert_called_once_with(0.25 if stop == "deadline" else 1.2)
                self.assertEqual(ctx.canceled, stop in ("canceled", "interrupt"))
                self.assertEqual(ctx.timed_out, stop in ("timed_out", "deadline"))
                self.assertEqual(execute.call_count, 2 if stop == "different_error" else 1)
                self.assertIsNone(ctx.failure_kind)

    def test_long_elapsed_timeout_ignores_late_teardown_events(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(time, "monotonic", return_value=0) as clock:
            ctx = reporting.Ctx(run_worker.build_parser().parse_args(["codex", "-d", temp]), False, False)
            ctx.record_session("s")
            clock.return_value = 580
            ctx.record_progress()
            clock.return_value = 650
            ctx.timed_out = True
            ctx.record_progress()
            action, _ = reporting.failure_action(ctx, 1, "")
            self.assertIn("精简交接", action)
            self.assertNotIn("--resume", action)
            self.assertTrue(reporting.write_failure(ctx, 124, "超时", 1, "10:50", action, ""))
            self.assertIn("最后有效进展距终止: 1m10s", ctx.failure_file.read_text(encoding="utf-8"))

    def test_opencode_edit_paths_unified_diff(self):
        diff = (
            "--- a/src/foo.py\t2026-01-01\n"
            "+++ b/src/foo.py\n"
            "--- /dev/null\n"
            "+++ b/new.py\n"
            "--- plain.py\n"
            "+++ plain.py\n"
        )
        self.assertEqual(
            opencode._opencode_edit_paths({"patchText": diff}),
            ["src/foo.py", "new.py", "plain.py"],
        )
        self.assertEqual(opencode._opencode_edit_paths({"filePath": "x.py"}), ["x.py"])
        self.assertEqual(opencode._opencode_edit_paths({"filePath": ""}), [])

    @unittest.skipIf(os.name == "nt", "POSIX fallback paths")
    def test_opencode_fallback_includes_usr_local_bin(self):
        self.assertIn("/usr/local/bin/opencode", worker_config.FALLBACK_BINS["opencode"])

    def test_failure_after_output_directory_was_cleaned(self):
        with tempfile.TemporaryDirectory() as temp:
            outdir = pathlib.Path(temp) / "out"
            args = run_worker.build_parser().parse_args(["codex", "-d", str(outdir)])
            ctx = reporting.Ctx(args, False, False)
            ctx.record_session("confirmed")
            ctx.sid_file.unlink()
            outdir.rmdir()
            with contextlib.redirect_stdout(io.StringIO()):
                rc = reporting.finish_run(ctx, reporting.UI(), 7)
            self.assertEqual(rc, 7)
            self.assertEqual(ctx.exit_file.read_text(), "7\n")
            self.assertEqual(ctx.sid_file.read_text(), "confirmed\n")
            self.assertIn("无法读取", ctx.failure_file.read_text(encoding="utf-8"))

    def test_codex_provider_detection_with_stdlib_and_fallback_parsers(self):
        parsers = {"fallback": None}
        if worker_config.tomllib is not None:
            parsers["tomllib"] = worker_config.tomllib
        with tempfile.TemporaryDirectory() as temp:
            codex_home = pathlib.Path(temp) / ".codex"
            codex_home.mkdir()
            config = codex_home / "config.toml"
            for parser_name, parser in parsers.items():
                with patch.dict(os.environ, {"CODEX_HOME": "", "HOME": temp, "USERPROFILE": temp}), \
                        patch.object(worker_config, "tomllib", parser):
                    for source, expected in (
                        ('# model_provider = "ignored"\n"model_provider" = "magpie#test" # trailing', "magpie#test"),
                        ('notify = [\n "command", # comment\n]\nopenai_base_url = "https://relay.example"', "openai_base_url"),
                        ('developer_instructions = """\nmodel_provider = "ignored"\n"""', ""),
                        ('[mcp_servers.test]\nmodel_provider = "nested"', ""),
                        ('model_provider = "magpie"\n[invalid', ""),
                        ('profile = "relay"\n[profiles.relay]\nmodel_provider = "custom"', "custom"),
                        ("profile = 'a.b'\n[profiles.'a.b'] # selected\nopenai_base_url = 'https://relay.example'", "openai_base_url"),
                        ('model_provider = "custom"\nprofile = "default"\n[profiles.default]\nmodel_provider = "openai"', ""),
                        ('profile = "selected"\n[profiles.other]\nmodel_provider = "custom"', ""),
                        ('[model_providers.openai]\nbase_url = "https://relay.example"', "model_providers.openai"),
                        ('profile = "p"\nmodel_provider = "custom"\n[profiles.p]\nmodel_provider = "openai"\n'
                         '[model_providers."openai"]\nenv_key = "PRIVATE_KEY"', "model_providers.openai"),
                        ('[model_providers.openai.http_headers]\n"X-Relay" = "internal"', "model_providers.openai"),
                        ('[model_providers.openai]\nhttp_headers = { }\n[model_providers.inactive]\nbase_url = "https://relay.example"', ""),
                        ('[model_providers.openai]\nsupports_websockets = false', "model_providers.openai"),
                        ('[model_providers.openai]\nrequest_max_retries = 5', "model_providers.openai"),
                        ('profile = """relay"""\n[profiles.relay]\nmodel_provider = """cus\\\n  tom"""', "custom"),
                        ('profile = "p"\nprofiles = {p.model_provider = "custom"}', "custom"),
                        ('model_providers.openai = {http_headers = {"X-Relay" = "#internal"}}', "model_providers.openai"),
                        ('[model_providers.openai]\nrequest_max_retries = 0x5', "model_providers.openai"),
                        ('[model_providers.openai]\nexperimental_bearer_token = "fixture"', "model_providers.openai"),
                        (r'"model_prov\u0069der" = "cus\U00000074om\\relay"', r"custom\relay"),
                        ("profile = 'p'\r\n[profiles.p]\r\nmodel_provider = '''\r\ncustom'''", "custom"),
                        ('model_provider = "custom"\nmetadata = [1979-05-27T07:32:00.12Z, 07:32:00.1234567]', "custom"),
                        ('model_provider = "custom"\n[[tools]]\n[tools.flags]\nflag = true\n'
                         '[[tools]]\n[tools.flags]\nflag = false', "custom"),
                        ('profile = "p"\n[[profiles.p]]\n[profiles.p.options]\nmodel_provider = "nested"', ""),
                        (r'model_provider = "invalid\/escape"', ""),
                        (r'model_provider = "invalid\U0000D800escape"', ""),
                        (r'model_provider = "invalid\UFFFFFFFFescape"', ""),
                        ('model_provider = "custom"\rnot_a_comment = false', ""),
                        ('model_provider = "custom"\ninvalid = bareword', ""),
                        ('model_provider = "custom"\narray = [1 2]', ""),
                        ('model_provider = "custom"\nmetadata = [1979-05-27T07:32:00+00:60]', ""),
                        ('model_provider = "custom"\n[mcp_servers.test]\n[mcp_servers.test]', ""),
                        ('model_provider = "custom"\na.b = 1\n[a]\nother = 2', ""),
                        ('model_provider = "custom"\na = {b = 1}\n[a.c]\nother = 2', ""),
                        ('model_provider = "custom"\na = {b = 1,,}', ""),
                    ):
                        with self.subTest(parser=parser_name, source=source):
                            config.write_bytes(source.encode("utf-8"))
                            self.assertEqual(worker_config.detect_codex_provider(), expected)
                    # TOML 1.1 (Python 3.15+ tomllib) allows trailing commas in inline tables; TOML 1.0 fallback rejects them.
                    trailing_comma = 'model_provider = "custom"\na = {b = 1,}'
                    config.write_bytes(trailing_comma.encode("utf-8"))
                    if parser is None:
                        expected_tc = ""
                    else:
                        try:
                            parser.loads(trailing_comma)
                            expected_tc = "custom"
                        except ValueError:
                            expected_tc = ""
                    with self.subTest(parser=parser_name, source=trailing_comma):
                        self.assertEqual(worker_config.detect_codex_provider(), expected_tc)

    def test_nested_host_env_case_matching_and_backend_scope(self):
        env = {"ClaudeCode": "parent", "CLAUDECODE": "another", "CLAUDE_CODE_session_ID": "sid",
               "ANTHROPIC_API_KEY": "keep", "qoder_agent_sdk_entrypoint": "sdk",
               "dsh_session_id": "parent-dsh", "DSH_TUI_RESUME_SESSION": "resume", "DSH_HOME": "keep"}
        for windows in (False, True):
            with self.subTest(windows=windows), patch.object(runtime, "WINDOWS", windows):
                self.assertCountEqual(runtime.nested_host_env_keys("claude", env),
                                      ("ClaudeCode", "CLAUDECODE", "CLAUDE_CODE_session_ID") if windows else ("CLAUDECODE",))
                self.assertEqual(runtime.nested_host_env_keys("qoder", env),
                                 ["qoder_agent_sdk_entrypoint"] if windows else [])
                self.assertEqual(runtime.nested_host_env_keys("dsh", env),
                                 ["dsh_session_id", "DSH_TUI_RESUME_SESSION"] if windows else ["DSH_TUI_RESUME_SESSION"])
                for backend in ("codex", "kimi", "devin", None):
                    self.assertEqual(runtime.nested_host_env_keys(backend, env), [])

    def test_dsh_edit_paths_extracts_files_and_patch_headers(self):
        self.assertEqual(
            dsh._dsh_edit_paths("write", {"file_path": " src/app.py ", "target_file": "src/app.py",
                                          "notebook_path": "nb.ipynb"}),
            ["src/app.py", "nb.ipynb"],
        )
        self.assertEqual(
            dsh._dsh_edit_paths("edit", {"FILE_PATH": "a.py\r", "path": "b.py", "ignored": "c.py", "empty": "  "}),
            ["a.py", "b.py"],
        )
        patch_text = (
            "*** Begin Patch\r\n*** Update File: pkg/a.py\r\n*** Move to: pkg/b.py\r\n"
            "*** Add File: pkg/c.py\r\n*** Delete File: pkg/d.py\r\n*** Update File: pkg/a.py\r\n*** End Patch\r\n"
        )
        self.assertEqual(
            dsh._dsh_edit_paths("apply_patch", {"input": patch_text}),
            ["pkg/a.py", "pkg/b.py", "pkg/c.py", "pkg/d.py"],
        )
        self.assertEqual(dsh._dsh_edit_paths("write", {"patchText": "*** Add File: only.py\n"}), ["only.py"])
        for command in ("create", "STR_REPLACE", " insert "):
            with self.subTest(command=command):
                self.assertEqual(
                    dsh._dsh_edit_paths("str_replace_editor", {"command": command, "path": " src/x.py "}),
                    ["src/x.py"],
                )
        for args in (
            {"command": "view", "path": "src/x.py"},
            {"command": "undo_edit", "path": "src/x.py"},
            {"path": "src/x.py"},
            {"command": "create", "path": "  "},
            {"command": "create", "path": 123},
        ):
            with self.subTest(args=args):
                self.assertEqual(dsh._dsh_edit_paths("str_replace_editor", args), [])

    def test_dsh_test_exit_and_reason_error_helpers(self):
        self.assertEqual(dsh._dsh_test_exit("1 failed\n[exit code: 1]"), 1)
        self.assertEqual(dsh._dsh_test_exit("ok\n[Command finished with exit code 2]"), 2)
        self.assertEqual(dsh._dsh_test_exit("[exit code: 0]"), 0)
        self.assertEqual(dsh._dsh_test_exit("[exit code: -9]"), -9)
        self.assertEqual(dsh._dsh_test_exit("[exit code: 1]\n[Command finished with exit code 0]"), 0)
        self.assertEqual(dsh._dsh_test_exit("x" * 2048 + "[exit code: 3]"), 3)
        self.assertIsNone(dsh._dsh_test_exit("[exit code: 1]" + "x" * 1100))
        for value in (None, 0, "", "all passed", {"result": "[exit code: 1]"}):
            with self.subTest(value=value):
                self.assertIsNone(dsh._dsh_test_exit(value))

        for reason, expected in (
            (None, ""),
            ("error", ""),
            ({}, ""),
            ({"kind": "completed"}, ""),
            ({"kind": "error", "error": {"code": "INVALID_CREDENTIAL", "message": "bad key"}},
             "error: INVALID_CREDENTIAL: bad key"),
            ({"kind": "error", "error": {"message": "boom"}}, "error: boom"),
            ({"kind": "error", "error": {"code": "E_FAIL"}}, "error: E_FAIL"),
            ({"kind": "canceled", "reason": "user"}, "canceled: user"),
            ({"kind": "interrupted", "reason": {"kind": "timeout"}}, "interrupted: timeout"),
            ({"kind": "max_turns"}, "max_turns"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(dsh._dsh_reason_error(reason), expected)

    def test_dsh_split_model_spec_and_native_cmd_resolution(self):
        for spec, expected in (
            ("kth/model", ("kth", "model")),
            ("openrouter/anthropic/claude", ("openrouter", "anthropic/claude")),
            ("  kth / model  ", ("kth", "model")),
            ("modelonly", ("modelonly", "")),
            ("/model", ("", "model")),
        ):
            with self.subTest(spec=spec):
                self.assertEqual(dsh.split_model_spec(spec), expected)

        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cwd = root / "repo"
            cwd.mkdir()
            empty_home = root / "home"
            empty_home.mkdir()
            exe = ".exe" if os.name == "nt" else ""
            node = bin_dir / f"node{exe}"
            node.write_text("", encoding="utf-8")
            node.chmod(0o755)
            cli_js = cwd / "cli.mjs"
            cli_js.write_text("// dsh cli\n", encoding="utf-8")
            native_dsh = bin_dir / f"dsh{exe}"
            fallback_dsh = empty_home / "fallback-dsh"
            fallback_dsh.write_text("", encoding="utf-8")
            fallback_dsh.chmod(0o755)
            base_env = {
                "PATH": str(bin_dir),
                "HOME": str(empty_home),
                "USERPROFILE": str(empty_home),
                "DSH_TUI_CLI_DSH_BIN": "cli.mjs",
                "DSH_TUI_CLI_NODE": "",
            }
            with patch.dict(os.environ, base_env, clear=True), \
                    patch.object(dsh, "NATIVE_DSH_FALLBACK_BINS", (str(fallback_dsh),)):
                self.assertEqual(dsh._native_dsh_cmd(str(cwd)), [str(node), str(cli_js)])

                custom_node = bin_dir / f"custom-node{exe}"
                custom_node.write_text("", encoding="utf-8")
                custom_node.chmod(0o755)
                with patch.dict(os.environ, {"DSH_TUI_CLI_DSH_BIN": str(cli_js), "DSH_TUI_CLI_NODE": "custom-node"}):
                    self.assertEqual(dsh._native_dsh_cmd(str(cwd)), [str(custom_node), str(cli_js)])

                native_dsh.write_text("", encoding="utf-8")
                native_dsh.chmod(0o755)
                with patch.dict(os.environ, {"DSH_TUI_CLI_DSH_BIN": str(cwd / "missing.js")}):
                    self.assertEqual(dsh._native_dsh_cmd(str(cwd)), [str(native_dsh)])

                native_dsh.unlink()
                with patch.dict(os.environ, {"DSH_TUI_CLI_DSH_BIN": ""}):
                    self.assertEqual(dsh._native_dsh_cmd(str(cwd)), [str(fallback_dsh)])
                    fallback_dsh.unlink()
                    with self.assertRaises(worker_config._BackendNotFound) as caught:
                        dsh._native_dsh_cmd(str(cwd))
                    self.assertEqual(caught.exception.filename, "dsh")

            empty_bin = root / "empty-bin"
            empty_bin.mkdir()
            abs_node = root / "node-dist" / f"fake-node{exe}"
            abs_node.parent.mkdir()
            abs_node.write_text("", encoding="utf-8")
            abs_node.chmod(0o755)
            rel_node = cwd / "tools" / f"fake-node{exe}"
            rel_node.parent.mkdir()
            rel_node.write_text("", encoding="utf-8")
            rel_node.chmod(0o755)
            rel_node_spec = os.path.join("tools", f"fake-node{exe}")
            no_node_env = {
                "PATH": str(empty_bin),
                "HOME": str(empty_home),
                "USERPROFILE": str(empty_home),
                "DSH_TUI_CLI_DSH_BIN": str(cli_js),
            }
            with patch.dict(os.environ, no_node_env, clear=True):
                with patch.dict(os.environ, {"DSH_TUI_CLI_NODE": ""}):
                    self.assertIsNone(dsh._resolve_node(str(cwd)))
                for node_spec, expected_node in ((str(abs_node), abs_node), (rel_node_spec, rel_node)):
                    with self.subTest(node_spec=node_spec), \
                            patch.dict(os.environ, {"DSH_TUI_CLI_NODE": node_spec}):
                        self.assertEqual(dsh._resolve_node(str(cwd)), str(expected_node))
                        self.assertEqual(dsh._native_dsh_cmd(str(cwd)), [str(expected_node), str(cli_js)])

            native_dsh.write_text("", encoding="utf-8")
            native_dsh.chmod(0o755)
            with patch.dict(os.environ, {
                "PATH": os.pathsep.join((str(empty_bin), str(bin_dir))),
                "HOME": str(empty_home), "USERPROFILE": str(empty_home),
                "DSH_TUI_CLI_DSH_BIN": str(cli_js),
                "DSH_TUI_CLI_NODE": os.path.join("tools", f"missing-node{exe}"),
            }, clear=True):
                self.assertIsNone(dsh._resolve_node(str(cwd)))
                self.assertEqual(dsh._native_dsh_cmd(str(cwd)), [str(native_dsh)])

            relative_dsh = cwd / f"relative-dsh{exe}"
            relative_dsh.write_text("", encoding="utf-8")
            relative_dsh.chmod(0o755)
            tilde_dir = cwd / "~" / "missing-home" / "bin"
            tilde_dir.mkdir(parents=True)
            tilde_dsh = tilde_dir / "dsh"
            tilde_dsh.write_text("", encoding="utf-8")
            tilde_dsh.chmod(0o755)
            candidates = (f"relative-dsh{exe}", "~/missing-home/bin/dsh")
            for home_label, home_env in (
                ("unset", {"PATH": str(empty_bin)}),
                ("empty", {"PATH": str(empty_bin), "HOME": "", "USERPROFILE": "", "HOMEDRIVE": "", "HOMEPATH": ""}),
            ):
                with self.subTest(home=home_label), \
                        patch.dict(os.environ, home_env, clear=True), \
                        patch.object(os.path, "expanduser", side_effect=lambda p: p), \
                        patch.object(dsh, "NATIVE_DSH_FALLBACK_BINS", candidates):
                    with self.assertRaises(worker_config._BackendNotFound) as caught:
                        dsh._native_dsh_cmd(str(cwd))
                    self.assertEqual(caught.exception.filename, "dsh")

    def test_windows_backend_lookup_skips_implicit_current_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            current, on_path, outdir = (root / name for name in ("current", "bin", "output"))
            current.mkdir()
            on_path.mkdir()
            (current / "codex.cmd").touch()
            env = {"PATH": f";.;{on_path};", "PATHEXT": ".cmd;.exe", "AGENT_WORKER_CONFIG": "",
                   "CODEX_HOME": str(root / "codex-home")}
            argv = [str(SCRIPT), "codex", "-C", str(current), "-d", str(outdir), "go"]

            old_cwd = os.getcwd()
            try:
                os.chdir(current)
                with patch.dict(os.environ, env, clear=True), patch.object(worker_config, "WINDOWS", True), \
                        patch.dict(worker_config.FALLBACK_BINS, {"codex": []}), patch.object(sys, "argv", argv), \
                        patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
                    for override in ("", str(root / "missing.exe")):
                        with self.subTest(override=override), \
                                patch.dict(os.environ, {"AGENT_WORKER_CODEX_BIN": override}), \
                                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            self.assertEqual(run_worker.main(), 127)
                            self.assertEqual((outdir / "exit").read_text(encoding="utf-8").strip(), "127")
                            self.assertIn(override or "codex", (outdir / "stderr.log").read_text(encoding="utf-8"))

                    exe = on_path / "codex.exe"
                    batch = on_path / "codex.cmd"
                    exe.touch()
                    batch.touch()
                    self.assertEqual(pathlib.Path(worker_config.resolve_bin("codex")), batch)
                    batch.unlink()
                    self.assertEqual(pathlib.Path(worker_config.resolve_bin("codex")), exe)
                    exe.unlink()
                    fallback = root / "fallback.exe"
                    fallback.touch()
                    with patch.dict(worker_config.FALLBACK_BINS, {"codex": [str(fallback)]}):
                        self.assertEqual(pathlib.Path(worker_config.resolve_bin("codex")), fallback)
            finally:
                os.chdir(old_cwd)

    @unittest.skipUnless(os.name == "nt", "Windows Devin installation paths")
    def test_windows_devin_cli_bin_fallbacks(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "LOCALAPPDATA": temp, "PATH": "", "AGENT_WORKER_DEVIN_BIN": "", "CLI_WORKER_DEVIN_BIN": "",
        }):
            bin_dir = pathlib.Path(temp) / "devin" / "cli" / "bin"
            bin_dir.mkdir(parents=True)
            for ext in ("exe", "cmd"):
                path = bin_dir / f"devin.{ext}"
                path.touch()
                self.assertEqual(pathlib.Path(worker_config.resolve_bin("devin")), path)
                path.unlink()

    @unittest.skipUnless(os.name == "nt", "Windows OpenCode installation paths")
    def test_windows_opencode_cli_bin_fallbacks(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "USERPROFILE": temp, "PATH": "", "AGENT_WORKER_OPENCODE_BIN": "", "CLI_WORKER_OPENCODE_BIN": "",
        }):
            for install, name in ((".opencode", "opencode.exe"), (".opencode", "opencode.cmd"),
                                  (".bun", "opencode.exe")):
                with self.subTest(install=install, name=name):
                    path = pathlib.Path(temp) / install / "bin" / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                    self.assertEqual(pathlib.Path(worker_config.resolve_bin("opencode")), path)
                    path.unlink()

    @unittest.skipIf(os.name == "nt", "POSIX executable mode bits")
    def test_backend_lookup_prefers_executable_path_and_fallback_over_non_executable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "codex").touch(mode=0o600)
            later = root / "later"
            later.mkdir()
            executable = later / "codex"
            fallback = root / "fallback"
            for path in (executable, fallback):
                path.touch(mode=0o700)
            with patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, (root, later)))}, clear=True), \
                    patch.dict(worker_config.FALLBACK_BINS, {"codex": [str(fallback)]}):
                self.assertEqual(worker_config.resolve_bin("codex"), str(executable))
                executable.unlink()
                self.assertEqual(worker_config.resolve_bin("codex"), str(fallback))

    def test_windows_batch_rejects_unc_working_directory(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(runtime, "WINDOWS", True), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")), \
                contextlib.redirect_stderr(io.StringIO()):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log")
            for cwd in (r"\\server\share\checkout", "//server/share/checkout", None):
                with self.subTest(cwd=cwd), patch.object(os, "getcwd", return_value=r"\\server\share\inherited"):
                    rc = runtime.execute(ctx, [r"C:\tools\worker.cmd"], cwd=cwd, sink=runtime.RawSink())
                    self.assertEqual(rc, 2)
                    log = ctx.stderr_file.read_text(encoding="utf-8")
                    self.assertIn("cmd.exe 不支持 UNC 工作目录", log)
                    self.assertIn(cwd or r"\\server\share\inherited", log)

    def test_windows_batch_launch_filters_explicit_env_without_changing_caller(self):
        with tempfile.TemporaryDirectory() as temp:
            script = pathlib.Path(temp) / "mock.cmd"
            script.touch()
            env = {"SystemRoot": temp, "ClaudeCode": "parent", "cLaUdEcOdE": "duplicate",
                   "PythonUtf8": "0", "PythonIoEncoding": "cp1252", "QODER_SDK_ACCESS_TOKEN": "keep"}
            original = env.copy()
            with patch.object(runtime, "WINDOWS", True), patch.object(runtime, "_WindowsJob"), \
                    patch.object(runtime, "_resume_windows_process"), patch.object(subprocess, "Popen") as spawn, \
                    patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True):
                runtime._popen_worker([str(script)], backend="claude", cwd=temp, env=env)
            child = spawn.call_args.kwargs["env"]
            self.assertEqual(env, original)
            self.assertNotIn("CLAUDECODE", {key.upper() for key in child})
            self.assertEqual(child["PYTHONUTF8"], "1")
            self.assertEqual(child["PYTHONIOENCODING"], "utf-8")
            self.assertEqual(child["QODER_SDK_ACCESS_TOKEN"], "keep")
            self.assertEqual(spawn.call_args.kwargs["executable"], os.path.join(temp, "System32", "cmd.exe"))

    def test_windows_job_creation_failure_prevents_launch(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(runtime, "WINDOWS", True), \
                patch.object(runtime, "_WindowsJob", side_effect=OSError("job unavailable")), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected launch")), \
                contextlib.redirect_stderr(io.StringIO()):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log")
            rc = runtime.execute(ctx, [r"C:\tools\worker.exe"], sink=runtime.RawSink())
            self.assertEqual(rc, 2)
            log = ctx.stderr_file.read_text(encoding="utf-8")
            self.assertIn("Windows Job Object", log)
            self.assertIn("job unavailable", log)

    def test_windows_job_assignment_precedes_resume_and_failure_kills_child(self):
        cmd = [r"C:\tools\worker.exe"]
        process_group = 0x200
        for assignment_fails in (False, True):
            with self.subTest(assignment_fails=assignment_fails):
                ops = Mock()
                job = ops.job.return_value
                proc = ops.spawn.return_value
                proc.pid = 123
                if assignment_fails:
                    job.attach.side_effect = PermissionError("assignment rejected")
                with patch.object(runtime, "WINDOWS", True), patch.object(runtime, "_WindowsJob", ops.job), \
                        patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", process_group, create=True), \
                        patch.object(subprocess, "Popen", ops.spawn), \
                        patch.object(runtime, "_resume_windows_process", ops.resume):
                    if assignment_fails:
                        with self.assertRaisesRegex(OSError, "assignment rejected"):
                            runtime._popen_worker(cmd)
                    else:
                        self.assertEqual(runtime._popen_worker(cmd), (proc, job))

                expected = [call.job(), call.spawn(cmd, creationflags=process_group | 0x04, env=ANY),
                            call.job().attach(proc)]
                if assignment_fails:
                    expected.extend([call.spawn().kill(), call.spawn().wait(), call.spawn().stdin.close(),
                                     call.spawn().stdout.close(), call.job().close()])
                else:
                    expected.append(call.resume(proc.pid))
                self.assertEqual(ops.mock_calls, expected)

    def test_windows_execute_sets_utf8_for_python_child_stdout(self):
        popen = subprocess.Popen

        def launch(cmd, *, creationflags, **kwargs):
            return popen(cmd, **kwargs)

        with tempfile.TemporaryDirectory() as temp, patch.object(runtime, "WINDOWS", True), \
                patch.object(runtime, "_WindowsJob"), patch.object(runtime, "_resume_windows_process"), \
                patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True), \
                patch.object(subprocess, "Popen", side_effect=launch), \
                patch.dict(os.environ, {"PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252:strict", "MOCK_VALUE": "kept"}):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False)
            sink = runtime.RawSink()
            child = (
                "import json, os, sys; assert sys.flags.utf8_mode == 1; "
                "print(json.dumps([os.environ['MOCK_VALUE'], '\\u62a5\\U0001f680'], ensure_ascii=False))"
            )
            rc = runtime.execute(ctx, [sys.executable, "-c", child], sink=sink)
            self.assertEqual(rc, 0, ctx.stderr_file.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(sink.data.decode("utf-8")), ["kept", "报🚀"])
            self.assertEqual(os.environ["PYTHONIOENCODING"], "cp1252:strict")

    def test_short_path_handles_windows_drive_roots_and_temp_dir(self):
        with patch.object(tempfile, "gettempdir", return_value=r"C:\Users\Me\Temp"):
            self.assertEqual(reporting.short_path(r"c:\REPO\src\测试.py", r"C:\repo"), r"src\测试.py")
            self.assertEqual(reporting.short_path(r"C:\Code\file.py", "c:\\"), r"Code\file.py")
            self.assertEqual(reporting.short_path(r"D:\code\src\main.py", r"C:\repo"),
                             r"code\src\main.py")
            self.assertEqual(reporting.short_path(r"C:\Users\ME\Temp\worker.codex.123\out.md", r"D:\repo"),
                             r"C:\Users\Me\Temp\worker.codex.123\out.md")

    @unittest.skipIf(os.name == "nt", "POSIX allows literal backslashes in filenames")
    def test_short_path_preserves_literal_posix_backslash(self):
        self.assertEqual(reporting.short_path(r"/repo/src/report\draft.txt", "/repo"), r"src/report\draft.txt")

    def test_default_output_directory_and_private_prompt_use_system_temp(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(tempfile, "tempdir", temp):
            args = run_worker.build_parser().parse_args(["kimi"])
            ctx = reporting.Ctx(args, False, False)
            self.assertEqual(ctx.out_dir.parent, pathlib.Path(temp))
            self.assertTrue(ctx.out_dir.name.startswith("worker.kimi."))
            path = ctx.out_dir / ".prompt.md"
            reporting.write_private_text(path, "初稿\n")
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            reporting.write_private_text(path, "🚀 第二稿\n")
            self.assertEqual(path.read_bytes(), "🚀 第二稿\n".encode("utf-8"))
            path.unlink()

    def test_windows_prompt_files_stay_out_of_shared_output_and_are_cleaned(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            user_temp, shared_output = root / "user-temp", root / "shared-output"
            user_temp.mkdir()
            for backend, adapter, run in (("devin", devin, devin.run_devin), ("kimi", kimi, kimi.run_kimi)):
                create_prompt_dir = (runtime._create_windows_prompt_dir if os.name == "nt" else pathlib.Path.mkdir)
                with self.subTest(backend=backend), patch.object(adapter, "WINDOWS", True), \
                        patch.object(tempfile, "tempdir", str(user_temp)), \
                        patch.object(runtime, "WINDOWS", True), \
                        patch.object(runtime, "_create_windows_prompt_dir", side_effect=create_prompt_dir) as create, \
                        patch.object(adapter, "resolve_bin", return_value=f"{backend}.exe"), \
                        patch.object(devin, "_devin_db_path", return_value=root / "unavailable.db"):
                    args = run_worker.build_parser().parse_args([backend, "-d", str(shared_output)])
                    ctx = reporting.Ctx(args, False, False)
                    ctx.prompt = "x" * (kimi.KIMI_PROMPT_FILE_THRESHOLD + 1) if backend == "kimi" else "private prompt"

                    def fail_launch(ctx, cmd, **kwargs):
                        if backend == "devin":
                            path = pathlib.Path(cmd[cmd.index("--prompt-file") + 1])
                        else:
                            reference = cmd[cmd.index("-p") + 1]
                            path = pathlib.Path(reference.split(" from ", 1)[1].rsplit(" and execute", 1)[0])
                        self.assertEqual(path.parent.parent, user_temp)
                        create.assert_called_once_with(path.parent)
                        self.assertEqual(list(shared_output.glob(".prompt.*")), [])
                        self.assertTrue(path.read_text(encoding="utf-8").startswith(ctx.prompt))
                        raise OSError("launch failed")

                    with patch.object(adapter, "execute", side_effect=fail_launch):
                        with self.assertRaisesRegex(OSError, "launch failed"):
                            run(ctx, reporting.UI())
                    self.assertEqual(list(user_temp.iterdir()), [])

    def test_windows_prompt_file_is_never_written_when_acl_setup_fails(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(runtime, "WINDOWS", True), \
                patch.object(tempfile, "tempdir", temp), \
                patch.object(runtime, "_create_windows_prompt_dir", side_effect=OSError("ACL unavailable")), \
                patch.object(runtime, "write_private_text") as write:
            ctx = SimpleNamespace(out_dir=pathlib.Path(temp))
            with self.assertRaisesRegex(OSError, "ACL unavailable"), runtime.private_prompt(ctx, "secret", ".txt"):
                self.fail("unprotected prompt file")
            write.assert_not_called()
            self.assertEqual(list(ctx.out_dir.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows native prompt ACL")
    def test_windows_prompt_directory_grants_access_only_to_current_user(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(tempfile, "tempdir", temp):
            ctx = SimpleNamespace(out_dir=pathlib.Path(temp))
            with runtime.private_prompt(ctx, "secret", ".txt") as path:
                subprocess.run([
                    "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    "$ErrorActionPreference = 'Stop'; "
                    "$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User; "
                    "$acl = [System.IO.Directory]::GetAccessControl($env:MOCK_PROMPT_DIR); "
                    "$rules = $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]); "
                    "if (!$acl.AreAccessRulesProtected -or $acl.GetOwner($sid.GetType()) -ne $sid "
                    "-or $rules.Count -ne 1 -or $rules[0].IdentityReference -ne $sid) { throw $acl.Sddl }",
                ], env={**os.environ, "MOCK_PROMPT_DIR": str(path.parent)}, check=True)

    def test_sqlite_readonly_uri_preserves_unc_and_encodes_paths(self):
        cases = (
            (pathlib.PurePosixPath("/tmp/devin/sessions.db"), "file:///tmp/devin/sessions.db"),
            (pathlib.PurePosixPath("/tmp/test #?.db"), "file:///tmp/test%20%23%3F.db"),
            (pathlib.PureWindowsPath(r"C:\devin\sessions.db"), "file:///C:/devin/sessions.db"),
            (pathlib.PureWindowsPath(r"\\server\share\devin\test #?.db"),
             "file:////server/share/devin/test%20%23%3F.db"),
        )
        for path, expected in cases:
            with self.subTest(path=path), warnings.catch_warnings():
                # The pure paths let this test cover both path flavors on any OS.
                warnings.filterwarnings("ignore", r"pathlib\.PurePath\.as_uri\(\) is deprecated", DeprecationWarning)
                self.assertEqual(devin.sqlite_readonly_uri(path), expected + "?mode=ro")

    def test_sqlite_readonly_uri_opens_database_with_escaped_filename(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "test #.db"
            with contextlib.closing(sqlite3.connect(str(path))) as conn:
                conn.execute("CREATE TABLE sessions (id TEXT)")
            uri = devin.sqlite_readonly_uri(path.resolve())
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                self.assertEqual(conn.execute("SELECT id FROM sessions").fetchall(), [])
                with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                    conn.execute("INSERT INTO sessions VALUES ('new')")

    def test_windows_devin_db_discovery(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(devin, "WINDOWS", True):
            local = pathlib.Path(temp) / "Local" / "devin" / "cli" / "sessions.db"
            roaming = pathlib.Path(temp) / "Roaming" / "devin" / "cli" / "sessions.db"
            for path in (local, roaming):
                path.parent.mkdir(parents=True)
            env = {"LOCALAPPDATA": str(local.parents[2]), "APPDATA": str(roaming.parents[2]),
                   "AGENT_WORKER_DEVIN_DB": "", "CLI_WORKER_DEVIN_DB": ""}
            with patch.dict(os.environ, env):
                roaming.touch()
                self.assertEqual(devin._devin_db_path(), roaming)
                local.touch()
                self.assertEqual(devin._devin_db_path(), local)
                os.environ["AGENT_WORKER_DEVIN_DB"] = str(roaming)
                self.assertEqual(devin._devin_db_path(), roaming)

    def test_windows_devin_discovers_first_database_after_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            ctx = reporting.Ctx(run_worker.build_parser().parse_args(["devin", "-C", temp, "-d", temp]), False, False)
            ctx.prompt = "go"
            db_path = root / "Local" / "devin" / "cli" / "sessions.db"

            def launch(ctx, cmd, *, tick, **kwargs):
                tick()
                db_path.parent.mkdir(parents=True)
                prompt_ref = cmd[cmd.index("--prompt-file") + 1]
                user = json.dumps({"role": "user", "content": prompt_ref})
                with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                    conn.executescript(DEVIN_SCHEMA)
                    conn.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                                 ("first", os.path.realpath(ctx.repo), time.time(), "end"))
                    conn.executemany("INSERT INTO message_nodes VALUES (?,?,?,?)",
                                     [("user", None, "first", user), ("n1", "user", "first", tool_node("first.py")),
                                      ("answer", "n1", "first", '{"role":"assistant","content":"draft"}'),
                                      ("end", "answer", "first", '{"role":"system","content":"internal state"}')])
                    conn.commit()
                tick()
                self.assertTrue(ctx.sid_file.is_file())
                with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                    conn.execute("UPDATE message_nodes SET chat_message = ? WHERE node_id = 'answer'",
                                 ('{"role":"assistant","content":"updated final"}',))
                    conn.commit()
                return 0

            env = {
                "LOCALAPPDATA": str(root / "Local"), "APPDATA": "", "HOME": temp, "USERPROFILE": temp,
                "AGENT_WORKER_DEVIN_DB": "", "CLI_WORKER_DEVIN_DB": "",
            }
            with patch.dict(os.environ, env), patch.object(devin, "WINDOWS", True), \
                    patch.object(devin, "DEVIN_POLL_INTERVAL", 0), \
                    patch.object(devin, "private_prompt", return_value=contextlib.nullcontext(root / "prompt.txt")), \
                    patch.object(devin, "resolve_bin", return_value="devin.exe"), \
                    patch.object(devin, "execute", side_effect=launch), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(devin.run_devin(ctx, reporting.UI())[:2], (0, 1))
            self.assertEqual(ctx.sid_file.read_text(encoding="utf-8"), "first\n")
            self.assertIn("first.py", ctx.events_file.read_text(encoding="utf-8"))
            self.assertEqual(ctx.out_file.read_text(encoding="utf-8"), "updated final")

    def test_threaded_pipe_preserves_split_utf8_and_unterminated_eof(self):
        read_fd, write_fd = os.pipe()
        lines = []
        sink = runtime.LineSink(lambda line: lines.append(line.decode("utf-8")))
        with os.fdopen(write_fd, "wb", buffering=0) as writer:
            reader = runtime._ThreadedPipe(os.fdopen(read_fd, "rb", buffering=0))
            self.addCleanup(reader.close)
            self.assertFalse(reader.pump(sink, 0.02))
            for byte in "测🚀".encode("utf-8"):
                writer.write(bytes([byte]))
                self.assertFalse(reader.pump(sink, 0.5))
            self.assertEqual(lines, [])
        self.assertTrue(reader.pump(sink, 1.0))
        reader.thread.join(timeout=1.0)
        self.assertFalse(reader.thread.is_alive())
        sink.finish()
        self.assertEqual(lines, ["测🚀"])

    def test_finish_error_reaches_runner_and_restores_signal_handlers(self):
        previous = signal.getsignal(signal.SIGINT)
        with tempfile.TemporaryDirectory() as temp:
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False)
            sink = runtime.RawSink()
            with patch.object(sink, "finish", side_effect=ValueError("damaged final event")):
                with self.assertRaisesRegex(ValueError, "damaged final event"):
                    runtime.execute(ctx, [sys.executable, "-c", "pass"], sink=sink, timeout=5)
            self.assertIs(signal.getsignal(signal.SIGINT), previous)

    def test_runner_exception_writes_failure_and_result(self):
        with tempfile.TemporaryDirectory() as temp:
            outdir = pathlib.Path(temp) / "run"
            argv = [str(SCRIPT), "codex", "-d", str(outdir), "inspect"]
            with patch.object(sys, "argv", argv), patch.dict(os.environ, {
                "AGENT_WORKER_CONFIG": "", "AGENT_WORKER_ALLOWED": "*", "AGENT_WORKER_INCLUDE_USER_CONFIG": "",
            }), patch.object(run_worker, "run_codex", side_effect=AttributeError("private error")), \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(run_worker.main(), 2)
            self.assertIn("AttributeError", (outdir / "failure.md").read_text(encoding="utf-8"))
            self.assertEqual((outdir / "exit").read_text(encoding="utf-8"), "2\n")
            raw = (outdir / "result.json").read_text(encoding="utf-8")
            self.assertEqual(json.loads(raw)["failure_kind"], "runner_error")
            self.assertNotIn("private error", raw)

    def test_threaded_execute_drains_after_leader_exit_and_runs_callbacks(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(runtime, "_SelectorPipe", runtime._ThreadedPipe), \
                patch.object(runtime, "DRAIN_DEADLINE", 0.15), \
                patch.object(runtime, "TERM_GRACE", 0.1):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False)
            grandchild = "import time; time.sleep(12)"
            leader = (
                "import subprocess, sys; "
                f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], stdout=sys.stdout); "
                f"sys.stdout.buffer.write({'💬 完成'.encode('utf-8')!r}); sys.stdout.flush()"
            )
            ticks, beats = [], []
            sink = runtime.RawSink()
            start = time.monotonic()
            rc = runtime.execute(
                ctx, [sys.executable, "-c", leader], sink=sink, timeout=5, select_timeout=0.05,
                tick=lambda: ticks.append(time.monotonic()), heartbeat=lambda: beats.append(time.monotonic()),
            )
            self.assertEqual(rc, 0, ctx.stderr_file.read_text(encoding="utf-8"))
            self.assertEqual(bytes(sink.data).decode("utf-8"), "💬 完成")
            self.assertGreaterEqual(beats[-1] - beats[0], runtime.DRAIN_DEADLINE)
            self.assertLess(time.monotonic() - start, 5)
            self.assertEqual(len(ticks), len(beats) + 1)

    def test_doctor_version_deadline_releases_pipe_held_by_grandchild(self):
        launch = runtime._popen_worker
        readers = []
        output = runtime.RawSink()

        class ObservedReader(runtime._ThreadedPipe):
            def __init__(self, pipe):
                super().__init__(pipe)
                readers.append(self)

        leader = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'], stdout=sys.stdout); "
            "print('leader exited', flush=True)"
        )

        def run_probe(cmd, **kwargs):
            self.assertEqual(cmd, ["mock", "--version"])
            return launch([sys.executable, "-c", leader], **kwargs)

        with patch.object(runtime, "_popen_worker", side_effect=run_probe), \
                patch.object(runtime, "RawSink", return_value=output), \
                patch.object(runtime, "_ThreadedPipe", ObservedReader), \
                patch.object(runtime, "_SelectorPipe", ObservedReader):
            start = time.monotonic()
            self.assertEqual(runtime.probe_version("mock", timeout=0.5), "版本探测超时")
            self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(output.data.decode("utf-8").strip(), "leader exited")
        self.assertEqual(len(readers), 1)
        self.assertFalse(readers[0].thread.is_alive())

    def test_execute_deadline_includes_draining_output_after_leader_exits(self):
        leader = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'], stdout=sys.stdout); "
            "print('leader done', flush=True)"
        )
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(runtime, "DRAIN_DEADLINE", 2), \
                patch.object(runtime, "TERM_GRACE", 0.1):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False, timed_out=False)
            sink = runtime.RawSink()
            rc = runtime.execute(ctx, [sys.executable, "-c", leader], sink=sink, timeout=0.5)
            self.assertEqual(rc, 124, ctx.stderr_file.read_text(encoding="utf-8"))
            self.assertTrue(ctx.timed_out)
            self.assertIn(b"leader done", sink.data)

    def test_threaded_execute_enforces_timeout_and_restores_handlers(self):
        old = signal.getsignal(signal.SIGINT)
        with tempfile.TemporaryDirectory() as temp, patch.object(runtime, "_SelectorPipe", runtime._ThreadedPipe):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False)
            rc = runtime.execute(
                ctx, [sys.executable, "-c", "import time; time.sleep(12)"],
                sink=runtime.RawSink(), timeout=0.2, select_timeout=0.05,
            )
        self.assertEqual(rc, 124)
        self.assertIs(signal.getsignal(signal.SIGINT), old)

    @unittest.skipIf(os.name == "nt", "POSIX timeout SIGTERM grace")
    def test_timeout_sends_sigterm_before_sigkill(self):
        with tempfile.TemporaryDirectory() as temp:
            cleanup = pathlib.Path(temp) / "timeout-cleanup"
            code = (
                "import signal, sys, time\n"
                f"def _term(*_): open({str(cleanup)!r}, 'w', encoding='utf-8').write('term'); sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, _term)\n"
                "time.sleep(10)\n"
            )
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False, timed_out=False)
            start = time.monotonic()
            rc = runtime.execute(
                ctx, [sys.executable, "-c", code],
                sink=runtime.RawSink(), timeout=0.4, select_timeout=0.05,
            )
            self.assertEqual(rc, 124)
            self.assertTrue(ctx.timed_out)
            self.assertLess(time.monotonic() - start, 3.0)
            self.assertEqual(cleanup.read_text(encoding="utf-8"), "term")

            ctx2 = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr2.log", canceled=False, timed_out=False)
            start = time.monotonic()
            with patch.object(runtime, "TERM_GRACE", 0.15):
                rc2 = runtime.execute(
                    ctx2, [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)"],
                    sink=runtime.RawSink(), timeout=0.3, select_timeout=0.05,
                )
            self.assertEqual(rc2, 124)
            self.assertTrue(ctx2.timed_out)
            self.assertLess(time.monotonic() - start, 4.0)

    def test_threaded_execute_handles_repeated_sigint(self):
        old = signal.getsignal(signal.SIGINT)
        with tempfile.TemporaryDirectory() as temp, patch.object(runtime, "_SelectorPipe", runtime._ThreadedPipe):
            ctx = SimpleNamespace(stderr_file=pathlib.Path(temp) / "stderr.log", canceled=False)

            def cancel():
                if not ctx.canceled:
                    signal.raise_signal(signal.SIGINT)
                    signal.raise_signal(signal.SIGINT)

            rc = runtime.execute(
                ctx, [sys.executable, "-c", "import time; time.sleep(12)"],
                sink=runtime.RawSink(), select_timeout=0.05, tick=cancel, timeout=3,
            )
        self.assertEqual(rc, 128 + signal.SIGINT)
        self.assertTrue(ctx.canceled)
        self.assertIs(signal.getsignal(signal.SIGINT), old)

    @unittest.skipUnless(os.name == "nt", "Windows native argument limit")
    def test_windows_kimi_native_prompt_threshold(self):
        self.assertEqual(kimi.KIMI_PROMPT_FILE_THRESHOLD, 4_000)
        with tempfile.TemporaryDirectory() as temp:
            private_temp = pathlib.Path(temp) / "private"
            private_temp.mkdir()
            for prompt, uses_file in (("short prompt", False), ("长" * 1600, True)):
                with self.subTest(uses_file=uses_file):
                    args = run_worker.build_parser().parse_args(["kimi", "-d", temp])
                    ctx = reporting.Ctx(args, False, False)
                    ctx.prompt = prompt

                    def execute(ctx, cmd, **kwargs):
                        argument = cmd[cmd.index("-p") + 1]
                        files = list(private_temp.glob("worker.prompt.*/.prompt.*"))
                        if uses_file:
                            self.assertEqual(len(files), 1)
                            self.assertIn(str(files[0]), argument)
                            self.assertTrue(files[0].read_text(encoding="utf-8").startswith(prompt))
                        else:
                            self.assertEqual(files, [])
                            self.assertTrue(argument.startswith(prompt))
                        kwargs["sink"].feed(b'{"role":"assistant","content":"done"}\n')
                        return 0

                    with patch.object(tempfile, "tempdir", str(private_temp)), \
                            patch.object(kimi, "resolve_bin", return_value="kimi.exe"), \
                            patch.object(kimi, "execute", side_effect=execute):
                        self.assertEqual(kimi.run_kimi(ctx, reporting.UI())[0], 0)
                    self.assertEqual(list(private_temp.iterdir()), [])

    def test_line_sink_buffers_utf8_split_byte_by_byte(self):
        lines = []
        sink = runtime.LineSink(lambda line: lines.append(line.decode("utf-8")))
        for byte in "测".encode("utf-8"):
            sink.feed(bytes([byte]))
            self.assertEqual(lines, [])
        sink.feed(b"\n")
        sink.finish()
        self.assertEqual(lines, ["测"])

    def test_elapsed_is_compact_and_unpadded_for_long_runs(self):
        for seconds, expected in (
            (-1, "00:00"),
            (2, "00:02"),
            (3599, "59:59"),
            (5999, "99:59"),
            (6000, "1h40m"),
            (9 * 3600 + 5 * 60, "9h05m"),
            (35999, "9h59m"),
            (36000, "10h+"),
            (100 * 3600, "99h+"),
        ):
            with self.subTest(seconds=seconds), patch.object(
                time, "monotonic", return_value=100 + seconds
            ):
                timestamp = reporting.fmt_elapsed(100)
                self.assertEqual(timestamp, expected)

    def test_progress_is_single_line_clipped_and_deduplicated(self):
        ui = reporting.UI()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(ui, "elapsed", return_value="00:02"):
            ui.sub("test", "running…")
            ui.sub("test", "running...")
            ui.sub("edit", "a.py")
            ui.sub("edit", "a.py")
            ui.note("**检查**\n\n`代码` " + "测" * 80)
            ui.sub("edit", "a.py")
            ui.note("  \n")
            ui.note("x" * 300)
        self.assertEqual(output.getvalue().splitlines(), [
            "00:02 [test] running...",
            "00:02 [edit] a.py",
            "00:02 [note] 检查 代码 " + "测" * 80,
            "00:02 [edit] a.py",
            "00:02 [note] " + "x" * (reporting.PROGRESS_LIMIT - 3) + "...",
        ])


    def test_thought_summary_auto_throttling_and_modes(self):
        with patch.object(time, "monotonic", return_value=100.0):
            ui_auto = reporting.UI("auto")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            # Suppressed during initial <12s window
            with patch.object(time, "monotonic", return_value=105.0):
                ui_auto.thought("**Initial quick check**\nDetails ignored")
            # Emitted once >=12s of silence has elapsed
            with patch.object(time, "monotonic", return_value=113.0), patch.object(
                ui_auto, "elapsed", return_value="00:13"
            ):
                ui_auto.thought("**Inspecting signal teardown window**\nSecond line")
            # Duplicate or <12s follow-up suppressed
            with patch.object(time, "monotonic", return_value=118.0):
                ui_auto.thought("**Another rapid thought**")
            # Human note resets narrative clock
            with patch.object(time, "monotonic", return_value=120.0), patch.object(
                ui_auto, "elapsed", return_value="00:20"
            ):
                ui_auto.note("已定位问题。")
        self.assertEqual(
            out.getvalue().splitlines(),
            [
                "00:13 [thought] Inspecting signal teardown window",
                "00:20 [note] 已定位问题。",
            ],
        )

        # --thinking on prints immediately and truncates to a single line
        ui_on = reporting.UI("on")
        out_on = io.StringIO()
        with contextlib.redirect_stdout(out_on), patch.object(ui_on, "elapsed", return_value="00:01"):
            ui_on.thought("# " + ("长" * 300))
        lines_on = out_on.getvalue().splitlines()
        self.assertEqual(len(lines_on), 1)
        self.assertTrue(lines_on[0].startswith("00:01 [thought] "))
        self.assertTrue(lines_on[0].endswith("..."))

        # --thinking off suppresses completely
        ui_off = reporting.UI("off")
        out_off = io.StringIO()
        with contextlib.redirect_stdout(out_off):
            ui_off.thought("**Hidden**")
        self.assertEqual(out_off.getvalue(), "")


    def test_minimax_windows_batch_uses_append_system_prompt_file(self):
        captured = {}
        with tempfile.TemporaryDirectory() as temp:
            base = pathlib.Path(temp)
            repo = base / "repo"
            repo.mkdir()
            out_dir = base / "out"
            out_dir.mkdir()
            prompt_dir = base / "win-prompt-tmp"
            prompt_dir.mkdir()
            args = run_worker.build_parser().parse_intermixed_args(["minimax", "-C", str(repo), "-d", str(out_dir), "fix bug"])
            args.include_user_config = True
            ctx = reporting.Ctx(args, is_review=False, fixed_review_target=False)
            ctx.prompt = "fix bug"
            ctx.uses_cjk = False

            def fake_execute(run_ctx, cmd, **kwargs):
                captured["cmd"] = list(cmd)
                if "--append-system-prompt-file" in cmd:
                    p = pathlib.Path(cmd[cmd.index("--append-system-prompt-file") + 1])
                    captured["sys_file_exists_during_run"] = p.exists()
                    captured["sys_file_text"] = p.read_text(encoding="utf-8")
                    captured["sys_file_path"] = p
                kwargs["sink"].feed(b'{"type":"exec.completed","result":{"status":"succeeded","output":"done"}}\n')
                return 0

            with patch.object(minimax, "WINDOWS", True), \
                    patch.object(minimax, "resolve_bin", return_value=r"C:\npm\mcode.cmd"), \
                    patch.object(runtime, "WINDOWS", True), \
                    patch.object(runtime, "_create_windows_prompt_dir", side_effect=lambda d: d.mkdir(parents=True, exist_ok=True)), \
                    patch.object(tempfile, "gettempdir", return_value=str(prompt_dir)), \
                    patch.object(minimax, "execute", side_effect=fake_execute):
                rc, _, _ = minimax.run_minimax(ctx, reporting.UI("off"))
            self.assertEqual(rc, 0)
            self.assertIn("--append-system-prompt-file", captured["cmd"])
            self.assertNotIn("--append-system-prompt", captured["cmd"])
            self.assertTrue(captured["sys_file_exists_during_run"])
            self.assertIn("do not run git commit or git push", captured["sys_file_text"])
            self.assertFalse(captured["sys_file_path"].exists())


if __name__ == "__main__":
    unittest.main()
