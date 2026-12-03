"""Tests for single-instance locking and crash hooks (sayink/main.py)."""

from __future__ import annotations

import io
import logging
import re
import tempfile
import types

import pytest

import sayink.main as main


@pytest.fixture
def temp_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(main, "_lock_file_path", None, raising=False)
    monkeypatch.setattr(main, "_win_mutex", None, raising=False)
    yield tmp_path
    main.cleanup_lock()


class TestFileLockFallback:
    def test_first_instance_acquires_lock(self, monkeypatch, temp_lock):
        monkeypatch.setattr(main.sys, "platform", "linux")
        assert main.check_single_instance() is True
        assert (temp_lock / "sayink.lock").exists()

    def test_second_instance_blocked_when_pid_alive(self, monkeypatch, temp_lock):
        monkeypatch.setattr(main.sys, "platform", "linux")
        # Windows implements os.kill(pid, 0) as TerminateProcess rather than
        # the POSIX existence probe. Model the intended live-process result so
        # this fallback test is safe and deterministic on the Win11 CI host.
        monkeypatch.setattr(main.os, "kill", lambda _pid, _sig: None)
        assert main.check_single_instance() is True
        # A living PID (our own) in the lock → second check refuses to start.
        (temp_lock / "sayink.lock").write_text(str(__import__("os").getpid()))
        assert main.check_single_instance() is False

    def test_stale_pid_allows_start(self, monkeypatch, temp_lock):
        monkeypatch.setattr(main.sys, "platform", "linux")

        def _dead_pid(pid, sig):
            raise OSError("no such process")

        monkeypatch.setattr(main.os, "kill", _dead_pid)
        (temp_lock / "sayink.lock").write_text("999999")
        assert main.check_single_instance() is True

    def test_cleanup_removes_lock_file(self, monkeypatch, temp_lock):
        monkeypatch.setattr(main.sys, "platform", "linux")
        main.check_single_instance()
        assert (temp_lock / "sayink.lock").exists()
        main.cleanup_lock()
        assert not (temp_lock / "sayink.lock").exists()


class TestWindowsMutex:
    def test_mutex_first_instance(self, monkeypatch):
        monkeypatch.setattr(main.sys, "platform", "win32")

        fake_kernel = types.SimpleNamespace(
            CreateMutexW=lambda a, b, name: 111,
            OpenMutexW=lambda access, inherit, name: 0,
            GetLastError=lambda: 0,
            CloseHandle=lambda h: True,
        )
        fake_windll = types.SimpleNamespace(kernel32=fake_kernel)
        monkeypatch.setattr(main.ctypes, "windll", fake_windll, raising=False)
        monkeypatch.setattr(main, "_win_mutex", None, raising=False)

        assert main.check_single_instance() is True
        assert main._win_mutex == 111
        main._win_mutex = None

    def test_running_legacy_voiceink_blocks_sayink(self, monkeypatch):
        """README: 旧版 VoiceInk 还在运行时，SayInk 不会再起第二个实例。"""
        monkeypatch.setattr(main.sys, "platform", "win32")

        closed = []
        opened = []

        def _open(access, inherit, name):
            opened.append(name)
            return 333 if name == main.LEGACY_MUTEX_NAME else 0

        fake_kernel = types.SimpleNamespace(
            CreateMutexW=lambda a, b, name: 111,
            OpenMutexW=_open,
            GetLastError=lambda: 0,
            CloseHandle=lambda h: closed.append(h),
        )
        fake_windll = types.SimpleNamespace(kernel32=fake_kernel)
        monkeypatch.setattr(main.ctypes, "windll", fake_windll, raising=False)
        monkeypatch.setattr(main, "_win_mutex", None, raising=False)

        assert main.check_single_instance() is False
        assert opened == [main.LEGACY_MUTEX_NAME]
        assert sorted(closed) == [111, 333]
        assert main._win_mutex is None

    def test_mutex_already_exists_blocks(self, monkeypatch):
        monkeypatch.setattr(main.sys, "platform", "win32")

        closed = []
        fake_kernel = types.SimpleNamespace(
            CreateMutexW=lambda a, b, name: 222,
            OpenMutexW=lambda access, inherit, name: 0,
            GetLastError=lambda: 183,  # ERROR_ALREADY_EXISTS
            CloseHandle=lambda h: closed.append(h),
        )
        fake_windll = types.SimpleNamespace(kernel32=fake_kernel)
        monkeypatch.setattr(main.ctypes, "windll", fake_windll, raising=False)
        monkeypatch.setattr(main, "_win_mutex", None, raising=False)

        assert main.check_single_instance() is False
        assert closed == [222]

    def test_exception_after_create_mutex_still_closes_handle(self, monkeypatch, temp_lock):
        monkeypatch.setattr(main.sys, "platform", "win32")

        closed = []

        def _broken_open(access, inherit, name):
            raise OSError("access denied")

        fake_kernel = types.SimpleNamespace(
            CreateMutexW=lambda a, b, name: 444,
            OpenMutexW=_broken_open,
            GetLastError=lambda: 0,
            CloseHandle=lambda h: closed.append(h),
        )
        fake_windll = types.SimpleNamespace(kernel32=fake_kernel)
        monkeypatch.setattr(main.ctypes, "windll", fake_windll, raising=False)

        assert main.check_single_instance() is True
        assert closed == [444]
        assert main._win_mutex is None


