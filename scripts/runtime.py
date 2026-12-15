"""Process groups, Windows jobs, private prompts, pipe readers and signal handling."""
from __future__ import annotations

import codecs
import contextlib
import ctypes
import errno
import json
import ntpath
import os
import pathlib
import queue
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from ctypes import wintypes

from scripts.config import NESTED_HOST_ENV, WINDOWS, _missing_bin_message
from scripts.reporting import ANSI_RE, Ctx, log_error, print_warning, write_private_text

CANCEL_GRACE = 5.0
DRAIN_DEADLINE = 0.5
TERM_GRACE = 1.0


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
            print_warning(msg)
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
                        timeout_term_deadline = time.monotonic() + TERM_GRACE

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
                        grace_until = time.monotonic() + TERM_GRACE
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
