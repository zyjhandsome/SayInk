"""F03: rewrite must not replace a selection that changed while the model ran."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from PyQt6.QtCore import QObject, pyqtSignal

from sayink.app import App, AppModules
from sayink.config import Config
from sayink.text_paster import PasteResult
from tests.fakes import FakeWindowInputBackend


class _FakeRecognizer(QObject):
    final_result = pyqtSignal(str)
    meeting_result = pyqtSignal(object)
    partial_result = pyqtSignal(str)
    error = pyqtSignal(str)
    ready = pyqtSignal()
    model_load_progress = pyqtSignal(str)
    is_ready = True
    is_loading = False
    is_silent_loading = False
    current_model_id = "funasr-nano"
    running_workers = ()
    running_transcribe_workers = ()
    configure = MagicMock()
    set_boundary_context = MagicMock()


class _FakePolisher(QObject):
    polish_complete = pyqtSignal(str)
    polish_error = pyqtSignal(str)
    rewrite_complete = pyqtSignal(str)
    rewrite_error = pyqtSignal(str)
    polish = MagicMock()
    rewrite = MagicMock()
    abort = MagicMock()


def _app(tmp_path: Path, selected: str):
    cfg = Config(config_dir=tmp_path / "cfg")
    cfg.set("llm.api_url", "https://api.deepseek.com/v1")
    cfg.set("llm.api_key", "sk-test")
    cfg.set("llm.model_name", "deepseek-chat")
    cfg.set("llm.rewrite_confirmed_origins", ["https://api.deepseek.com:443"])
    fake_win = FakeWindowInputBackend(foreground=(505, "Code", 1), process_name="Code.exe", selected_text=selected)
    recorder = MagicMock()
    recorder.is_recording = False
    recorder.is_continuous = False
    recorder.start.side_effect = lambda **_kw: setattr(recorder, "is_recording", True)
    recorder.stop.side_effect = lambda: setattr(recorder, "is_recording", False)
    recognizer = _FakeRecognizer()
    polisher = _FakePolisher()
    paster = MagicMock()
    paster.paste_async.side_effect = lambda text, cb, **_kw: cb(PasteResult("sent", target_app="Code.exe"))
    floating = MagicMock()
    app = App.create_headless(
        cfg,
        modules=AppModules(
            recorder=recorder,
            recognizer=recognizer,
            polisher=polisher,
            paster=paster,
            floating=floating,
            window_input=fake_win,
            confirm_rewrite_remote_fn=lambda _origin: True,
        ),
    )
    return app, fake_win, polisher, paster, floating, recorder, recognizer


def test_rewrite_does_not_paste_when_selection_moved(qapp, tmp_path):
    app, fake_win, polisher, paster, floating, _recorder, recognizer = _app(tmp_path, "申请延期一周。")
    try:
        assert app.start_select_and_rewrite() is True
        app.stop_select_and_rewrite()
        recognizer.final_result.emit("改成延期七天")
        fake_win.selected_text = "预算维持不变。"
        polisher.rewrite_complete.emit("申请延期七天。")
        paster.paste_async.assert_not_called()
        assert floating.show_info.called or floating.show_warning.called
    finally:
        app.deleteLater()


def test_rewrite_does_not_paste_when_selection_cleared(qapp, tmp_path):
    app, fake_win, polisher, paster, _floating, _recorder, recognizer = _app(tmp_path, "申请延期一周。")
    try:
        assert app.start_select_and_rewrite() is True
        app.stop_select_and_rewrite()
        recognizer.final_result.emit("改成延期七天")
        fake_win.selected_text = ""
        polisher.rewrite_complete.emit("申请延期七天。")
        paster.paste_async.assert_not_called()
    finally:
        app.deleteLater()


def test_rewrite_still_pastes_when_selection_is_unchanged(qapp, tmp_path):
    app, _fake_win, polisher, paster, _floating, _recorder, recognizer = _app(tmp_path, "申请延期一周。")
    try:
        assert app.start_select_and_rewrite() is True
        app.stop_select_and_rewrite()
        recognizer.final_result.emit("改成延期七天")
        polisher.rewrite_complete.emit("申请延期七天。")
        paster.paste_async.assert_called_once()
    finally:
        app.deleteLater()
