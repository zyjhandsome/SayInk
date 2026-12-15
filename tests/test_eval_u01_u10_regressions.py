"""End-to-end UI & interaction regression tests for findings U01 through U10."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QPushButton, QWidget

from sayink.config import Config
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController
from sayink.minutes_prompts import get_template
from sayink.onboarding import OnboardingController, _SetupDialog
from sayink.ui import design_tokens as tok
from sayink.ui import settings_styles as ss
from sayink.ui.audio_recovery_dialog import AudioRecoveryDialog
from sayink.ui.main_window import MainWindow
from sayink.ui.meeting_dialogs import (
    _MeetingTimeDialog,
    _SegmentSpeakerDialog,
    _SegmentSplitDialog,
    _SegmentTextDialog,
)
from sayink.ui.minutes_templates import MinutesTemplatesDialog, TemplateEditorDialog
from sayink.ui.prompts import text_prompt_box
from sayink.ui.settings_window import SettingsWindow
from sayink.ui.theme import ThemeAware, apply_theme
from sayink.ui.transcript_import_dialog import TranscriptImportDialog


def _button(parent, label):
    return next(w for w in parent.findChildren(QPushButton) if w.accessibleName() == label)


def _make_config(tmp_path: Path) -> Config:
    with (
        patch("sayink.config.default_secret_store", return_value=None),
        patch("sayink.config.Config._sync_registry_auto_start", return_value=None),
    ):
        cfg = Config(config_dir=tmp_path)
    cfg._stop_save_timer()
    return cfg


def test_u01_u05_u09_secondary_dialogs_theme_live_switch_and_footer_consistency(tmp_path: Path):
    qapp = QApplication.instance() or QApplication([])
    cfg = _make_config(tmp_path)
    apply_theme(qapp, mode="dark")

    seg = SimpleNamespace(
        seq=1,
        speaker_id=1,
        raw_text="大家好我是张三。接下来请李四汇报。",
        polished_text="",
        corrected_text="",
    )
    choices = [(0, "待确认"), (1, "张三"), (2, "李四")]

    time_dlg = _MeetingTimeDialog(1_700_000_000_000)
    speaker_dlg = _SegmentSpeakerDialog(seg, choices)
    text_dlg = _SegmentTextDialog(
        seg,
        position="00:10",
        speaker="张三",
        save_text=lambda _t: True,
        split_at=lambda *_a: True,
        split_choices=choices,
    )
    split_dlg = text_dlg._build_split_dialog(8)
    tpl_editor = TemplateEditorDialog(get_template("general"))
    tpl_mgr = MinutesTemplatesDialog(cfg)
    tr_dlg = TranscriptImportDialog()

    dialogs = [time_dlg, speaker_dlg, text_dlg, split_dlg, tpl_editor, tpl_mgr, tr_dlg]
    try:
        # U05: none of the dialogs materialize a native HWND prior to show().
        for dlg in dialogs:
            assert not dlg.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
            assert isinstance(dlg, ThemeAware)

        for dlg in dialogs:
            dlg.show()
        qapp.processEvents()

        # U01: split dialog uses dark themed surface + themed buttons (no white-on-white).
        assert isinstance(split_dlg, _SegmentSplitDialog)
        assert split_dlg.objectName() == "meetingSegmentSplit"
        assert tok.tokens_for("dark")["SURFACE"].lower() in split_dlg.styleSheet().lower()
        assert split_dlg.cancel_btn.styleSheet() == ss.BTN_GHOST
        assert split_dlg.submit_btn.styleSheet() == ss.BTN_PRIMARY

        # U09: footer cancel/primary buttons share identical height and cancel sits left of primary.
        footer_pairs = [
            (time_dlg.cancel_btn, time_dlg.save_btn),
            (speaker_dlg.cancel_btn, speaker_dlg.save_btn),
            (text_dlg.cancel_btn, text_dlg.save_btn),
            (split_dlg.cancel_btn, split_dlg.submit_btn),
            (tpl_editor._cancel_btn, tpl_editor._save_btn),
            (tpl_mgr._cancel_btn, tpl_mgr._save_btn),
            (tr_dlg._cancel_btn, tr_dlg._ok),
        ]
        for cancel_btn, primary_btn in footer_pairs:
            assert cancel_btn.height() == primary_btn.height(), (
                f"{cancel_btn.text()} ({cancel_btn.height()}) != {primary_btn.text()} ({primary_btn.height()})"
            )
            assert cancel_btn.geometry().x() < primary_btn.geometry().x(), (
                f"Expected {cancel_btn.text()} left of {primary_btn.text()}"
            )

        # U05: live theme switch to light updates open secondary dialogs automatically.
        apply_theme(qapp, mode="light")
        qapp.processEvents()
        light_surface = tok.tokens_for("light")["SURFACE"].lower()
        light_bg = tok.tokens_for("light")["BG"].lower()
        assert light_surface in time_dlg.styleSheet().lower()
        assert light_surface in speaker_dlg.styleSheet().lower()
        assert light_surface in text_dlg.styleSheet().lower()
        assert light_surface in split_dlg.styleSheet().lower()
        assert light_bg in tpl_editor.styleSheet().lower()
        assert light_bg in tpl_mgr.styleSheet().lower()
    finally:
        for dlg in dialogs:
            dlg.close()
            dlg.deleteLater()
        apply_theme(qapp, mode="light")


def test_u02_setup_dialog_wraps_three_model_cards_and_clamps_small_screens(tmp_path: Path, monkeypatch):
    qapp = QApplication.instance() or QApplication([])
    cfg = _make_config(tmp_path)
    cfg.set("stt.model_id", "fireredasr2-ctc")
    cfg.set("history.onboarded", False)
    ctl = OnboardingController(
        config=cfg,
        parent=None,
        dialog_parent=lambda: None,
        is_continuous_mode=lambda: False,
        show_main_window=lambda *_a: None,
        model_installed=lambda: False,
    )

    fake_screen = MagicMock()
    fake_screen.availableGeometry.return_value = QRect(0, 0, 1280, 672)
    monkeypatch.setattr(_SetupDialog, "screen", lambda self: fake_screen)

    dlg = _SetupDialog(ctl)
    try:
        assert not dlg.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
        dlg.show()
        qapp.processEvents()

        # Clamped to 1280x672 laptop / 150% DPI work area, with footer pinned inside dialog bounds.
        assert dlg.height() <= 672 - 48
        assert len(dlg.model_choice_cards) == 3
        for mid, card in dlg.model_choice_cards.items():
            sub = card._subtitle_label
            assert sub.height() >= sub.heightForWidth(sub.width()), f"{mid} subtitle clipped"
        assert dlg.close_btn.parentWidget() is dlg
        assert dlg.finish_btn.parentWidget() is dlg
        assert dlg.rect().contains(dlg.close_btn.geometry())
        assert dlg.rect().contains(dlg.finish_btn.geometry())
    finally:
        dlg.close()
        dlg.deleteLater()
        ctl.deleteLater()


def test_u03_u07_narrow_general_settings_no_clipping_and_nav_focus_cleared(tmp_path: Path):
    qapp = QApplication.instance() or QApplication([])
    cfg = _make_config(tmp_path)
    store = HistoryStore(tmp_path / "h.db")
    with (
        patch.object(SettingsWindow, "_rebuild_model_cards", lambda self: None),
        patch.object(SettingsWindow, "_refresh_about_info", lambda self: None),
        patch.object(SettingsWindow, "_refresh_audio_device_lists", lambda self: None),
        patch("sayink.speech_recognizer.is_model_downloaded", return_value=False),
    ):
        win = MainWindow(cfg, store)
    try:
        apply_theme(qapp, mode="dark", surfaces=[win, win.settings_panel, win.history_panel])
        win.resize(960, 640)
        win.show()
        win.show_page("general")
        qapp.processEvents()

        # U03: shrink from 960x640 -> 560x480 minimum split-screen and verify zero overflow/clipping.
        win.resize(560, 480)
        qapp.processEvents()
        gp = win.settings_panel.general_page
        body = gp.widget()
        assert body is not None
        assert body.width() <= gp.viewport().width()
        clipped = [
            (lbl.text()[:24], lbl.width(), lbl.height(), lbl.heightForWidth(lbl.width()))
            for lbl in body.findChildren(QLabel)
            if lbl.isVisible()
            and lbl.wordWrap()
            and lbl.width() > 0
            and lbl.height() < lbl.heightForWidth(lbl.width())
        ]
        assert clipped == []

        # Widening back to 960x640 restores full 280px settings combo width.
        win.resize(960, 640)
        qapp.processEvents()
        assert gp.meeting_source_combo.width() == tok.CONTROL_SETTINGS_COMBO_WIDTH

        # U07: switching away from a focused nav button never leaves a stale focus ring on it.
        win.show_page("history")
        history_nav = _button(win.findChild(QWidget, "mainSidebar"), "历史")
        history_nav.setFocus()
        qapp.processEvents()
        assert history_nav.hasFocus()
        win.show_page("general")
        qapp.processEvents()
        assert not history_nav.hasFocus()
    finally:
        win.close()
        win.deleteLater()
        store.close()
        apply_theme(qapp, mode="light")


def test_u04_suggested_name_prompt_styles_reject_button_and_orders_actions():
    qapp = QApplication.instance() or QApplication([])
    apply_theme(qapp, mode="dark")
    dlg, _edit = text_prompt_box(
        None,
        "核对自动识别姓名",
        "识别到自报姓名「张三」，是否用于整组说话人？",
        "张三",
        suggested_name=True,
    )
    try:
        dlg.show()
        qapp.processEvents()
        box = dlg.findChild(QDialogButtonBox)
        assert box is not None
        by_text = {btn.text(): btn for btn in box.buttons()}
        save_btn = by_text["确认姓名"]
        cancel_btn = by_text["取消"]
        reject_btn = by_text["驳回并恢复编号"]

        assert save_btn.styleSheet() == ss.BTN_PRIMARY
        assert cancel_btn.styleSheet() == ss.BTN_GHOST
        assert reject_btn.styleSheet() == ss.BTN_GHOST
        assert reject_btn.height() == cancel_btn.height() == save_btn.height()
        assert reject_btn.geometry().x() < cancel_btn.geometry().x() < save_btn.geometry().x()

        apply_theme(qapp, mode="light")
        qapp.processEvents()
        assert reject_btn.styleSheet() == ss.BTN_GHOST
    finally:
        dlg.close()
        dlg.deleteLater()
        apply_theme(qapp, mode="light")


def test_u06_audio_recovery_dialog_reflects_configured_retention_and_clean_empty_state(tmp_path: Path):
    qapp = QApplication.instance() or QApplication([])
    cfg = _make_config(tmp_path)
    cfg.set("meeting.save_audio", True)
    cfg.set("meeting.audio_retention_days", 30)
    empty_dir = tmp_path / "rec"
    empty_dir.mkdir()

    dlg = AudioRecoveryDialog(empty_dir, config=cfg)
    try:
        dlg.show()
        qapp.processEvents()
        assert "保留 30 天" in dlg._note_label.text()
        assert "未完成的异常录音缓存保留 30 天" in dlg._note_label.text()
        assert "仍按 7 天" not in dlg._note_label.text()
        assert "已开启" in dlg._empty_banner_desc.text()
        assert dlg.status.text() == ""
        assert not dlg._empty_list_hint.wordWrap()

        cfg.set("meeting.save_audio", False)
        cfg.set("meeting.audio_retention_days", 0)
        dlg._refresh()
        assert "默认长期保留" in dlg._note_label.text()
        assert "关闭「保存会议录音」" in dlg._empty_banner_desc.text()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_u08_u10_meeting_single_primary_cta_vector_template_menu_and_compact_escape(tmp_path: Path):
    qapp = QApplication.instance() or QApplication([])
    cfg = _make_config(tmp_path)
    cfg.set("llm.api_url", "")
    store = HistoryStore(tmp_path / "meetings.db")
    store.enqueue(
        SegmentRecord(
            "s-hist-1",
            0,
            1_700_000_000_000,
            raw_text="历史会话测试文本",
            trigger_mode="hotkey",
        )
    )
    store.flush(timeout=2.0)
    ctrl = MeetingController(cfg, store, pending_segments=lambda: 0)
    rec = ctrl.store.create_meeting(title="周会")
    store.enqueue(
        SegmentRecord(
            rec.id,
            0,
            rec.started_at,
            raw_text="第一段发言",
            trigger_mode="meeting",
            speaker_id=1,
        )
    )
    store.flush(timeout=2.0)
    ctrl.store.end_meeting(rec.id, ended_at=rec.started_at + 5000)
    ctrl.store.save_notes(
        rec.id,
        template_id="general",
        model="local",
        json_payload="",
        markdown="## 摘要\n- 已有纪要正文",
    )
    ctrl.store.flush()

    with (
        patch.object(SettingsWindow, "_rebuild_model_cards", lambda self: None),
        patch.object(SettingsWindow, "_refresh_about_info", lambda self: None),
        patch.object(SettingsWindow, "_refresh_audio_device_lists", lambda self: None),
        patch("sayink.speech_recognizer.is_model_downloaded", return_value=False),
    ):
        win = MainWindow(cfg, store, meeting=ctrl)
    try:
        apply_theme(qapp, mode="dark", surfaces=[win, win.settings_panel, win.history_panel, win.meeting_panel])
        win.resize(960, 640)
        win.show()
        win.show_page("meeting")
        win.meeting_panel.show_meeting(rec.id)
        qapp.processEvents()

        # U08 (part 1): when notes already exist and AI is unconfigured, Copy stays sole primary.
        assert _button(win.meeting_panel, "配置 AI 接口").text() == "配置 AI 接口"
        assert _button(win.meeting_panel, "配置 AI 接口").styleSheet() == ss.BTN_GHOST_SM
        assert _button(win.meeting_panel, "复制纪要").styleSheet() == ss.BTN_ACCENT_SM

        # U10: collapsed template menu button has no hardcoded U+25BE glyph and keeps menu indicator.
        assert "▾" not in _button(win.meeting_panel, "选择会议模板").text()
        assert "menu-indicator { image: none" not in _button(win.meeting_panel, "选择会议模板").styleSheet()

        # U08 (part 2): Escape returns from compact detail view to list in both MeetingPage and HistoryWindow.
        win.resize(560, 480)
        qapp.processEvents()
        assert win.meeting_panel.is_compact_single_pane
        win.meeting_panel.show_compact_detail()
        qapp.processEvents()
        assert win.meeting_panel.findChild(QPushButton, "meetingBackToListBtn").isVisible()
        QTest.keyClick(win.meeting_panel, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert win.meeting_panel.findChild(QWidget, "meetingList").isVisible()
        assert not win.meeting_panel.findChild(QPushButton, "meetingBackToListBtn").isVisible()

        win.show_page("history")
        win.history_panel.refresh()
        qapp.processEvents()
        assert win.history_panel.is_compact_single_pane
        win.history_panel.show_compact_detail()
        qapp.processEvents()
        assert win.history_panel.findChild(QPushButton, "historyBackToListBtn").isVisible()
        QTest.keyClick(win.history_panel, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert win.history_panel.findChild(QWidget, "historyTimeStream").isVisible()
        assert not win.history_panel.findChild(QPushButton, "historyBackToListBtn").isVisible()
    finally:
        win.close()
        win.deleteLater()
        ctrl.shutdown()
        store.close()
        apply_theme(qapp, mode="light")
