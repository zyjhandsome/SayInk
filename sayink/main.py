import sys
import os
import re
import time
import atexit
import logging
import threading
import ctypes
from ctypes import wintypes

_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

_lock_file_path: str | None = None
_win_mutex = None
_last_block_reason: str | None = None

MUTEX_NAME = "Local\\SayInk_Single_Instance_Mutex"
# VoiceInk ≤ 2.1.0 (same program, old name) owns this one while it runs. A
# SayInk started next to it would record the same hotkey twice.
LEGACY_MUTEX_NAME = "Local\\VoiceInk_Single_Instance_Mutex"
_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183
_STILL_ACTIVE = 259
_MB_OK_INFO = 0x00000040 | 0x00010000  # MB_ICONINFORMATION | MB_SETFOREGROUND

# 在 main() 配置日志前，使用临时 logger
_log = logging.getLogger("SayInk")
_configured_kernel32 = None


def _configure_kernel32_signatures(dll):
    """Bind explicit 64-bit HANDLE/BOOL/DWORD signatures so 64-bit handles never truncate."""
    if hasattr(dll.CreateMutexW, "argtypes"):
        dll.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        dll.CreateMutexW.restype = wintypes.HANDLE
    if hasattr(dll.OpenMutexW, "argtypes"):
        dll.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        dll.OpenMutexW.restype = wintypes.HANDLE
    open_proc = getattr(dll, "OpenProcess", None)
    if open_proc is not None and hasattr(open_proc, "argtypes"):
        open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_proc.restype = wintypes.HANDLE
    get_exit = getattr(dll, "GetExitCodeProcess", None)
    if get_exit is not None and hasattr(get_exit, "argtypes"):
        get_exit.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_exit.restype = wintypes.BOOL
    if hasattr(dll.CloseHandle, "argtypes"):
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL
    return dll


def _resolve_kernel32():
    """Return `(kernel32_obj, uses_ctypes_last_error)` honoring test monkeypatches."""
    global _configured_kernel32
    windll_obj = getattr(ctypes, "windll", None)
    current = getattr(windll_obj, "kernel32", None)
    if (
        sys.platform == "win32"
        and hasattr(ctypes, "WinDLL")
        and isinstance(current, ctypes.WinDLL)
    ):
        if _configured_kernel32 is None:
            _configured_kernel32 = _configure_kernel32_signatures(
                ctypes.WinDLL("kernel32", use_last_error=True)
            )
        return _configured_kernel32, True
    if current is not None:
        _configure_kernel32_signatures(current)
    return current, False


def _close_mutex_handle(handle) -> None:
    if not handle:
        return
    k32, _ = _resolve_kernel32()
    if k32 is not None:
        k32.CloseHandle(handle)


def last_block_reason() -> str | None:
    """Return `'sayink'`, `'legacy_voiceink'`, `'lock_file'`, or `None` after `check_single_instance()`."""
    return _last_block_reason


def _legacy_instance_running(kernel32, *, use_ctypes_err: bool = False) -> bool:
    if use_ctypes_err:
        ctypes.set_last_error(0)
    handle = kernel32.OpenMutexW(_SYNCHRONIZE, False, LEGACY_MUTEX_NAME)
    if not handle:
        err = (
            ctypes.get_last_error()
            if use_ctypes_err
            else (kernel32.GetLastError() if hasattr(kernel32, "GetLastError") else 0)
        )
        return err == _ERROR_ACCESS_DENIED
    kernel32.CloseHandle(handle)
    return True