class TestLogging:
    def test_setup_logging_writes_rotating_file_and_crash_log(self, tmp_path):
        root = logging.getLogger()
        saved = root.handlers[:]
        try:
            path = main.setup_logging(str(tmp_path))
            logging.getLogger("SayInk").info("落盘测试")
            for handler in root.handlers:
                handler.flush()
            assert path is not None
            assert "落盘测试" in (tmp_path / "sayink.log").read_text(encoding="utf-8")
            assert (tmp_path / "crash.log").exists()
        finally:
            import faulthandler

            faulthandler.disable()
            for handler in root.handlers:
                if handler not in saved:
                    handler.close()
            root.handlers[:] = saved
            if main._crash_file is not None:
                main._crash_file.close()
                main._crash_file = None

    def test_crash_log_is_unbuffered_so_native_dumps_reach_disk(self, tmp_path):
        root = logging.getLogger()
        saved = root.handlers[:]
        try:
            main.setup_logging(str(tmp_path))
            crash = main._crash_file
            assert isinstance(crash, io.FileIO)
            import faulthandler

            faulthandler.dump_traceback(file=crash, all_threads=False)
            dumped = (tmp_path / "crash.log").read_bytes()
            assert b"Stack (most recent call first)" in dumped
        finally:
            import faulthandler

            faulthandler.disable()
            for handler in root.handlers:
                if handler not in saved:
                    handler.close()
            root.handlers[:] = saved
            if main._crash_file is not None:
                main._crash_file.close()
                main._crash_file = None

    def test_setup_logging_honors_sayink_log_level(self, tmp_path, monkeypatch):
        root = logging.getLogger()
        saved = root.handlers[:]
        saved_level = root.level
        try:
            monkeypatch.setenv("SAYINK_LOG_LEVEL", "DEBUG")
            main.setup_logging(str(tmp_path))
            assert root.level == logging.DEBUG
            monkeypatch.setenv("SAYINK_LOG_LEVEL", "NOT-A-LEVEL")
            main.setup_logging(str(tmp_path / "again"))
            assert root.level == logging.INFO
        finally:
            import faulthandler

            faulthandler.disable()
            for handler in root.handlers:
                if handler not in saved:
                    handler.close()
            root.handlers[:] = saved
            root.setLevel(saved_level)
            if main._crash_file is not None:
                main._crash_file.close()
                main._crash_file = None

    def test_setup_logging_without_console_stream(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main.sys, "stderr", None)
        root = logging.getLogger()
        saved = root.handlers[:]
        try:
            main.setup_logging(str(tmp_path))
            assert all(
                not isinstance(h, logging.StreamHandler) or hasattr(h, "baseFilename")
                for h in root.handlers
            )
        finally:
            import faulthandler

            faulthandler.disable()
            for handler in root.handlers:
                if handler not in saved:
                    handler.close()
            root.handlers[:] = saved
            if main._crash_file is not None:
                main._crash_file.close()
                main._crash_file = None


