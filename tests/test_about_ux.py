"""Regressions for truthful recording hints and the About page's task links."""

from copy import deepcopy
from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from sayink.config import Config, DEFAULT_CONFIG, OUTPUT_MODE_HISTORY, OUTPUT_MODE_PASTE, TRIGGER_MODE_CONTINUOUS
from sayink.history_store import HistoryStore
from sayink.ui import design_tokens as tok
from sayink.ui.dictation_hints import dictation_hints
from sayink.ui.main_window import MainWindow
from sayink.ui.settings_window import SettingsWindow
from sayink.ui.theme import apply_theme


@pytest.fixture(scope="module")
def _shared_about_bundle(_qapp_session, tmp_path_factory):
    base_dir = Path(tmp_path_factory.mktemp("about_ux"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SettingsWindow, "_rebuild_model_cards", lambda self: None)
        mp.setattr(SettingsWindow, "_refresh_audio_device_lists", lambda self: None)
        mp.setattr("sayink.speech_recognizer.is_model_downloaded", lambda _mid: False)
        mp.setattr("sayink.config.default_secret_store", lambda: None)
        mp.setattr("sayink.config.Config._sync_registry_auto_start", lambda self: None)
        cfg = Config(config_dir=base_dir)
        store = HistoryStore(base_dir / "about-history.db")
        win = MainWindow(cfg, store)
        win.show_page("about")
        win.show()
        _qapp_session.processEvents()
        yield win, cfg, store
        win.hide()
        win.close()
        win.deleteLater()
        cfg._save_timer.stop()
        store.close()


@pytest.fixture
def config(_shared_about_bundle):
    _win, cfg, _store = _shared_about_bundle
    cfg._stop_save_timer()
    cfg._config = deepcopy(DEFAULT_CONFIG)
    return cfg


@pytest.fixture
def about_window(_shared_about_bundle, config, monkeypatch, _qapp_session):
    monkeypatch.setattr("sayink.speech_recognizer.is_model_downloaded", lambda _mid: False)
    win, _cfg, _store = _shared_about_bundle
    settings = win.settings_panel
    apply_theme(_qapp_session, mode="light", surfaces=[win, settings])
    if settings._about_paths_wrap.isVisible():
        settings._about_paths_toggle.click()
    settings.set_update_status("检查更新", action="check")
    settings.reload_settings()
    win.show_page("about")
    _qapp_session.processEvents()
    return win


@pytest.mark.parametrize("source", ["system", "mixed", "microphone"])
def test_hold_hint_names_the_actual_audio_source_and_output(config, source):
    config.set("audio.input_source", source)
    config.set("history.enabled", True)
    config.set_output_mode(OUTPUT_MODE_HISTORY if source != "microphone" else OUTPUT_MODE_PASTE)
    hint = dictation_hints(config)
    assert hint.mode == "单次转写"
    if source != "microphone":
        assert "电脑声音" in hint.source
        assert "保存到历史" in hint.detail
        assert "粘贴" not in hint.detail
    else:
        assert "输入当前光标" in hint.detail


def test_output_hint_respects_a_manual_paste_override_for_system_audio(config):
    config.set("audio.input_source", "system")
    config.set_output_mode(OUTPUT_MODE_PASTE)
    hint = dictation_hints(config)
    assert hint.output == "输入当前光标"
    assert "输入当前光标" in hint.detail
    assert not hint.output_warning


@pytest.mark.parametrize("continuous", [False, True])
def test_disabled_history_is_never_presented_as_saved_output(config, continuous):
    config.set("audio.trigger_mode", "continuous" if continuous else "hotkey")
    config.set_output_mode(OUTPUT_MODE_HISTORY)
    config.set("history.enabled", False)
    hint = dictation_hints(config)
    assert hint.output_warning
    assert "未保存" in hint.output
    assert "不会保存或输入" in hint.detail


def test_continuous_hint_respects_the_esc_preference(config):
    config.set("audio.trigger_mode", TRIGGER_MODE_CONTINUOUS)
    config.set("audio.esc_stops_continuous", False)
    hint = dictation_hints(config)
    assert "Esc" not in hint.shortcut + hint.detail
    assert "松开后继续" in hint.shortcut
    assert "不用一直按住" in hint.detail
    assert "「结束」" in hint.shortcut


def test_config_links_switch_the_page_and_sidebar_together(about_window):
    win = about_window
    settings = win.settings_panel
    rows = settings._about_summary_rows
    rows["语音识别模型"].action_button.click()
    assert win.current_page() == "engine"
    assert win._nav_buttons[3].isChecked()
    rows["录音快捷键"].action_button.click()
    assert win.current_page() == "general"
    assert win._nav_buttons[2].isChecked()
    assert settings._hotkey_edit.hasFocus()
    rows["文字润色"].action_button.click()
    assert win.current_page() == "polish"
    assert win._nav_buttons[4].isChecked()


def test_sidebar_and_summary_refresh_without_reconfiguring_audio(about_window, config):
    win = about_window
    settings = win.settings_panel
    audio_changes = []
    settings.settings_changed.connect(lambda: audio_changes.append(True))
    config.set("history.enabled", False)
    config.set_output_mode("history", auto=False)
    settings.reload_settings(refresh_devices=False, heavy=False)
    assert "未保存" in win._output_label.text()
    assert "未保存" in settings._about_summary_rows["输出去向"].value_label.text()
    settings._history_enabled_row.setChecked(True)
    assert win._output_label.text() == "仅保存到历史"
    assert "保存到历史" in settings._hotkey_hint.text()
    settings._esc_stop_row.setChecked(False)
    assert audio_changes == []


def test_reloading_preferences_updates_sidebar_and_about(about_window, config):
    win = about_window
    config.set("audio.input_source", "system")
    config.set("audio.trigger_mode", TRIGGER_MODE_CONTINUOUS)
    config.set("audio.esc_stops_continuous", False)
    config.set("history.enabled", True)
    config.set_output_mode(OUTPUT_MODE_HISTORY)
    win.settings_panel.reload_settings()
    assert "电脑声音" in win._mode_label.text()
    assert "Esc" not in win._shortcut_label.text()
    assert win.settings_panel._about_summary_rows["输出去向"].value_label.text() == "仅保存到历史"


def test_file_locations_toggle_works_from_the_keyboard_and_survives_theme_changes(about_window, _qapp_session):
    settings = about_window.settings_panel
    toggle = settings._about_paths_toggle
    toggle.setFocus()
    QTest.keyClick(toggle, Qt.Key.Key_Space)
    assert settings._about_paths_wrap.isVisible()
    assert toggle.accessibleName() == "收起文件位置"
    apply_theme(_qapp_session, mode="dark", surfaces=[about_window, settings])
    assert not toggle.icon().isNull()
    assert settings._about_paths_wrap.isVisible()
    QTest.keyClick(toggle, Qt.Key.Key_Space)
    assert settings._about_paths_wrap.isHidden()
    assert toggle.accessibleName() == "展开文件位置"


def test_missing_history_warning_keeps_its_semantics_after_a_theme_switch(about_window, config, _qapp_session):
    win = about_window
    settings = win.settings_panel
    config.set("history.enabled", False)
    config.set_output_mode("history", auto=False)
    settings.reload_settings(refresh_devices=False, heavy=False)
    apply_theme(_qapp_session, mode="dark", surfaces=[win, settings])
    assert tok.RED in win._output_label.styleSheet()
    assert tok.RED in settings._about_summary_rows["输出去向"].value_label.styleSheet()


def test_busy_update_button_prevents_duplicate_actions_and_recovers(about_window):
    settings = about_window.settings_panel
    checks, installs = [], []
    settings.update_check_requested.connect(lambda: checks.append(True))
    settings.update_install_requested.connect(lambda: installs.append(True))
    settings.set_update_status("正在检查…", action="busy")
    settings._about_update_btn.click()
    assert checks == []
    settings.set_update_status("检查失败，请稍后再试", action="check")
    settings._about_update_btn.click()
    assert checks == [True]
    settings.set_update_status("发现新版本", action="install")
    settings._about_update_btn.click()
    assert installs == [True]
    settings.set_update_status("正在下载 5 / 10 MB", action="busy")
    assert not settings._about_update_btn.isEnabled()


def test_about_page_init_with_saved_check_timestamp_never_creates_top_level_label(config, _qapp_session):
    from sayink.ui.settings_pages.about import AboutSettingsPage

    config.set("update.last_check_at", 1_760_000_000.0)
    page = AboutSettingsPage(config)
    try:
        label = page.about_update_checked_at
        assert label.parentWidget() is not None
        assert not label.isWindow()
        assert not label.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
        assert not label.isHidden()
        assert "上次检查：" in label.text()
    finally:
        page.deleteLater()


def test_about_page_exports_redacted_diagnostics_bundle_and_reports_status(about_window, config, tmp_path, monkeypatch):
    import zipfile

    settings = about_window.settings_panel
    page = settings.about_page
    config.set("llm.api_key", "sk-about-secret-123456")
    logs_dir = config.config_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "sayink.log").write_text("request with sk-about-secret-123456\n", encoding="utf-8")

    out_zip = tmp_path / "exported-diag.zip"
    monkeypatch.setattr(
        "sayink.ui.settings_window.QFileDialog.getSaveFileName",
        lambda *_a, **_kw: (str(out_zip), "诊断压缩包 (*.zip)"),
    )
    page.about_diagnostics_btn.click()
    assert out_zip.is_file()
    assert "已导出：exported-diag.zip" in page.about_diagnostics_status.text()
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "summary.json" in zf.namelist()
        assert "sk-about-secret-123456" not in zf.read("logs/sayink.log").decode("utf-8")

    # Cancelling the dialog leaves the previous status untouched.
    monkeypatch.setattr(
        "sayink.ui.settings_window.QFileDialog.getSaveFileName",
        lambda *_a, **_kw: ("", ""),
    )
    page.about_diagnostics_btn.click()
    assert "exported-diag.zip" in page.about_diagnostics_status.text()

