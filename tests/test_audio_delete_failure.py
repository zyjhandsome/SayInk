"""F02: a locked recording must not be reported as deleted."""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
from PyQt6.QtWidgets import QMessageBox

from sayink.config import Config
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController


def _seed(controller: MeetingController, history: HistoryStore, title: str) -> str:
    rec = controller.store.create_meeting(title=title)
    history.enqueue(
        SegmentRecord(
            session_id=rec.id,
            seq=0,
            created_at=rec.started_at + 1000,
            captured_at=rec.started_at,
            duration_ms=1000,
            raw_text="核对录音删除。",
            speaker_id=1,
            trigger_mode="meeting",
        )
    )
    controller.store.end_meeting(rec.id, ended_at=rec.started_at + 2000)
    assert controller.store.flush()
    return rec.id


def _journal(root: Path, meeting_id: str) -> Path:
    folder = root / ("a" * 32)
    folder.mkdir(parents=True)
    (folder / "session.json").write_text(
        json.dumps(
            {
                "sample_rate": 16000,
                "complete": True,
                "keep_completed": True,
                "meeting_id": meeting_id,
                "started_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    np.ones(64, "<f4").tofile(folder / "audio.f32")
    return folder


def _accept_cleanup_confirm(monkeypatch) -> None:
    from sayink.ui import settings_window as module

    class FakeBox:
        def __init__(self, parent=None):
            self._buttons: list[tuple[str, object]] = []
            self._clicked = None

        def setWindowTitle(self, _title):
            return None

        def setText(self, _text):
            return None

        def setIcon(self, _icon):
            return None

        def addButton(self, text, _role):
            button = object()
            self._buttons.append((text, button))
            return button

        def setDefaultButton(self, _button):
            return None

        def setEscapeButton(self, _button):
            return None

        def exec(self):
            self._clicked = next(button for text, button in self._buttons if text == "清理录音")
            return 0

        def clickedButton(self):
            return self._clicked

    FakeBox.Icon = QMessageBox.Icon
    FakeBox.ButtonRole = QMessageBox.ButtonRole
    monkeypatch.setattr(module, "QMessageBox", FakeBox)


def test_clear_meeting_audio_keeps_record_when_file_is_locked(tmp_path):
    cfg = Config(config_dir=tmp_path / "cfg")
    history = HistoryStore(db_path=tmp_path / "cfg" / "history.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    try:
        meeting_id = _seed(controller, history, "删除失败")
        journal = _journal(tmp_path / "cfg" / "audio-recovery", meeting_id)
        controller.store.update_meeting(meeting_id, audio_path=str(journal))
        assert controller.store.flush()

        with open(journal / "audio.f32", "rb"):
            assert controller.clear_meeting_audio(meeting_id) is False
            kept = controller.store.get_meeting(meeting_id)
            assert kept is not None and kept.audio_path == str(journal)
            assert (journal / "audio.f32").is_file()
            assert (journal / "session.json").is_file()

        assert controller.clear_meeting_audio(meeting_id) is True
        assert controller.store.get_meeting(meeting_id).audio_path == ""
        assert not (journal / "audio.f32").exists()
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_delete_meeting_keeps_record_when_recording_file_is_locked(tmp_path):
    cfg = Config(config_dir=tmp_path / "cfg")
    history = HistoryStore(db_path=tmp_path / "cfg" / "history.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    try:
        meeting_id = _seed(controller, history, "整场删除失败")
        journal = _journal(tmp_path / "cfg" / "audio-recovery", meeting_id)
        controller.store.update_meeting(meeting_id, audio_path=str(journal))
        assert controller.store.flush()

        with open(journal / "audio.f32", "rb"):
            assert controller.delete_meeting(meeting_id) is False
            assert controller.store.get_meeting(meeting_id) is not None
            assert (journal / "audio.f32").is_file()
            assert (journal / "session.json").is_file()

        assert controller.delete_meeting(meeting_id) is True
        assert controller.store.get_meeting(meeting_id) is None
        assert not journal.exists()
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_settings_bulk_clear_does_not_claim_success_when_recording_is_locked(qapp, tmp_path, monkeypatch):
    from sayink.ui.settings_window import SettingsWindow

    cfg = Config(config_dir=tmp_path / "cfg")
    history = HistoryStore(db_path=tmp_path / "cfg" / "history.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    settings = SettingsWindow(cfg)
    settings.set_history_store(history)
    _accept_cleanup_confirm(monkeypatch)
    try:
        meeting_id = _seed(controller, history, "批量清理失败")
        journal = _journal(tmp_path / "cfg" / "audio-recovery", meeting_id)
        controller.store.update_meeting(meeting_id, audio_path=str(journal))
        assert controller.store.flush()

        with open(journal / "audio.f32", "rb"):
            settings.general_page.clear_meeting_audio_btn.click()
            hint = settings.general_page.meeting_audio_cleanup_hint.text()
            assert "已清理" not in hint
            assert "没有可清理" not in hint
            assert (journal / "audio.f32").is_file()
            kept = controller.store.get_meeting(meeting_id)
            assert kept is not None and kept.audio_path == str(journal)

        settings.general_page.clear_meeting_audio_btn.click()
        assert "已清理" in settings.general_page.meeting_audio_cleanup_hint.text()
        assert not (journal / "audio.f32").exists()
        assert controller.store.get_meeting(meeting_id).audio_path == ""
    finally:
        settings.close()
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_settings_bulk_clear_keeps_recording_when_store_update_fails(qapp, tmp_path, monkeypatch):
    from sayink.meeting_store import MeetingStore
    from sayink.ui.settings_window import SettingsWindow

    cfg = Config(config_dir=tmp_path / "cfg")
    history = HistoryStore(db_path=tmp_path / "cfg" / "history.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    settings = SettingsWindow(cfg)
    settings.set_history_store(history)
    _accept_cleanup_confirm(monkeypatch)
    monkeypatch.setattr(
        MeetingStore,
        "clear_all_saved_meeting_audio",
        lambda self, **_kwargs: (_ for _ in ()).throw(RuntimeError("db write failed")),
    )
    try:
        meeting_id = _seed(controller, history, "批量清理写库失败")
        journal = _journal(tmp_path / "cfg" / "audio-recovery", meeting_id)
        controller.store.update_meeting(meeting_id, audio_path=str(journal))
        assert controller.store.flush()

        settings.general_page.clear_meeting_audio_btn.click()
        hint = settings.general_page.meeting_audio_cleanup_hint.text()
        kept = controller.store.get_meeting(meeting_id)
        assert (journal / "audio.f32").is_file()
        assert (journal / "session.json").is_file()
        assert kept is not None and kept.audio_path == str(journal)
        assert "已清理" not in hint
        assert "没有可清理" not in hint
    finally:
        settings.close()
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()