def _pid_is_running(pid: int) -> bool:
    """Non-destructively probe whether *pid* is alive (os.kill(pid, 0) terminates on Windows)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32, use_ctypes_err = _resolve_kernel32()
        open_proc = getattr(kernel32, "OpenProcess", None) if kernel32 is not None else None
        if open_proc is None and hasattr(ctypes, "WinDLL"):
            kernel32 = _configure_kernel32_signatures(
                ctypes.WinDLL("kernel32", use_last_error=True)
            )
            open_proc = kernel32.OpenProcess
            use_ctypes_err = True
        if open_proc is None:
            return False
        if use_ctypes_err:
            ctypes.set_last_error(0)
        handle = open_proc(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = (
                ctypes.get_last_error()
                if use_ctypes_err
                else (kernel32.GetLastError() if hasattr(kernel32, "GetLastError") else 0)
            )
            return err == _ERROR_ACCESS_DENIED
        try:
            get_exit = getattr(kernel32, "GetExitCodeProcess", None)
            if get_exit is None:
                return True
            exit_code = wintypes.DWORD()
            if not get_exit(handle, ctypes.byref(exit_code)):
                return True
            return int(exit_code.value) == _STILL_ACTIVE
        finally:
            close_fn = getattr(kernel32, "CloseHandle", None)
            if close_fn is not None:
                close_fn(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def check_single_instance() -> bool:
    """Ensure only one instance of SayInk runs at a time."""
    global _last_block_reason
    _last_block_reason = None

    if sys.platform == "win32":
        # 使用 ctypes 创建 Windows 互斥锁（显式声明 64 位 HANDLE + use_last_error）
        mutex = None
        kernel32 = None
        try:
            mutex_name = MUTEX_NAME
            kernel32, use_ctypes_err = _resolve_kernel32()
            if use_ctypes_err:
                ctypes.set_last_error(0)

            mutex = kernel32.CreateMutexW(None, False, mutex_name)
            last_error = ctypes.get_last_error() if use_ctypes_err else kernel32.GetLastError()

            if last_error == _ERROR_ALREADY_EXISTS or (not mutex and last_error == _ERROR_ACCESS_DENIED):
                # 互斥锁已存在（或由提权实例持有），说明已有实例运行
                _last_block_reason = "sayink"
                if mutex:
                    kernel32.CloseHandle(mutex)
                return False

            if _legacy_instance_running(kernel32, use_ctypes_err=use_ctypes_err):
                _last_block_reason = "legacy_voiceink"
                _log.warning("检测到旧版 VoiceInk 正在运行，SayInk 不再启动第二个实例")
                if mutex:
                    kernel32.CloseHandle(mutex)
                return False

            global _win_mutex
            _win_mutex = mutex
            mutex = None
            return True
        except Exception as e:
            if mutex:
                try:
                    if kernel32 is not None:
                        kernel32.CloseHandle(mutex)
                    else:
                        _close_mutex_handle(mutex)
                except Exception:
                    pass
            _log.warning("互斥锁创建失败，使用文件锁: %s", e)

    # 非 Windows 或互斥锁失败时，使用文件锁
    global _lock_file_path
    import tempfile
    lock_file = os.path.join(tempfile.gettempdir(), "sayink.lock")
    _lock_file_path = lock_file

    try:
        if os.path.exists(lock_file):
            with open(lock_file, "r") as f:
                old_pid_str = f.read().strip()
            if old_pid_str.isdigit():
                old_pid = int(old_pid_str)
                if _pid_is_running(old_pid):
                    # 进程存在，说明已有实例
                    _last_block_reason = "lock_file"
                    return False

        with open(lock_file, "w") as f:
            f.write(str(os.getpid()))
        return True
    except OSError as e:
        _log.warning("文件锁创建失败: %s", e)
        return True


def cleanup_lock():
    """清理单实例锁（幂等，可在退出排空前提前调用）"""
    global _win_mutex, _lock_file_path, _crash_file

    # Windows: 关闭互斥锁句柄
    if _win_mutex:
        try:
            _close_mutex_handle(_win_mutex)
        except Exception:
            pass
        _win_mutex = None

    # 文件锁: 删除锁文件
    if _lock_file_path:
        try:
            os.remove(_lock_file_path)
        except OSError:
            pass
        _lock_file_path = None

    if _crash_file is not None:
        if _session_id:
            try:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                _crash_file.write(f"[SESSION CLEAN EXIT] {_session_id} {stamp}\n".encode("utf-8"))
            except (OSError, ValueError):
                pass
        try:
            import faulthandler

            faulthandler.disable()
            _crash_file.close()
        except Exception:
            pass
        _crash_file = None


def release_instance_lock(activation_server=None) -> None:
    """Close the activation pipe and release the single-instance lock idempotently."""
    if activation_server is not None:
        try:
            activation_server.close()
        except Exception:
            pass
    cleanup_lock()


def _install_exception_hooks(log: logging.Logger):
    """Install global exception handlers so crashes are logged, not silently lost."""

    def _excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        log.critical("未捕获异常", exc_info=(exc_type, exc_value, exc_tb))

    def _threading_excepthook(args):
        if args.exc_type is SystemExit:
            return
        log.critical(
            "线程 %s 未捕获异常", args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _threading_excepthook


_SILENT_LAUNCH_FLAGS = frozenset({"--autostart", "--silent", "--minimized", "-m"})


def is_silent_launch(argv: list[str] | tuple[str, ...] | None = None) -> bool:
    """True when launched via Windows auto-start or explicit silent/minimized flag."""
    args = sys.argv[1:] if argv is None else argv
    return any(str(arg).strip().lower() in _SILENT_LAUNCH_FLAGS for arg in args)


def _windows_session_suffix() -> str:
    if sys.platform != "win32":
        return ""
    try:
        sid = wintypes.DWORD(0)
        if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return f"-s{int(sid.value)}"
    except Exception:
        pass
    return ""


def activation_server_name() -> str:
    import getpass

    try:
        user = getpass.getuser()
    except Exception:
        user = "default"
    # Scope the pipe to the current Windows desktop session so it matches the Local\ mutex.
    return f"SayInk-activate-{user}{_windows_session_suffix()}"


def _send_command_to_running_instance(
    payload: bytes,
    *,
    retries: int = 1,
    retry_delay_s: float = 0.25,
) -> bool:
    """Send an IPC command line (e.g. ``b'show\\n'`` or ``b'QUIT\\n'``) to the running instance."""
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            from PyQt6.QtCore import QCoreApplication
            from PyQt6.QtNetwork import QLocalSocket

            _app = QCoreApplication.instance() or QCoreApplication(sys.argv)
            sock = QLocalSocket()
            try:
                sock.connectToServer(activation_server_name())
                if sock.waitForConnected(1000):
                    sock.write(payload)
                    sock.flush()
                    sock.waitForBytesWritten(1000)
                    sock.disconnectFromServer()
                    return True
            finally:
                abort_fn = getattr(sock, "abort", None)
                if callable(abort_fn):
                    abort_fn()
        except Exception:
            pass
        if attempt + 1 < attempts and retry_delay_s > 0:
            time.sleep(retry_delay_s)
    return False


def _activate_running_instance(*, retries: int = 1, retry_delay_s: float = 0.25) -> bool:
    """Ask the running instance to show its window instead of exiting silently."""
    return _send_command_to_running_instance(b"show\n", retries=retries, retry_delay_s=retry_delay_s)


def _quit_running_instance(*, retries: int = 1, retry_delay_s: float = 0.2) -> bool:
    """Ask the running instance (including tray-only mode) to flush data and quit cleanly."""
    return _send_command_to_running_instance(b"QUIT\n", retries=retries, retry_delay_s=retry_delay_s)


def _notify_already_running(reason: str | None = None, *, message_box=None) -> str:
    """Log and surface a friendly notice when an existing instance cannot be activated."""
    if reason == "legacy_voiceink":
        msg = (
            "检测到旧版 VoiceInk 正在后台运行。\n"
            "请先在系统托盘退出旧版 VoiceInk，再启动 SayInk（避免重复监听同一快捷键）。"
        )
    else:
        msg = (
            "SayInk 已在后台运行（或正在启动中）。\n"
            "可在屏幕右下角系统托盘找到麦克风图标打开主界面。"
        )
    _log.warning(msg.replace("\n", " "))
    if message_box is not None:
        message_box(msg)
        return msg
    if (
        sys.platform == "win32"
        and not os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() != "offscreen"
    ):
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.MessageBoxW.argtypes = [
                wintypes.HWND,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.UINT,
            ]
            user32.MessageBoxW.restype = ctypes.c_int
            user32.MessageBoxW(None, msg, "SayInk", _MB_OK_INFO)
        except Exception:
            pass
    return msg


def _focus_existing_sayink_window() -> bool:
    """Best-effort Win32 fallback to bring an existing SayInk MainWindow forward."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.FindWindowW(None, "SayInk")
        if hwnd and user32.IsWindow(hwnd):
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            else:
                user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False


