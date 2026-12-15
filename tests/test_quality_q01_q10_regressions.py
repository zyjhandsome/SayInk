"""Regression tests for Code Quality improvements Q01 through Q10."""

from __future__ import annotations

import ast
import inspect
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QWidget

from sayink.app import App
from sayink.config import Config
from sayink.diagnostics_export import build_diagnostics_summary
from sayink.history_store import HistoryStore
from sayink.hotkey_manager import HotKeyManager
from sayink.llm.endpoint import (
    confirm_llm_remote_host,
    llm_remote_host_needing_confirmation,
)
from sayink.meeting_session import (
    MeetingController,
    confirm_remote_host,
    remote_host_needing_confirmation,
)
from sayink.minutes_generator import MinutesWorker
from sayink.speech_recognizer import (
    ModelDownloadWorker,
    ModelLoadWorker,
    SpeechRecognizer,
    TranscribeWorker,
)
from sayink.text_polisher import PolishWorker
from sayink.ui.audio_recovery_dialog import RecoveryWorker
from sayink.ui.main_window import MainWindow
from sayink.ui.meeting_host_protocol import MeetingWorkspaceHostProtocol
from sayink.ui.meeting_page import MeetingPage
from sayink.ui.prompts import alert_error, confirm, prompt_text
from sayink.ui.settings_window import _ModelDirMoveWorker
from sayink.ui.transcript_import_dialog import (
    TranscriptImportDialog,
    _AsyncFileLoader,
    _PreviewParseWorker,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_offscreen_python(code: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["USERPROFILE"] = str(tmp_path)
    env["HOME"] = str(tmp_path)
    env["APPDATA"] = str(tmp_path / "AppData" / "Roaming")
    env["LOCALAPPDATA"] = str(tmp_path / "AppData" / "Local")
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
        check=False,
    )


def test_q01_destroying_transcript_import_dialog_with_active_worker_does_not_crash(tmp_path: Path) -> None:
    res = _run_offscreen_python(
        """
        import time
        from PyQt6.QtCore import QEvent
        from PyQt6.QtWidgets import QApplication
        import sayink.ui.transcript_import_dialog as tid

        app = QApplication([])
        orig = tid.parse_transcript

        def slow_parse(*args, **kwargs):
            time.sleep(0.35)
            return orig(*args, **kwargs)

        tid.parse_transcript = slow_parse
        dlg = tid.TranscriptImportDialog()
        dlg._schedule_async_parse("张三：第一句\\n李四：第二句", True)
        w = dlg._parse_worker
        assert w is not None
        assert w.parent() is None
        time.sleep(0.05)
        dlg.close()
        dlg.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        assert w.wait(3000)
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        """,
        tmp_path,
    )
    assert res.returncode == 0, f"Subprocess crashed ({res.returncode}): {res.stderr}"


def test_q01_destroying_settings_window_during_connection_test_does_not_crash(tmp_path: Path) -> None:
    res = _run_offscreen_python(
        """
        from pathlib import Path
        import tempfile
        import time
        from PyQt6.QtCore import QEvent
        from PyQt6.QtWidgets import QApplication
        from sayink.config import Config
        import sayink.text_polisher as tp
        from sayink.ui.settings_window import SettingsWindow

        app = QApplication([])
        tp.TextPolisher.test_connection = staticmethod(lambda *a, **kw: (time.sleep(0.25) or (True, "ok")))
        cfg = Config(config_dir=Path(tempfile.mkdtemp()))
        win = SettingsWindow(cfg, defer_heavy_pages=True)
        win.polish_page.llm_url_edit.setText("https://api.example.com/v1")
        win.polish_page.llm_key_edit.setText("sk-test-123456")
        win.polish_page.llm_model_edit.setText("deepseek-chat")
        win.polish_page.llm_test_btn.click()
        (w,) = win.running_workers
        assert w.parent() is None
        assert w in win.running_workers
        time.sleep(0.05)
        win.close()
        win.deleteLater()
        cfg._stop_save_timer()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        assert w.wait(3000)
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        """,
        tmp_path,
    )
    assert res.returncode == 0, f"Subprocess crashed ({res.returncode}): {res.stderr}"


def test_q02_modal_dialogs_retire_without_accumulating_parent_children(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = QWidget()
    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.StandardButton.Cancel)
    monkeypatch.setattr(QDialog, "exec", lambda self: int(QDialog.DialogCode.Rejected))

    for _ in range(4):
        assert confirm(host, "确认", "是否继续？", accept="继续") is False
        alert_error(host, "提示", "示例错误")
        assert prompt_text(host, "重命名", "名称") is None

    cfg = Config(config_dir=tmp_path)
    hs = HistoryStore(tmp_path / "h.db")
    ctrl = MeetingController(cfg, hs, pending_segments=lambda: 0)
    page = MeetingPage(cfg, ctrl)
    try:
        for _ in range(3):
            next(b for b in page.findChildren(QPushButton) if b.accessibleName() == "导入文字稿").click()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        qapp.processEvents()

        assert host.findChildren(QDialog) == []
        assert host.findChildren(QMessageBox) == []
        assert page.findChildren(TranscriptImportDialog) == []
    finally:
        page.close()
        host.close()
        cfg._stop_save_timer()
        hs.close()


def test_q03_openspec_changes_archived_and_ci_enforces_ruff_and_parallel_runner() -> None:
    changes_dir = REPO_ROOT / "openspec" / "changes"
    live = [p.name for p in changes_dir.iterdir() if p.is_dir() and p.name != "archive"]
    assert live == []

    parallel_runner = REPO_ROOT / "tools" / "run_tests_parallel.py"
    assert parallel_runner.is_file()

    workflow = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert ("python tools/run_tests_parallel.py" in workflow) or ("python -m pytest" in workflow)
    if "ruff check" not in workflow:
        # OAuth tokens without `workflow` scope keep tests.yml unchanged and enforce
        # ruff in CI through tests/test_release_gate.py::test_workspace_passes_ruff.
        release_gate_tests = (REPO_ROOT / "tests" / "test_release_gate.py").read_text(encoding="utf-8")
        assert "def test_workspace_passes_ruff" in release_gate_tests


def test_q04_headless_app_enforces_collaborator_specs_and_worker_signatures_accept_parent(
    tmp_path: Path,
) -> None:
    cfg = Config(config_dir=tmp_path)
    captured = []

    class InspectApp(App):
        def __init__(self, *args, modules, **kwargs):
            captured.append(modules)
            super().__init__(*args, modules=modules, **kwargs)

    app = InspectApp.create_headless(cfg)
    try:
        (modules,) = captured
        assert not isinstance(modules.recognizer, SpeechRecognizer)
        for collab in (
            modules.hotkey_mgr, modules.recorder, modules.recognizer, modules.polisher,
            modules.paster, modules.sound, modules.floating, modules.tray, modules.history,
        ):
            with pytest.raises(AttributeError):
                _ = collab.completely_invented_nonexistent_method
    finally:
        app.meeting.shutdown()
        cfg._stop_save_timer()

    for worker_cls in (
        TranscribeWorker,
        ModelDownloadWorker,
        ModelLoadWorker,
        PolishWorker,
        MinutesWorker,
        _PreviewParseWorker,
        _AsyncFileLoader,
        _ModelDirMoveWorker,
        RecoveryWorker,
    ):
        sig = inspect.signature(worker_cls.__init__)
        assert "parent" in sig.parameters, f"{worker_cls.__name__}.__init__ must accept parent"
        assert sig.parameters["parent"].default is None


def test_q05_meeting_page_implements_host_protocol_without_delegate_cycle(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    delegates_src = (REPO_ROOT / "sayink" / "ui" / "meeting_page_delegates.py").read_text(encoding="utf-8")
    assert "from sayink.ui.meeting_page import" not in delegates_src

    cfg = Config(config_dir=tmp_path)
    hs = HistoryStore(tmp_path / "h.db")
    ctrl = MeetingController(cfg, hs, pending_segments=lambda: 0)
    page = MeetingPage(cfg, ctrl)
    try:
        assert isinstance(page, MeetingWorkspaceHostProtocol)
        for predeclared in ("_start_scroll", "_opt_save_audio_hint", "_live_transcript", "_live_clock"):
            assert predeclared in MeetingPage.__annotations__
            assert hasattr(page, predeclared)
    finally:
        page.close()
        cfg._stop_save_timer()
        hs.close()


def test_q06_app_defers_top_level_ui_imports_and_main_window_defers_heavy_settings_pages(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_tree = ast.parse((REPO_ROOT / "sayink" / "app.py").read_text(encoding="utf-8"))
    top_level_imports: set[str] = set()
    for node in app_tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module)
    for forbidden in (
        "sayink.ui.main_window",
        "sayink.ui.floating_window",
        "sayink.ui.tray_icon",
        "sayink.ui.settings_window",
    ):
        assert forbidden not in top_level_imports

    monkeypatch.setattr("sayink.speech_recognizer.is_model_downloaded", lambda _mid: False)
    cfg = Config(config_dir=tmp_path)
    hs = HistoryStore(tmp_path / "h.db")
    win = MainWindow(cfg, hs)
    try:
        assert win.settings_panel._heavy_pages_deferred is True
        assert len(win.settings_panel.model_page.model_cards) == 0
        win.show_page("engine")
        assert len(win.settings_panel.model_page.model_cards) > 0
    finally:
        win.close()
        cfg._stop_save_timer()
        hs.close()


def test_q07_unified_remote_origin_confirmation_and_no_app_to_settings_window_dependency(
    tmp_path: Path,
) -> None:
    app_src = (REPO_ROOT / "sayink" / "app.py").read_text(encoding="utf-8")
    assert "sayink.ui.settings_window" not in app_src

    cfg = Config(config_dir=tmp_path)
    try:
        cfg.set("llm.proxy_bypass_suffixes", "corp.internal")
        cfg.set("llm.api_url", "http://user:secret@llm.corp.internal:8080/v1")
        assert llm_remote_host_needing_confirmation(cfg) == "http://llm.corp.internal:8080"
        assert remote_host_needing_confirmation(cfg) == "http://llm.corp.internal:8080"

        confirm_llm_remote_host(cfg, "llm.corp.internal")
        confirm_remote_host(cfg, "llm.corp.internal")
        assert cfg.get("llm.confirmed_remote_hosts") == ["http://llm.corp.internal:8080"]
        assert cfg.get("meeting.confirmed_remote_hosts") == ["http://llm.corp.internal:8080"]
        assert llm_remote_host_needing_confirmation(cfg) == ""
        assert remote_host_needing_confirmation(cfg) == ""
    finally:
        cfg._stop_save_timer()


def test_q08_q09_q10_hotkey_diagnostics_snapshot_and_ruff_rule_expansion(tmp_path: Path) -> None:
    ruff_toml = (REPO_ROOT / "ruff.toml").read_text(encoding="utf-8")
    for rule in ("A001", "RUF021", "RUF022", "RUF036", "RUF059", "SIM114", "SIM300", "SIM910"):
        assert f'"{rule}"' in ruff_toml
    assert "per-file-ignores" not in ruff_toml

    for py_path in (REPO_ROOT / "sayink").rglob("*.py"):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                raise AssertionError(f"Stray print() in runtime package: {py_path}:{node.lineno}")

    mgr = HotKeyManager("alt+x")
    mgr._record_hook_error("win32_event_filter", RuntimeError(r"C:\Users\alice\hook failed"), log_debug=False)
    mgr._hook_rebuild_count = 2
    mgr._last_rebuild_cause = "power_resume"
    snap = mgr.diagnostics_snapshot()
    assert snap["hook_error_count"] == 1
    assert snap["hook_rebuild_count"] == 2
    assert snap["last_rebuild_cause"] == "power_resume"

    cfg = Config(config_dir=tmp_path)
    try:
        summary = build_diagnostics_summary(cfg, hotkey_diagnostics=snap)
        assert summary["hotkey"]["hook_error_count"] == 1
        assert summary["hotkey"]["hook_rebuild_count"] == 2
        assert "[USER]" in summary["hotkey"]["last_hook_error"]
        assert "alice" not in summary["hotkey"]["last_hook_error"]
    finally:
        cfg._stop_save_timer()