class TestCrashLogSessions:
    @pytest.fixture
    def crash_env(self, monkeypatch, tmp_path):
        import faulthandler

        monkeypatch.setattr(main, "_session_id", None)
        monkeypatch.setattr(main, "_crash_path", None)
        monkeypatch.setattr(main, "_win_mutex", None)
        monkeypatch.setattr(main, "_lock_file_path", None)
        root = logging.getLogger()
        saved = root.handlers[:]
        yield tmp_path
        faulthandler.disable()
        for handler in root.handlers:
            if handler not in saved:
                handler.close()
        root.handlers[:] = saved
        if main._crash_file is not None:
            main._crash_file.close()
            main._crash_file = None

    def test_primary_session_header_and_clean_exit_trailer(self, crash_env):
        import faulthandler

        from sayink.version import __version__

        main.setup_logging(str(crash_env))
        sid = main.begin_crash_session(silent=True)
        assert re.fullmatch(r"[0-9a-f]{8}", sid)
        text = (crash_env / "crash.log").read_text(encoding="utf-8")
        assert "[SESSION START]" in text
        assert f"SayInk {__version__}" in text
        assert f"pid={main.os.getpid()}" in text
        assert "silent=True" in text and f"session={sid}" in text

        main.cleanup_lock()
        assert main._crash_file is None
        assert not faulthandler.is_enabled()
        lines = (crash_env / "crash.log").read_text(encoding="utf-8").splitlines()
        assert lines[-1].startswith(f"[SESSION CLEAN EXIT] {sid}")
        main.cleanup_lock()  # idempotent: no second trailer
        assert (crash_env / "crash.log").read_text(encoding="utf-8").count("CLEAN EXIT") == 1

    def test_oversized_crash_log_is_trimmed_at_line_boundary_and_rearmed(self, crash_env):
        import faulthandler

        line = b"Thread 0x0000 (most recent call first): filler filler filler\n"
        old = line * ((main.CRASH_LOG_TRIM_THRESHOLD // len(line)) + 50)
        (crash_env / "crash.log").write_bytes(b"OLDEST-MARKER\n" + old)

        main.setup_logging(str(crash_env))
        sid = main.begin_crash_session(silent=False)
        data = (crash_env / "crash.log").read_bytes()
        assert b"OLDEST-MARKER" not in data
        assert len(data) <= main.CRASH_LOG_TRIM_KEEP + 512
        assert data.startswith(line)  # cut at a line start, not mid-line
        assert f"session={sid}".encode() in data
        assert not (crash_env / "crash.log.tmp").exists()

        assert faulthandler.is_enabled()
        assert isinstance(main._crash_file, io.FileIO)
        faulthandler.dump_traceback(file=main._crash_file, all_threads=False)
        assert b"Stack (most recent call first)" in (crash_env / "crash.log").read_bytes()

    def test_small_crash_log_is_left_alone(self, crash_env):
        path = crash_env / "crash.log"
        path.write_bytes(b"previous session dump\n")
        assert main._trim_crash_log(str(path)) is False
        assert path.read_bytes() == b"previous session dump\n"

    def test_unavailable_crash_log_is_best_effort(self, crash_env, monkeypatch):
        monkeypatch.setattr(main, "_crash_file", None)
        monkeypatch.setattr(main, "_crash_path", str(crash_env / "missing" / "crash.log"))
        sid = main.begin_crash_session(silent=False)
        assert sid and main._session_id == sid
        main.cleanup_lock()
        assert not (crash_env / "missing").exists()


class TestActivation:
    def test_second_instance_reaches_running_server(self, _qapp_session, monkeypatch):
        monkeypatch.setattr(main, "activation_server_name", lambda: "SayInk-activate-test")
        calls = []
        server = main.start_activation_server(lambda: calls.append("show"))
        assert server is not None
        try:
            import threading

            result = {}
            worker = threading.Thread(
                target=lambda: result.setdefault("ok", main._activate_running_instance())
            )
            worker.start()
            from PyQt6.QtCore import QDeadlineTimer

            deadline = QDeadlineTimer(3000)
            while worker.is_alive() and not deadline.hasExpired():
                _qapp_session.processEvents()
            worker.join(1)
            for _ in range(20):
                _qapp_session.processEvents()
            assert result.get("ok") is True
            assert calls == ["show"]
        finally:
            server.close()

    def test_no_running_server_returns_false(self, _qapp_session, monkeypatch):
        monkeypatch.setattr(main, "activation_server_name", lambda: "SayInk-activate-none")
        assert main._activate_running_instance() is False

    def test_is_silent_launch_recognizes_autostart_and_minimized_flags(self):
        assert main.is_silent_launch(["SayInk.exe"]) is False
        assert main.is_silent_launch(["SayInk.exe", "--autostart"]) is True
        assert main.is_silent_launch(["SayInk.exe", "--silent"]) is True
        assert main.is_silent_launch(["SayInk.exe", "-m"]) is True

    def test_existing_instance_suppresses_modal_unless_legacy_voiceink(self, monkeypatch):
        popped = []
        monkeypatch.setattr(main, "_activate_running_instance", lambda **_: False)
        monkeypatch.setattr(main, "_focus_existing_sayink_window", lambda: False)
        monkeypatch.setattr(main, "_last_block_reason", "sayink")
        # Default manual relaunch does not pop blocking MessageBoxW for same-app SayInk.
        main._handle_existing_instance(retries=1, retry_delay_s=0.0)
        assert popped == []

        # Legacy VoiceInk conflict still notifies via message box.
        monkeypatch.setattr(main, "_last_block_reason", "legacy_voiceink")
        main._handle_existing_instance(
            retries=1,
            retry_delay_s=0.0,
            message_box=popped.append,
        )
        assert len(popped) == 1
        assert "VoiceInk" in popped[0]


class TestExceptionHooks:
    def test_hooks_installed(self, monkeypatch):
        import sys as _sys
        import threading as _threading

        monkeypatch.setattr(_sys, "excepthook", _sys.excepthook)
        monkeypatch.setattr(_threading, "excepthook", _threading.excepthook)
        log = logging.getLogger("SayInk-test-hooks")
        main._install_exception_hooks(log)

        assert _sys.excepthook is not None
        assert _threading.excepthook is not None

    def test_excepthook_logs_non_keyboard_interrupt(self, monkeypatch, caplog):
        import sys as _sys
        import threading as _threading

        monkeypatch.setattr(_sys, "excepthook", _sys.excepthook)
        monkeypatch.setattr(_threading, "excepthook", _threading.excepthook)
        log = logging.getLogger("SayInk-test-hooks2")
        main._install_exception_hooks(log)

        with caplog.at_level(logging.CRITICAL):
            try:
                raise ValueError("boom")
            except ValueError:
                _sys.excepthook(*_sys.exc_info())
        assert any("未捕获异常" in r.message for r in caplog.records)

    def test_threading_hook_ignores_system_exit(self, monkeypatch, caplog):
        import sys as _sys
        import threading as _threading

        monkeypatch.setattr(_sys, "excepthook", _sys.excepthook)
        monkeypatch.setattr(_threading, "excepthook", _threading.excepthook)
        log = logging.getLogger("SayInk-test-hooks3")
        main._install_exception_hooks(log)

        args = types.SimpleNamespace(
            exc_type=SystemExit,
            exc_value=SystemExit(),
            exc_traceback=None,
            thread=None,
        )
        with caplog.at_level(logging.CRITICAL, logger="SayInk-test-hooks3"):
            _threading.excepthook(args)
        assert caplog.records == []