def _handle_existing_instance(
    *,
    retries: int = 20,
    retry_delay_s: float = 0.25,
    message_box=None,
    silent: bool = False,
) -> bool:
    """Wake the running instance if reachable; avoid blocking modal popups for normal relaunches."""
    reason = last_block_reason()
    if reason == "legacy_voiceink":
        _notify_already_running(reason, message_box=message_box)
        return False
    if silent:
        _log.info("检测到 SayInk 已在后台运行，开机自启进程静默退出")
        return True
    if _activate_running_instance(retries=retries, retry_delay_s=retry_delay_s):
        return True
    if _focus_existing_sayink_window():
        return True
    if message_box is not None:
        _notify_already_running(reason, message_box=message_box)
    else:
        _log.warning("SayInk 已在运行但管道唤醒超时，静默退出而不弹出阻塞提示框")
    return False


def start_activation_server(on_activate, *, on_quit=None):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtNetwork import QLocalServer, QLocalSocket

    server = QLocalServer()
    name = activation_server_name()
    if not server.listen(name):
        probe = QLocalSocket()
        live_peer = False
        try:
            probe.connectToServer(name)
            live_peer = bool(probe.waitForConnected(80))
        finally:
            probe.abort()
        if not live_peer:
            QLocalServer.removeServer(name)
            server.listen(name)
        if not server.isListening():
            _log.warning("唤起服务启动失败: %s", server.errorString())
            return None

    def _bind_connection(conn) -> None:
        buf = bytearray()
        dispatched = False

        def _dispatch(force_default: bool = False) -> None:
            nonlocal dispatched
            if dispatched:
                return
            try:
                if conn.bytesAvailable():
                    buf.extend(bytes(conn.readAll()))
            except RuntimeError:
                pass
            if b"\n" not in buf and not force_default:
                return
            dispatched = True
            cmd = bytes(buf).strip().decode("utf-8", errors="ignore").upper()
            if cmd == "QUIT":
                if callable(on_quit):
                    on_quit()
            else:
                on_activate()

        def _on_disconnected() -> None:
            _dispatch(True)
            conn.deleteLater()

        already_closed = conn.state() == QLocalSocket.LocalSocketState.UnconnectedState
        _dispatch(already_closed)
        if already_closed:
            conn.deleteLater()
            return
        conn.readyRead.connect(lambda: _dispatch(False))
        conn.disconnected.connect(_on_disconnected)
        if not dispatched:
            QTimer.singleShot(150, lambda: _dispatch(True))

    def _on_connection():
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                break
            _bind_connection(conn)

    server.newConnection.connect(_on_connection)
    return server


