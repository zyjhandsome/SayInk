from unittest.mock import patch

import numpy as np
import pytest
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication

from sayink.audio_recovery import RecordingJournal
from sayink.ui.audio_recovery_dialog import AudioRecoveryDialog
from sayink.ui.settings_window import SettingsWindow
from tests.test_asr_short_retry import Recognizer


@pytest.fixture
def settings(config, monkeypatch):
    monkeypatch.setattr(SettingsWindow, "_rebuild_model_cards", lambda self: None)
    monkeypatch.setattr(SettingsWindow, "_refresh_audio_device_lists", lambda self: None)
    window = SettingsWindow(config)
    yield window
    window.hide()
    window.deleteLater()
    config._save_timer.stop()


@pytest.mark.parametrize("separate_lanes", [False, True])
def test_recording_settings_preserve_internal_lane_preference(settings, config, separate_lanes):
    config.set("audio.separate_lanes", separate_lanes)
    settings.reload_settings()
    assert not hasattr(settings.general_page, "advanced_mixing_btn")
    assert not hasattr(settings.general_page, "separate_lanes_row")
    runtime = QSignalSpy(settings.settings_changed)
    assert settings.general_page.meeting_save_audio_row.isChecked()
    settings.general_page.meeting_save_audio_row.setChecked(False)
    assert config.get("meeting.save_audio") is False
    assert config.get("audio.separate_lanes") is separate_lanes
    assert len(runtime) == 0


def test_quiet_speech_switch_is_hidden_and_not_in_recording_or_recognition_sections(settings):
    from PyQt6.QtWidgets import QLabel, QWidget

    assert not hasattr(settings, "_quiet_speech_row")
    for section_name in ("recordingInputSection", "sharedRecognitionSection"):
        section = settings.findChild(QWidget, section_name)
        assert section is not None
        assert all("轻声增强" not in lb.text() for lb in section.findChildren(QLabel))


def test_recovery_dialog_selects_raw_tracks_and_recognizes_locally(tmp_path):
    journal = RecordingJournal(tmp_path)
    audio = np.full(8000, 0.1, np.float32)
    assert journal.append(audio, tracks={"microphone": audio, "system": audio * 2})
    journal.close()
    dialog = AudioRecoveryDialog(tmp_path, recognizer=Recognizer(["恢复的原话"]))
    assert dialog.track.count() == 3
    dialog.track.setCurrentIndex(1)
    assert dialog._selected().track == "microphone"
    with patch("pyperclip.copy") as clipboard:
        dialog._transcribe()
        worker = dialog.worker
        finished = QSignalSpy(worker.finished)
        if worker.isRunning():
            assert finished.wait(3000)
        QApplication.processEvents()
        assert dialog.output.toPlainText() == "恢复的原话"
        clipboard.assert_not_called()
    dialog.reject()
    dialog.deleteLater()


def test_meeting_save_audio_defaults_on_and_does_not_enable_dictation_cache(settings, config):
    assert settings.general_page.meeting_save_audio_row.isChecked()
    assert config.get("meeting.save_audio", True) is True
    assert not config.get("audio.recovery_enabled")


def test_recovery_dialog_accepts_adaptive_quiet_none(tmp_path):
    journal = RecordingJournal(tmp_path)
    audio = np.full(8000, 0.1, np.float32)
    assert journal.append(audio)
    journal.close()
    dialog = AudioRecoveryDialog(tmp_path, quiet=None, recognizer=Recognizer(["自适应恢复"]))
    dialog._transcribe()
    worker = dialog.worker
    finished = QSignalSpy(worker.finished)
    if worker.isRunning():
        assert finished.wait(3000)
    QApplication.processEvents()
    assert dialog.output.toPlainText() == "自适应恢复"
    dialog.reject()
    dialog.deleteLater()