LOG_FILE_MAX_BYTES = 1_000_000
LOG_FILE_BACKUPS = 3
CRASH_LOG_TRIM_THRESHOLD = 1 << 20  # 1 MiB
CRASH_LOG_TRIM_KEEP = 256 * 1024
_crash_file = None
_crash_path: str | None = None
_session_id: str | None = None

_LOG_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|x[_-]?api[_-]?key|auth[_-]?token|secret|key|token|sig|signature)=)"
    r"(?!\[REDACTED\])([^&#\s\"'<>)\],;]+)"
)
_LOG_KV_API_KEY_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|x[_-]?api[_-]?key)\s*[:=]\s*['\"]?)(?!\[REDACTED\])([^\s\"'<>;&,)\]]+)"
)
_LOG_USERINFO_RE = re.compile(r"(?i)((?:https?|wss?)://)(?!\[REDACTED\]@)([^/\s\"'<>@]+@)")
_LOG_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)(?!\[REDACTED\])([^\s\"'<>;&,)\]]+)")


def redact_log_secrets(text: str) -> str:
    """Redact Bearer tokens, URL query secrets, and inline API keys from log strings."""
    if not text:
        return text
    out = _LOG_QUERY_SECRET_RE.sub(r"\1[REDACTED]", text)
    out = _LOG_KV_API_KEY_RE.sub(r"\1[REDACTED]", out)
    out = _LOG_USERINFO_RE.sub(r"\1[REDACTED]@", out)
    return _LOG_BEARER_RE.sub(r"\1[REDACTED]", out)


class SecretRedactingFilter(logging.Filter):
    """Scrub credentials from formatted log messages and exception tracebacks before output."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_log_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
            if record.exc_info and record.exc_info[1] is not None and not record.exc_text:
                exc_str = str(record.exc_info[1])
                if redact_log_secrets(exc_str) != exc_str:
                    record.exc_text = redact_log_secrets(
                        logging.Formatter().formatException(record.exc_info)
                    )
                    record.exc_info = None
            elif record.exc_text:
                record.exc_text = redact_log_secrets(record.exc_text)
        except Exception:
            pass
        return True


def _http_wire_logging_enabled() -> bool:
    val = os.environ.get("SAYINK_LOG_HTTP_WIRE", "").strip().lower()
    return val in {"1", "true", "yes", "on"}


def sweep_playback_temp_dir(
    temp_root: str | os.PathLike[str] | None = None,
    *,
    max_age_s: float = 0.0,
) -> int:
    """Remove leftover meeting playback ``.wav`` copies in ``%TEMP%\\sayink-playback``."""
    import tempfile
    from pathlib import Path

    removed = 0
    try:
        base = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
        playback_dir = base / "sayink-playback"
        if not playback_dir.is_dir() or playback_dir.is_symlink():
            return 0
        cutoff = time.time() - float(max_age_s) if max_age_s > 0 else None
        for wav_file in list(playback_dir.glob("*.wav")):
            try:
                if not wav_file.is_file() or wav_file.is_symlink():
                    continue
                if cutoff is not None and wav_file.stat().st_mtime >= cutoff:
                    continue
                wav_file.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def log_dir() -> str:
    from sayink.user_data import user_data_dir

    return os.path.join(str(user_data_dir()), "logs")


def setup_logging(directory: str | None = None) -> str | None:
    """Log to a rotating file; the windowed build has no console to read."""
    import faulthandler
    from logging.handlers import RotatingFileHandler

    global _crash_file, _crash_path
    directory = directory or log_dir()
    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)s %(threadName)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handlers: list[logging.Handler] = []
    log_path = None
    try:
        os.makedirs(directory, exist_ok=True)
        log_path = os.path.join(directory, "sayink.log")
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUPS,
            encoding="utf-8",
        )
        file_handler.setFormatter(fmt)
        handlers.append(file_handler)
        # Native crashes (ONNX Runtime, PortAudio) never reach excepthook.
        # A buffered text file can vanish with the process before the dump is flushed.
        if _crash_file is not None:
            try:
                faulthandler.disable()
                _crash_file.close()
            except (OSError, ValueError, RuntimeError):
                pass
            _crash_file = None
        _crash_path = os.path.join(directory, "crash.log")
        _crash_file = open(_crash_path, "ab", buffering=0)  # noqa: SIM115
        faulthandler.enable(file=_crash_file, all_threads=True)
    except OSError as exc:
        log_path = None
        if sys.stderr is not None:
            sys.stderr.write(f"SayInk: 无法写入日志目录 {directory}: {exc}\n")
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%H:%M:%S"))
        handlers.append(console)
    secret_filter = SecretRedactingFilter()
    for handler in handlers:
        handler.addFilter(secret_filter)
    level = _configured_log_level()
    logging.basicConfig(level=level, handlers=handlers, force=True)
    root_logger = logging.getLogger()
    root_logger.filters[:] = [
        f for f in root_logger.filters if not isinstance(f, SecretRedactingFilter)
    ]
    root_logger.addFilter(secret_filter)
    if _http_wire_logging_enabled():
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        logging.getLogger("httpcore").setLevel(logging.NOTSET)
    else:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    return log_path


def _trim_crash_log(
    path: str,
    *,
    max_bytes: int = CRASH_LOG_TRIM_THRESHOLD,
    keep_bytes: int = CRASH_LOG_TRIM_KEEP,
) -> bool:
    """Keep only the newest ~*keep_bytes* of *path*, cut at a line start. Raises OSError."""
    size = os.path.getsize(path)
    if size <= max_bytes:
        return False
    with open(path, "rb") as f:
        f.seek(max(0, size - keep_bytes))
        tail = f.read()
    newline = tail.find(b"\n")
    if newline >= 0:
        tail = tail[newline + 1:]
    tmp_path = path + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(tail)
    os.replace(tmp_path, path)
    return True


def begin_crash_session(*, silent: bool) -> str:
    """Mark a new primary-instance session in crash.log; returns the short session id.

    Best effort: if crash.log is unavailable this only returns the id.
    """
    global _crash_file, _session_id
    import faulthandler
    import secrets

    session_id = secrets.token_hex(4)
    _session_id = session_id
    if _crash_file is None or not _crash_path:
        return session_id
    try:
        if os.path.getsize(_crash_path) > CRASH_LOG_TRIM_THRESHOLD:
            # faulthandler holds the fd: detach it before the file is replaced.
            faulthandler.disable()
            try:
                _crash_file.close()
            except OSError:
                pass
            _crash_file = None
            try:
                _trim_crash_log(_crash_path)
            except OSError:
                pass
            _crash_file = open(_crash_path, "ab", buffering=0)  # noqa: SIM115
            faulthandler.enable(file=_crash_file, all_threads=True)
    except (OSError, ValueError, RuntimeError):
        pass
    if _crash_file is None:
        return session_id
    try:
        from sayink.version import __version__

        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        header = (
            f"\n===== [SESSION START] {stamp} SayInk {__version__} "
            f"pid={os.getpid()} silent={silent} session={session_id} =====\n"
        )
        _crash_file.write(header.encode("utf-8"))
    except (OSError, ValueError):
        pass
    return session_id


def _configured_log_level() -> int:
    """``SAYINK_LOG_LEVEL=DEBUG`` makes device and clipboard diagnostics visible."""
    name = os.environ.get("SAYINK_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, name, None)
    if not isinstance(level, int):
        return logging.INFO
    return level


def main():
    if sys.argv[1:] == ["--startup-smoke-test"]:
        # Run before the single-instance lock, settings, and audio devices.
        try:
            from PyQt6.QtWidgets import QApplication, QWidget

            app = QApplication(sys.argv[:1])
            widget = QWidget()
            widget.winId()
            widget.close()
            app.quit()
        except (ImportError, OSError):
            sys.exit(1)
        return

    if sys.argv[1:] == ["--quit-running"]:
        sys.exit(0 if _quit_running_instance(retries=3, retry_delay_s=0.15) else 1)

    setup_logging()
    log = logging.getLogger("SayInk")
    _install_exception_hooks(log)
    silent_launch = is_silent_launch(sys.argv[1:])

    if not check_single_instance():
        _handle_existing_instance(silent=silent_launch)
        sys.exit(0)

    atexit.register(cleanup_lock)
    session_id = begin_crash_session(silent=silent_launch)
    swept_wavs = sweep_playback_temp_dir()
    if swept_wavs:
        log.info("启动清理遗留回放临时音频 %d 个", swept_wavs)
    log.info("SayInk 启动中 (silent=%s, session=%s)...", silent_launch, session_id)

    if sys.platform == "win32":
        from sayink.platform.windows_identity import set_windows_app_user_model_id
        from sayink.ui.tray_icon import _install_helper_creation_guard

        # Before QApplication. Its constructor creates captioned observer
        # windows, and a tray click while startup is still busy shows one.
        set_windows_app_user_model_id()
        _install_helper_creation_guard()

    from PyQt6.QtWidgets import QApplication

    qt_argv = [sys.argv[0]] + [
        arg for arg in sys.argv[1:] if str(arg).strip().lower() not in _SILENT_LAUNCH_FLAGS
    ]
    app = QApplication(qt_argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("SayInk")
    if sys.platform == "win32":
        from sayink.ui.tray_icon import (
            _bind_helper_guard,
            _hide_tray_message_window,
            warm_win32_accessibility,
        )

        _bind_helper_guard()
        _hide_tray_message_window()
        warm_win32_accessibility()

    say_ink = None
    _early_activate_requested = False
    _early_quit_requested = False

    def _dispatch_activation() -> None:
        nonlocal _early_activate_requested
        if say_ink is not None:
            say_ink.show_main_window()
        else:
            _early_activate_requested = True

    def _dispatch_quit() -> None:
        nonlocal _early_quit_requested
        if say_ink is not None:
            say_ink.quit_for_external_request()
        else:
            _early_quit_requested = True
            app.quit()

    _activation_server = start_activation_server(_dispatch_activation, on_quit=_dispatch_quit)

    from sayink.ui.tray_icon import create_microphone_icon
    app.setWindowIcon(create_microphone_icon(recording=False, size=64))

    # Windows: AppUserModelID + Start Menu shortcut (deferred off main thread)
    from sayink.platform.windows_identity import configure_windows_app_identity
    configure_windows_app_identity(app, background_shortcut=True)

    from PyQt6.QtCore import Qt

    from sayink.ui.app_styles import DropDownComboStyle
    app.setStyle(DropDownComboStyle("Fusion"))
    # Windows' "slide open combo boxes" rolls a snapshot of the popup, then
    # swaps in the real one; the swap reads as a flash on dark surfaces.
    app.setEffectEnabled(Qt.UIEffect.UI_AnimateCombo, False)

    from sayink.config import Config
    from sayink.ui.theme import apply_theme

    _boot_config = Config()
    apply_theme(app, mode=_boot_config.get("appearance.theme_mode", "dark"))

    from sayink.app import App

    _instance_released = False

    def _release_once() -> None:
        nonlocal _activation_server, _instance_released
        if _instance_released:
            return
        _instance_released = True
        srv, _activation_server = _activation_server, None
        release_instance_lock(srv)

    # Reuse it: a second Config would not see a plaintext API key the first one
    # already moved out of config.json when Credential Manager was unreadable.
    say_ink = App(_boot_config, on_release_instance_lock=_release_once)
    set_fallback_sm = getattr(app, "setFallbackSessionManagementEnabled", None)
    if callable(set_fallback_sm):
        set_fallback_sm(False)
    commit_sig = getattr(app, "commitDataRequest", None)
    if commit_sig is not None and hasattr(commit_sig, "connect"):
        commit_sig.connect(lambda _mgr: say_ink.commit_session_data())
    about_to_quit_sig = getattr(app, "aboutToQuit", None)
    if about_to_quit_sig is not None and hasattr(about_to_quit_sig, "connect"):
        about_to_quit_sig.connect(say_ink.commit_session_data)
    if _early_quit_requested:
        say_ink.quit_for_external_request()
        _release_once()
        sys.exit(0)
    open_window_on_boot = (not silent_launch) or _early_activate_requested
    _early_activate_requested = False
    say_ink.start(show_main=open_window_on_boot)

    exit_code = app.exec()
    _release_once()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
