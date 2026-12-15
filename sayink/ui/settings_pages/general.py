"""Task-oriented General settings subpage: recording, recognition, meetings, and app/history."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from PyQt6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWIDGETSIZE_MAX,
    QWidget,
)

from sayink.audio_devices import (
    INPUT_SOURCE_MICROPHONE,
    INPUT_SOURCE_MIXED,
    INPUT_SOURCE_SYSTEM,
    input_source_label,
)
from sayink.config import (
    Config,
    DEFAULT_HOTKEY,
    OUTPUT_MODE_HISTORY,
    OUTPUT_MODE_PASTE,
    TRIGGER_MODE_CONTINUOUS,
    TRIGGER_MODE_HOTKEY,
)
from sayink.recognition_settings import RecognitionSettings, audio_source
from sayink.runtime_status import SegmentationStatus
from sayink.ui import design_tokens as tok
from sayink.ui import settings_styles
from sayink.ui.app_styles import install_spinbox_wheel_guard
from sayink.ui.dictation_hints import dictation_hints
from sayink.ui.hotkey_edit import HotkeyEdit, hotkey_conflict_warning
from sayink.ui.settings_components import (
    AudioSourcePicker,
    ElidedComboBox,
    SettingsPage,
    ThemeModeSegment,
    ToggleOptionRow,
    TriggerModePicker,
    _ControlRowLayout,
    chain_tab_order,
    device_selection_link,
    footnote,
    group_divider,
    inline_action_row,
    labeled_row,
    page_header,
    paint_device_selection_link,
    settings_group,
    settings_section,
    stacked_field_row,
    sync_group_tab_stop,
)
from sayink.ui.theme import normalize_theme_mode

log = logging.getLogger("SayInk")

MIXED_AUDIO_NOTE = (
    "音频来源：麦克风 + 电脑声音。线上会议可同时记录双方；外放时建议佩戴耳机，避免重复收音。"
)
SYSTEM_AUDIO_NOTE = (
    "音频来源：电脑声音。只录制系统播放的音频，不包含你的麦克风；开始录音前不会采集声音。"
)


def device_index(data: object) -> int:
    """Combo item data -> device index; 0 is a real device, only None means automatic."""
    return -1 if data is None else int(data)


def int_or(value: object, default: int) -> int:
    """A hand-edited config may hold ``null`` or text where a number is expected."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def configure_numeric_spin(spin: QSpinBox) -> None:
    """Shared metrics for flat themed QSpinBox steppers."""
    spin.setFixedWidth(tok.CONTROL_NUMERIC_WIDTH)
    spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.UpDownArrows)
    spin.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    install_spinbox_wheel_guard(spin)


def set_combo_by_data(combo: QComboBox, value: object) -> bool:
    idx = combo.findData(value)
    if idx >= 0:
        combo.setCurrentIndex(idx)
        return True
    if combo.count() > 0:
        combo.setCurrentIndex(0)
    return False


def set_checked_link(button: QPushButton, checked: bool) -> None:
    if button.isChecked() == checked:
        return
    blocker = QSignalBlocker(button)
    button.setChecked(checked)
    del blocker


def scroll_page_of(widget: QWidget) -> SettingsPage | None:
    w: QWidget | None = widget
    while w is not None:
        if isinstance(w, SettingsPage):
            return w
        w = w.parentWidget()
    return None


def set_section_visible(panel: QWidget, visible: bool) -> None:
    """Show or hide a collapsed block without a one-frame layout jump."""
    if panel.isVisible() == visible and (visible or panel.maximumHeight() == 0):
        return
    if visible:
        panel.setMaximumHeight(QWIDGETSIZE_MAX)
        saved = panel.property("_sectionMinHeight")
        if isinstance(saved, int) and saved > 0:
            panel.setMinimumHeight(saved)
        panel.setVisible(True)
        return
    if panel.property("_sectionMinHeight") is None:
        panel.setProperty("_sectionMinHeight", int(panel.minimumHeight()))
    panel.setMaximumHeight(0)
    panel.setVisible(False)
    panel.updateGeometry()


def settle_scroll_anchor(
    page: SettingsPage,
    anchor: QWidget,
    anchor_y: int,
    scroll_before: int,
) -> None:
    """Finish the show/hide layout before anything is painted."""
    host = page.widget()
    if host is None:
        return
    layout = host.layout()
    bar = page.verticalScrollBar()
    for _ in range(3):
        if layout is not None:
            layout.invalidate()
            layout.activate()
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        hint_h = host.sizeHint().height()
        if hint_h > 0 and host.height() != hint_h:
            host.resize(host.width(), hint_h)
        if layout is not None:
            layout.activate()
        QApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
        new_y = anchor.mapTo(host, anchor.rect().topLeft()).y()
        bar.setValue(0 if scroll_before == 0 else max(0, scroll_before + (new_y - anchor_y)))
        page._sync_scroll_gutter(bar.minimum(), bar.maximum())


def without_scroll_jump(anchor: QWidget, change: Callable[[], None]) -> None:
    """Run ``change`` without the scroll area shoving ``anchor`` around."""
    page = scroll_page_of(anchor)
    if page is None or not page.isVisible():
        change()
        return
    host = page.widget()
    anchor_y = anchor.mapTo(host, anchor.rect().topLeft()).y() if host is not None else 0
    scroll_before = page.verticalScrollBar().value()
    was_enabled = page.updatesEnabled()
    if was_enabled:
        page.setUpdatesEnabled(False)
    try:
        change()
        settle_scroll_anchor(page, anchor, anchor_y, scroll_before)
    finally:
        if was_enabled:
            page.setUpdatesEnabled(True)


def _card() -> tuple[QWidget, QVBoxLayout]:
    card = settings_group()
    lay = QVBoxLayout(card)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(0)
    return card, lay


def _ghost_button(
    text: str,
    slot: Callable[..., object],
    *,
    height: int = 32,
    tooltip: str = "",
) -> QPushButton:
    btn = QPushButton(text)
    btn.setProperty("viBtn", "ghostSm")
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setMinimumHeight(height)
    btn.setStyleSheet(settings_styles.BTN_GHOST_SM)
    if tooltip:
        btn.setToolTip(tooltip)
    btn.clicked.connect(slot)
    return btn


def _reveal_section(page: SettingsPage, target: QWidget) -> None:
    """Put the group title at the top of the viewport."""
    content = page.widget()
    if content is None:
        return
    top = target.mapTo(content, QPoint(0, 0)).y()
    bar = page.verticalScrollBar()
    bar.setValue(max(bar.minimum(), min(top - 8, bar.maximum())))


class SectionJumpBar(QWidget):
    """Typed quick-jump strip reaching any section on the general settings page."""

    jump_buttons: list[QPushButton]

    def __init__(
        self,
        page: SettingsPage,
        sections: list[tuple[str, QWidget]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("generalSectionNav")
        self.jump_buttons = []
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        for title, section in sections:
            button = QPushButton(title)
            button.setAccessibleName(title)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(settings_styles.BTN_GHOST_SM)
            button.clicked.connect(
                lambda _checked=False, target=section, scroller=page: _reveal_section(scroller, target)
            )
            row.addWidget(button, 0)
            self.jump_buttons.append(button)
        row.addStretch(1)


class GlossaryPlainTextEdit(QPlainTextEdit):
    """Multi-line glossary input that commits only when editing ends.

    Typing, newlines, IME composition, and temporary context-menu popups must
    not broadcast ``recognition_changed`` mid-edit; ``editing_finished`` fires
    only on a real (non-popup) focus loss.
    """

    editing_finished = pyqtSignal()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if event is not None and event.reason() == Qt.FocusReason.PopupFocusReason:
            return
        self.editing_finished.emit()


class GeneralSettingsPage(SettingsPage):
    """Strongly-typed General settings subpage owning all recording, recognition, meeting, and preference controls."""

    # Signals upward to SettingsWindow
    trigger_mode_toggled = pyqtSignal(bool)
    hotkey_capture_started = pyqtSignal()
    hotkey_capture_ended = pyqtSignal()
    hotkey_changed = pyqtSignal(str)
    hotkey_reset_requested = pyqtSignal()
    paste_last_hotkey_changed = pyqtSignal(str)
    rewrite_hotkey_changed = pyqtSignal(str)
    esc_stop_toggled = pyqtSignal(bool)
    input_source_toggled = pyqtSignal(bool)
    output_mode_changed = pyqtSignal(int)
    mic_probe_requested = pyqtSignal()
    audio_devices_reset_requested = pyqtSignal()
    advanced_audio_toggled = pyqtSignal(bool)
    audio_device_changed = pyqtSignal(int)
    audio_devices_refresh_requested = pyqtSignal()
    separate_lanes_toggled = pyqtSignal(bool)
    recognition_setting_changed = pyqtSignal()
    glossary_text_changed = pyqtSignal()
    glossary_editing_finished = pyqtSignal()
    glossary_clear_requested = pyqtSignal()
    vad_download_requested = pyqtSignal()
    meeting_setting_changed = pyqtSignal()
    meeting_audio_retention_changed = pyqtSignal()
    meeting_start_card_reset_requested = pyqtSignal()
    audio_recovery_requested = pyqtSignal()
    clear_meeting_audio_requested = pyqtSignal()
    llm_proxy_changed = pyqtSignal(int)
    llm_proxy_suffix_changed = pyqtSignal(str)
    theme_mode_changed = pyqtSignal(int)
    listen_bar_placement_changed = pyqtSignal(int)
    listen_bar_autohide_toggled = pyqtSignal(bool)
    auto_start_toggled = pyqtSignal(bool)
    sound_toggled = pyqtSignal(bool)
    restore_clipboard_toggled = pyqtSignal(bool)
    history_enabled_toggled = pyqtSignal(bool)
    history_limits_changed = pyqtSignal(int)
    history_limits_editing_finished = pyqtSignal()

    # Explicitly typed widget/control fields (eliminating 77 dynamic win._* injections)
    trigger_group: QButtonGroup
    trigger_continuous_rb: QRadioButton
    trigger_hotkey_rb: QRadioButton
    hotkey_edit: HotkeyEdit
    hotkey_hint: QLabel
    hotkey_conflict_label: QLabel
    hotkey_reset_btn: QPushButton
    extra_hotkeys_btn: QPushButton
    extra_hotkeys_panel: QWidget
    paste_last_hotkey_edit: HotkeyEdit
    paste_last_clear_btn: QPushButton
    rewrite_hotkey_edit: HotkeyEdit
    rewrite_clear_btn: QPushButton
    esc_stop_divider: QWidget
    esc_stop_row: ToggleOptionRow
    audio_device_buttons: tuple[QPushButton, QPushButton]
    advanced_mixing_btn: QPushButton
    advanced_mixing_panel: QWidget
    separate_lanes_row: ToggleOptionRow
    source_group: QButtonGroup
    src_mic_rb: QRadioButton
    src_sys_rb: QRadioButton
    src_mixed_rb: QRadioButton
    mixed_audio_callout: QLabel
    mixed_audio_callout_wrap: QWidget
    output_mode_row_title: QLabel
    output_mode_combo: ElidedComboBox
    output_mode_hint: QLabel
    enable_history_btn: QPushButton
    enable_history_wrap: QWidget
    mic_test_btn: QPushButton
    audio_device_summary: QLabel
    mic_reset_btn: QPushButton
    mic_level_label: QLabel
    mic_level_bar: QProgressBar
    mic_level_wrap: QWidget
    system_level_label: QLabel
    system_level_bar: QProgressBar
    system_level_wrap: QWidget
    mic_test_status: QLabel
    advanced_audio_btn: QPushButton
    advanced_audio_panel: QWidget
    mic_device_combo: ElidedComboBox
    system_device_combo: ElidedComboBox
    theme_combo: ThemeModeSegment
    theme_title_label: QLabel
    theme_desc_label: QLabel
    auto_start_row: ToggleOptionRow
    sound_row: ToggleOptionRow
    restore_clipboard_row: ToggleOptionRow
    history_enabled_row: ToggleOptionRow
    history_retention_days_spin: QSpinBox
    history_max_entries_spin: QSpinBox
    history_retention_divider: QWidget
    history_retention_row: QWidget
    history_max_entries_row: QWidget
    history_max_entries_divider: QWidget
    history_cleanup_hint: QLabel
    history_cleanup_hint_wrap: QWidget
    listen_bar_combo: ElidedComboBox
    advanced_network_btn: QPushButton
    advanced_network_panel: QWidget
    llm_proxy_combo: ElidedComboBox
    llm_proxy_suffix_edit: QLineEdit
    listen_bar_autohide_row: ToggleOptionRow
    meeting_save_audio_row: ToggleOptionRow
    meeting_audio_retention_combo: ElidedComboBox
    recovery_btn: QPushButton
    clear_meeting_audio_btn: QPushButton
    meeting_audio_cleanup_hint: QLabel
    meeting_language_combo: ElidedComboBox
    meeting_glossary_edit: GlossaryPlainTextEdit
    glossary_count_label: QLabel
    glossary_clear_btn: QPushButton
    recognition_capability_label: QLabel
    recognition_capability_row: QWidget
    recognition_apply_label: QLabel
    advanced_recognition_btn: QPushButton
    advanced_recognition_panel: QWidget
    vad_runtime_label: QLabel
    vad_download_status: QLabel
    vad_download_status_row: QWidget
    vad_download_btn: QPushButton
    vad_download_row: QWidget
    speaker_runtime_label: QLabel
    meeting_source_combo: ElidedComboBox
    meeting_model_combo: ElidedComboBox
    meeting_defaults_hint: QLabel
    meeting_start_card_row: ToggleOptionRow
    meeting_start_card_reset_btn: QPushButton
    section_jump_bar: SectionJumpBar
    general_section_jumps: list[QPushButton]
    general_footer_note: QLabel
    general_tab_chain: list[QWidget]
    audio_enum_warning: str

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.audio_enum_warning = ""
        self.add(page_header("通用", "设置录音、识别和历史记录。更改自动保存，生效时间在对应设置旁显示。"))
        recording = self._build_recording_section()
        refresh_btn, reset_btn = self.audio_device_buttons
        recognition = self._build_recognition_section()
        meeting = self._build_meeting_section()
        preferences = self._build_preferences_section()
        self.section_jump_bar = SectionJumpBar(self, [
            ("录音与输入", recording),
            ("识别", recognition),
            ("会议默认设置", meeting),
            ("应用与历史", preferences),
        ])
        self.general_section_jumps = self.section_jump_bar.jump_buttons
        self.add(self.section_jump_bar)
        self.add(recording)
        self.add(recognition)
        self.add(meeting)
        self.add(preferences)

        self.general_footer_note = footnote(
            "快捷键与输入法冲突时，可尝试其他组合；修改录音快捷键后自动保存。"
        )
        self.general_footer_note.setObjectName("generalFooterNote")
        self.general_footer_note.setAccessibleName("设置保存与快捷键提示")
        self.add(self.general_footer_note)

        # U-07: keyboard order follows the visual order top to bottom.
        self.general_tab_chain = [
            *self.general_section_jumps,
            self.trigger_hotkey_rb.parentWidget(),
            self.trigger_continuous_rb.parentWidget(),
            self.hotkey_edit,
            self.hotkey_reset_btn,
            self.esc_stop_row,
            self.src_mic_rb.parentWidget(),
            self.src_sys_rb.parentWidget(),
            self.src_mixed_rb.parentWidget(),
            self.output_mode_combo,
            self.enable_history_btn,
            self.mic_test_btn,
            self.mic_reset_btn,
            self.advanced_audio_btn,
            self.mic_device_combo,
            self.system_device_combo,
            refresh_btn,
            reset_btn,
            self.separate_lanes_row,
            self.meeting_language_combo,
            self.meeting_glossary_edit,
            self.glossary_clear_btn,
            self.advanced_recognition_btn,
            self.vad_download_btn,
            self.meeting_source_combo,
            self.meeting_model_combo,
            self.meeting_save_audio_row,
            self.meeting_audio_retention_combo,
            self.recovery_btn,
            self.clear_meeting_audio_btn,
            self.meeting_start_card_row,
            self.meeting_start_card_reset_btn,
            self.llm_proxy_combo,
            self.llm_proxy_suffix_edit,
            self.theme_combo,
            self.listen_bar_combo,
            self.listen_bar_autohide_row,
            self.auto_start_row,
            self.sound_row,
            self.restore_clipboard_row,
            self.history_enabled_row,
            self.history_retention_days_spin,
            self.history_max_entries_spin,
        ]
        chain_tab_order(self.general_tab_chain)

    def prepare_tab_navigation(self, next_focus: bool) -> None:
        if not next_focus:
            return
        fw = QApplication.focusWidget()
        refresh_btn, reset_btn = self.audio_device_buttons
        if fw in (self.advanced_audio_btn, reset_btn, refresh_btn) and not self.advanced_mixing_panel.isVisible():
            self.set_advanced_mixing_expanded(True)
        elif fw is self.meeting_start_card_reset_btn and not self.advanced_network_panel.isVisible():
            self.set_advanced_network_expanded(True)

    def focusNextPrevChild(self, next: bool) -> bool:
        self.prepare_tab_navigation(next)
        return super().focusNextPrevChild(next)

    # ── Section builders ──────────────────────────────────

    def _build_recording_section(self) -> QWidget:
        card, lay = _card()
        self.trigger_group = QButtonGroup(self)
        self.trigger_continuous_rb = QRadioButton()
        self.trigger_hotkey_rb = QRadioButton()
        for rb in (self.trigger_hotkey_rb, self.trigger_continuous_rb):
            self.trigger_group.addButton(rb)
            rb.toggled.connect(self.trigger_mode_toggled.emit)
        lay.addWidget(TriggerModePicker(self.trigger_continuous_rb, self.trigger_hotkey_rb))

        self.hotkey_edit = HotkeyEdit()
        self.hotkey_edit.setObjectName("HotkeyEdit")
        self.hotkey_edit.setMinimumHeight(40)
        self.hotkey_edit.capture_started.connect(self.hotkey_capture_started.emit)
        self.hotkey_edit.capture_ended.connect(self.hotkey_capture_ended.emit)
        self.hotkey_edit.hotkey_changed.connect(self.hotkey_changed.emit)
        self.hotkey_hint = QLabel()
        self.hotkey_hint.setWordWrap(True)
        self.hotkey_hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.hotkey_hint.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent; padding: 0 16px 12px 16px;"
        )
        self.hotkey_conflict_label = QLabel()
        self.hotkey_conflict_label.setWordWrap(True)
        self.hotkey_conflict_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.hotkey_conflict_label.setProperty("viTone", "idle")
        self.hotkey_conflict_label.hide()
        self.hotkey_reset_btn = _ghost_button(
            "快捷键恢复默认",
            self.hotkey_reset_requested.emit,
            tooltip="仅将录音快捷键恢复为 Alt+X，不改变转写模式、Esc、音频来源和结果去向",
        )
        self.hotkey_reset_btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        hotkey_input_row = QWidget()
        hotkey_input_lay = QHBoxLayout(hotkey_input_row)
        hotkey_input_lay.setContentsMargins(0, 0, 0, 0)
        hotkey_input_lay.setSpacing(8)
        hotkey_input_lay.addWidget(self.hotkey_edit, 1)
        hotkey_input_lay.addWidget(self.hotkey_reset_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(stacked_field_row("录音快捷键", hotkey_input_row, buddy=self.hotkey_edit))
        lay.addWidget(self.hotkey_hint)
        lay.addWidget(self.hotkey_conflict_label)
        self.hotkey_edit.hotkey_changed.connect(self.sync_hotkey_reset_state)
        self.sync_hotkey_reset_state(self.hotkey_edit.value)
        self._build_extra_hotkeys_panel(lay)
        self.esc_stop_divider = group_divider()
        lay.addWidget(self.esc_stop_divider)
        self.esc_stop_row = ToggleOptionRow(
            "允许 Esc 结束持续转写",
            "结束后继续识别已录内容；关闭后仍可再次长按录音快捷键、点转写条「结束」或通过托盘菜单结束",
        )
        self.esc_stop_row.toggled.connect(self.esc_stop_toggled.emit)
        lay.addWidget(self.esc_stop_row)
        lay.addWidget(group_divider())
        source_title = footnote("音频来源")
        source_title.setProperty("viRole", "importantHint")
        lay.addWidget(inline_action_row(source_title, margins=(16, 12, 16, 0)))
        self._build_source_picker(lay)
        self._build_output_controls(lay)
        lay.addWidget(group_divider())
        lay.addWidget(self._build_mic_test_row())
        self.audio_device_buttons = self._build_advanced_audio(lay)
        lay.addWidget(group_divider())
        self.advanced_mixing_btn = device_selection_link("实验性混音选项")
        self.advanced_mixing_btn.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.advanced_mixing_btn.toggled.connect(self.set_advanced_mixing_expanded)
        lay.addWidget(inline_action_row(self.advanced_mixing_btn, margins=(16, 8, 16, 8)))
        self.advanced_mixing_panel = QWidget()
        self.advanced_mixing_panel.setVisible(False)
        self.advanced_mixing_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        mixing_lay = QVBoxLayout(self.advanced_mixing_panel)
        mixing_lay.setContentsMargins(0, 0, 0, 0)
        mixing_lay.setSpacing(0)
        self.separate_lanes_row = ToggleOptionRow(
            "普通转写也分别识别混合音源",
            "会议会分别识别麦克风和电脑声音。普通转写启用后也会分开处理，可能增加耗时。下次录音生效。",
        )
        self.separate_lanes_row.toggled.connect(self.separate_lanes_toggled.emit)
        mixing_lay.addWidget(self.separate_lanes_row)
        lay.addWidget(self.advanced_mixing_panel)
        section = settings_section("录音与输入", card)
        section.setObjectName("recordingInputSection")
        # Stacked source cards can exceed the section's preferred height. Let
        # the scroll document allocate their full height at the current width.
        section.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        return section

    def _build_extra_hotkeys_panel(self, lay: QVBoxLayout) -> None:
        self.extra_hotkeys_btn = device_selection_link("扩展快捷键（重贴上一句 / 选中改写）")
        self.extra_hotkeys_btn.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.extra_hotkeys_btn.toggled.connect(self.set_extra_hotkeys_expanded)
        lay.addWidget(inline_action_row(self.extra_hotkeys_btn, margins=(16, 0, 16, 10)))

        self.extra_hotkeys_panel = QWidget()
        self.extra_hotkeys_panel.setVisible(False)
        self.extra_hotkeys_panel.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        ex_lay = QVBoxLayout(self.extra_hotkeys_panel)
        ex_lay.setContentsMargins(0, 0, 0, 0)
        ex_lay.setSpacing(0)
        ex_lay.addWidget(group_divider())

        self.paste_last_hotkey_edit = HotkeyEdit()
        self.paste_last_hotkey_edit.setAccessibleName("重贴上一句快捷键")
        self.paste_last_hotkey_edit.setMinimumHeight(36)
        self.paste_last_hotkey_edit.capture_started.connect(self.hotkey_capture_started.emit)
        self.paste_last_hotkey_edit.capture_ended.connect(self.hotkey_capture_ended.emit)
        self.paste_last_hotkey_edit.hotkey_changed.connect(self.paste_last_hotkey_changed.emit)
        self.paste_last_clear_btn = _ghost_button(
            "清空",
            lambda: self._clear_optional_hotkey(
                self.paste_last_hotkey_edit, self.paste_last_hotkey_changed
            ),
            tooltip="关闭重贴上一句快捷键",
        )
        paste_row = QWidget()
        paste_lay = QHBoxLayout(paste_row)
        paste_lay.setContentsMargins(0, 0, 0, 0)
        paste_lay.setSpacing(8)
        paste_lay.addWidget(self.paste_last_hotkey_edit, 1)
        paste_lay.addWidget(self.paste_last_clear_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        ex_lay.addWidget(
            stacked_field_row(
                "重贴上一句（可选）",
                paste_row,
                "按下后将最近一次转写结果粘贴到当前光标处（不新增历史记录）；默认留空不启用。",
                buddy=self.paste_last_hotkey_edit,
            )
        )
        ex_lay.addWidget(group_divider())

        self.rewrite_hotkey_edit = HotkeyEdit()
        self.rewrite_hotkey_edit.setAccessibleName("选中改写快捷键")
        self.rewrite_hotkey_edit.setMinimumHeight(36)
        self.rewrite_hotkey_edit.capture_started.connect(self.hotkey_capture_started.emit)
        self.rewrite_hotkey_edit.capture_ended.connect(self.hotkey_capture_ended.emit)
        self.rewrite_hotkey_edit.hotkey_changed.connect(self.rewrite_hotkey_changed.emit)
        self.rewrite_clear_btn = _ghost_button(
            "清空",
            lambda: self._clear_optional_hotkey(
                self.rewrite_hotkey_edit, self.rewrite_hotkey_changed
            ),
            tooltip="关闭选中改写快捷键",
        )
        rewrite_row = QWidget()
        rewrite_lay = QHBoxLayout(rewrite_row)
        rewrite_lay.setContentsMargins(0, 0, 0, 0)
        rewrite_lay.setSpacing(8)
        rewrite_lay.addWidget(self.rewrite_hotkey_edit, 1)
        rewrite_lay.addWidget(self.rewrite_clear_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        ex_lay.addWidget(
            stacked_field_row(
                "选中改写（可选）",
                rewrite_row,
                "先在编辑器中选中文字，再按住此快捷键说出指令（如「翻译成英文」「精简为三点」）。"
                "通过 Windows 无障碍接口无副作用读取选区，终端内绝不模拟 Ctrl+C；首次发往远程接口会弹窗确认。",
                buddy=self.rewrite_hotkey_edit,
            )
        )
        lay.addWidget(self.extra_hotkeys_panel)

    @staticmethod
    def _clear_optional_hotkey(edit: HotkeyEdit, sig: Any) -> None:
        edit.set_value("")
        sig.emit("")

    def set_extra_hotkeys_expanded(self, visible: bool) -> None:
        def change() -> None:
            set_section_visible(self.extra_hotkeys_panel, visible)
            self.extra_hotkeys_btn.setText(
                "收起扩展快捷键" if visible else "扩展快捷键（重贴上一句 / 选中改写）"
            )
            set_checked_link(self.extra_hotkeys_btn, visible)

        without_scroll_jump(self.extra_hotkeys_btn, change)

    def _build_source_picker(self, lay: QVBoxLayout) -> None:
        self.source_group = QButtonGroup(self)
        self.src_mic_rb = QRadioButton()
        self.src_sys_rb = QRadioButton()
        self.src_mixed_rb = QRadioButton()
        for rb in (self.src_mic_rb, self.src_sys_rb, self.src_mixed_rb):
            self.source_group.addButton(rb)
            rb.toggled.connect(self.input_source_toggled.emit)
        lay.addWidget(AudioSourcePicker(self.src_mic_rb, self.src_sys_rb, self.src_mixed_rb))

        self.mixed_audio_callout = footnote(MIXED_AUDIO_NOTE)
        self.mixed_audio_callout.setProperty("viRole", "importantHint")
        self.mixed_audio_callout_wrap = QWidget()
        callout_lay = QHBoxLayout(self.mixed_audio_callout_wrap)
        callout_lay.setContentsMargins(16, 0, 16, 8)
        callout_lay.addWidget(self.mixed_audio_callout)
        lay.addWidget(self.mixed_audio_callout_wrap)

    def _build_output_controls(self, lay: QVBoxLayout) -> None:
        self.output_mode_combo = ElidedComboBox()
        self.output_mode_combo.setAccessibleName("识别结果去向")
        self.output_mode_combo.addItem("自动（随音源切换）", "auto")
        self.output_mode_combo.addItem("输入当前光标", OUTPUT_MODE_PASTE)
        self.output_mode_combo.addItem("仅保存到历史", OUTPUT_MODE_HISTORY)
        self.output_mode_combo.currentIndexChanged.connect(self.output_mode_changed.emit)
        output_row = labeled_row("结果去向", self.output_mode_combo)
        title_labels = [lb for lb in output_row.findChildren(QLabel) if lb.property("viRole") == "rowTitle"]
        self.output_mode_row_title = title_labels[0] if title_labels else QLabel("结果去向")
        lay.addWidget(output_row)
        self.output_mode_hint = footnote("")
        self.output_mode_hint.setAccessibleName("当前结果去向说明")
        lay.addWidget(inline_action_row(self.output_mode_hint, margins=(16, 0, 16, 10)))
        self.enable_history_btn = _ghost_button(
            "开启转写历史",
            lambda: self.history_enabled_row.setChecked(True),
        )
        self.enable_history_wrap = inline_action_row(self.enable_history_btn, margins=(16, 0, 16, 12))
        self.enable_history_wrap.layout().setAlignment(self.enable_history_btn, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(self.enable_history_wrap)

    def _build_mic_test_row(self) -> QWidget:
        row = QWidget()
        row.setMinimumHeight(52)
        row_lay = QVBoxLayout(row)
        row_lay.setContentsMargins(16, 12, 16, 12)
        row_lay.setSpacing(6)
        self.mic_test_btn = QPushButton("测试声音（约 2 秒）")
        self.mic_test_btn.setProperty("viBtn", "ghostSm")
        self.mic_test_btn.setStyleSheet(settings_styles.BTN_GHOST_SM)
        self.mic_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mic_test_btn.setFixedHeight(36)
        self.mic_test_btn.clicked.connect(self.mic_probe_requested.emit)
        self.audio_device_summary = footnote("")
        self.audio_device_summary.setProperty("viRole", "importantHint")
        self.audio_device_summary.setAccessibleName("录音设备")
        row_lay.addWidget(self.audio_device_summary)
        self.mic_reset_btn = _ghost_button(
            "设备恢复自动选择",
            self.audio_devices_reset_requested.emit,
            height=36,
            tooltip="仅将麦克风和电脑声音设备恢复为自动选择，保留音频来源和结果去向",
        )
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addWidget(self.mic_test_btn)
        actions.addWidget(self.mic_reset_btn)
        actions.addStretch(1)
        row_lay.addLayout(actions)

        self.mic_level_wrap = QWidget()
        mic_meter_lay = QHBoxLayout(self.mic_level_wrap)
        mic_meter_lay.setContentsMargins(0, 0, 0, 0)
        mic_meter_lay.setSpacing(8)
        self.mic_level_label = footnote("麦克风")
        self.mic_level_label.setFixedWidth(48)
        self.mic_level_label.hide()
        self.mic_level_bar = QProgressBar()
        self.mic_level_bar.setRange(0, 100)
        self.mic_level_bar.setTextVisible(False)
        self.mic_level_bar.setFixedHeight(6)
        self.mic_level_bar.setAccessibleName("测试输入音量")
        self.mic_level_bar.hide()
        mic_meter_lay.addWidget(self.mic_level_label)
        mic_meter_lay.addWidget(self.mic_level_bar, 1)
        self.mic_level_wrap.hide()
        row_lay.addWidget(self.mic_level_wrap)

        self.system_level_wrap = QWidget()
        sys_meter_lay = QHBoxLayout(self.system_level_wrap)
        sys_meter_lay.setContentsMargins(0, 0, 0, 0)
        sys_meter_lay.setSpacing(8)
        self.system_level_label = footnote("电脑声")
        self.system_level_label.setFixedWidth(48)
        self.system_level_bar = QProgressBar()
        self.system_level_bar.setRange(0, 100)
        self.system_level_bar.setTextVisible(False)
        self.system_level_bar.setFixedHeight(6)
        self.system_level_bar.setAccessibleName("测试电脑声音量")
        self.system_level_bar.hide()
        sys_meter_lay.addWidget(self.system_level_label)
        sys_meter_lay.addWidget(self.system_level_bar, 1)
        self.system_level_wrap.hide()
        row_lay.addWidget(self.system_level_wrap)

        self.mic_test_status = QLabel("测试会临时采集约 2 秒声音，不保存音频或转写文本。")
        self.mic_test_status.setProperty("viRole", "importantHint")
        self.mic_test_status.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )
        self.mic_test_status.setWordWrap(True)
        row_lay.addWidget(self.mic_test_status)
        return row

    def _build_advanced_audio(self, lay: QVBoxLayout) -> tuple[QPushButton, QPushButton]:
        """Collapsible device pickers; returns the two buttons for the Tab chain."""
        link_row = QWidget()
        link_row.setMinimumHeight(36)
        link_lay = QHBoxLayout(link_row)
        link_lay.setContentsMargins(16, 0, 16, 12)
        link_lay.setSpacing(0)
        self.advanced_audio_btn = device_selection_link("手动选择音频设备")
        self.advanced_audio_btn.toggled.connect(self.advanced_audio_toggled.emit)
        link_lay.addWidget(self.advanced_audio_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        link_lay.addStretch(1)
        lay.addWidget(link_row)

        self.advanced_audio_panel = QWidget()
        self.advanced_audio_panel.setVisible(False)
        self.advanced_audio_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        adv_lay = QVBoxLayout(self.advanced_audio_panel)
        adv_lay.setContentsMargins(0, 0, 0, 0)
        adv_lay.setSpacing(0)
        self.mic_device_combo = ElidedComboBox()
        self.system_device_combo = ElidedComboBox()
        self.mic_device_combo.setAccessibleName("麦克风设备")
        self.system_device_combo.setAccessibleName("电脑声音设备")
        for combo in (self.mic_device_combo, self.system_device_combo):
            combo.currentIndexChanged.connect(self.audio_device_changed.emit)
        adv_lay.addWidget(labeled_row("麦克风", self.mic_device_combo))
        adv_lay.addWidget(group_divider())
        adv_lay.addWidget(labeled_row("电脑声音", self.system_device_combo))

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(16, 8, 16, 12)
        btn_row.setSpacing(8)
        refresh_btn = _ghost_button("刷新列表", self.audio_devices_refresh_requested.emit)
        reset_btn = _ghost_button(
            "恢复自动选择",
            self.audio_devices_reset_requested.emit,
            tooltip="让程序自动挑选设备，避免选到打不开的声卡",
        )
        btn_row.addWidget(refresh_btn)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch()
        adv_lay.addLayout(btn_row)
        lay.addWidget(self.advanced_audio_panel)
        return refresh_btn, reset_btn

    def _build_theme_row(self) -> QWidget:
        self.theme_combo = ThemeModeSegment()
        self.theme_combo.currentIndexChanged.connect(self.theme_mode_changed.emit)
        row = QWidget()
        row.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        row_lay = _ControlRowLayout(row)
        row_lay.setContentsMargins(16, 10, 16, 10)
        row_lay.setSpacing(12)
        text = QWidget()
        text_lay = QVBoxLayout(text)
        text_lay.setContentsMargins(0, 0, 0, 0)
        text_lay.setSpacing(2)
        self.theme_title_label = QLabel("主题")
        self.theme_title_label.setProperty("viRole", "rowTitle")
        self.theme_title_label.setStyleSheet(
            f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 400; background: transparent;"
        )
        self.theme_desc_label = QLabel("选择浅色、暗色，或跟随 Windows 外观")
        self.theme_desc_label.setProperty("viRole", "rowSubtitle")
        self.theme_desc_label.setWordWrap(True)
        self.theme_desc_label.setStyleSheet(
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
        text_lay.addWidget(self.theme_title_label)
        text_lay.addWidget(self.theme_desc_label)
        row_lay.addWidget(text, 1)
        row_lay.addWidget(self.theme_combo, 0, Qt.AlignmentFlag.AlignVCenter)
        return row

    def _build_toggle_rows(self, lay: QVBoxLayout) -> None:
        self.auto_start_row = ToggleOptionRow("开机时自动启动")
        self.sound_row = ToggleOptionRow("录音提示音")
        self.restore_clipboard_row = ToggleOptionRow(
            "粘贴后恢复剪贴板",
            "贴进光标后换回你原来复制的文字；关闭则转写留在剪贴板",
        )
        self.auto_start_row.toggled.connect(self.auto_start_toggled.emit)
        self.sound_row.toggled.connect(self.sound_toggled.emit)
        self.restore_clipboard_row.toggled.connect(self.restore_clipboard_toggled.emit)
        for row in (
            self.auto_start_row,
            self.sound_row,
            self.restore_clipboard_row,
        ):
            lay.addWidget(row)
            lay.addWidget(group_divider())

    def _build_history_rows(self, lay: QVBoxLayout) -> None:
        self.history_enabled_row = ToggleOptionRow(
            "保存转写历史", "历史只保存转写文本；关闭后停止新增转写"
        )
        self.history_retention_days_spin = QSpinBox()
        self.history_retention_days_spin.setRange(1, 3650)
        self.history_retention_days_spin.setSuffix(" 天")
        configure_numeric_spin(self.history_retention_days_spin)
        self.history_retention_days_spin.setAccessibleName("历史保留天数")
        self.history_max_entries_spin = QSpinBox()
        self.history_max_entries_spin.setRange(1, 100000)
        self.history_max_entries_spin.setSingleStep(100)
        self.history_max_entries_spin.setSuffix(" 场")
        configure_numeric_spin(self.history_max_entries_spin)
        self.history_max_entries_spin.setAccessibleName("最多保留会话数")
        self.history_enabled_row.toggled.connect(self.history_enabled_toggled.emit)
        self.history_retention_days_spin.valueChanged.connect(self.history_limits_changed.emit)
        self.history_max_entries_spin.valueChanged.connect(self.history_limits_changed.emit)
        self.history_retention_days_spin.editingFinished.connect(self.history_limits_editing_finished.emit)
        self.history_max_entries_spin.editingFinished.connect(self.history_limits_editing_finished.emit)
        lay.addWidget(self.history_enabled_row)
        self.history_retention_divider = group_divider()
        lay.addWidget(self.history_retention_divider)
        self.history_retention_row = labeled_row("保留天数", self.history_retention_days_spin, "超过天数的转写会自动清理")
        self.history_max_entries_row = labeled_row("最大会话数", self.history_max_entries_spin, "超过上限时先清理最早的转写")
        lay.addWidget(self.history_retention_row)
        self.history_max_entries_divider = group_divider()
        lay.addWidget(self.history_max_entries_divider)
        lay.addWidget(self.history_max_entries_row)
        self.history_cleanup_hint = footnote("保留规则同样适用于已有转写；保存新转写及启动时自动清理，无法撤销。会议记录不受影响。")
        self.history_cleanup_hint.setProperty("viRole", "importantHint")
        self.history_cleanup_hint_wrap = inline_action_row(self.history_cleanup_hint, margins=(16, 0, 16, 12))
        lay.addWidget(self.history_cleanup_hint_wrap)

    def _build_listen_bar_row(self) -> QWidget:
        from sayink.ui.island_chrome import LISTEN_BAR_PLACEMENT_LABELS

        self.listen_bar_combo = ElidedComboBox()
        self.listen_bar_combo.setAccessibleName("转写条位置")
        for key, label in LISTEN_BAR_PLACEMENT_LABELS:
            self.listen_bar_combo.addItem(label, key)
        self.listen_bar_combo.currentIndexChanged.connect(self.listen_bar_placement_changed.emit)
        return labeled_row(
            "转写条位置",
            self.listen_bar_combo,
            "单次转写短暂出现在上方；持续转写和会议默认在下方。拖动后会记住。",
        )

    def _build_preferences_section(self) -> QWidget:
        card, lay = _card()
        self.advanced_network_btn = device_selection_link("网络代理与内网直连")
        self.advanced_network_btn.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.advanced_network_btn.toggled.connect(self.set_advanced_network_expanded)
        lay.addWidget(inline_action_row(self.advanced_network_btn, margins=(16, 10, 16, 8)))
        self.advanced_network_panel = QWidget()
        self.advanced_network_panel.setVisible(False)
        self.advanced_network_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        net_lay = QVBoxLayout(self.advanced_network_panel)
        net_lay.setContentsMargins(0, 0, 0, 0)
        net_lay.setSpacing(0)
        self.llm_proxy_combo = ElidedComboBox()
        self.llm_proxy_combo.setAccessibleName("AI 服务代理模式")
        self.llm_proxy_combo.addItem("使用系统 / 环境代理", "system")
        self.llm_proxy_combo.addItem("直连（不使用代理）", "direct")
        self.llm_proxy_combo.currentIndexChanged.connect(self.llm_proxy_changed.emit)
        net_lay.addWidget(labeled_row(
            "AI 服务代理", self.llm_proxy_combo,
            "适用于连接测试、文字处理和会议纪要；内网接口超时可尝试直连。更新不受此设置影响。",
        ))
        self.llm_proxy_suffix_edit = QLineEdit()
        self.llm_proxy_suffix_edit.setAccessibleName("额外直连域名")
        self.llm_proxy_suffix_edit.setPlaceholderText(".example.internal")
        self.llm_proxy_suffix_edit.setClearButtonEnabled(True)
        self.llm_proxy_suffix_edit.textChanged.connect(self.llm_proxy_suffix_changed.emit)
        net_lay.addWidget(labeled_row(
            "额外直连域名",
            self.llm_proxy_suffix_edit,
            "仅在「使用系统 / 环境代理」时生效。每项是域名后缀，用逗号或空格分隔。本地和私网地址不用填写。",
        ))
        lay.addWidget(self.advanced_network_panel)
        lay.addWidget(group_divider())
        lay.addWidget(self._build_theme_row())
        lay.addWidget(group_divider())
        lay.addWidget(self._build_listen_bar_row())
        lay.addWidget(group_divider())
        self.listen_bar_autohide_row = ToggleOptionRow(
            "一段时间后收起转写文字",
            "持续转写和会议中，约 12 秒没有新文字就收起，鼠标移上去再展开。",
        )
        self.listen_bar_autohide_row.toggled.connect(self.listen_bar_autohide_toggled.emit)
        lay.addWidget(self.listen_bar_autohide_row)
        lay.addWidget(group_divider())
        self._build_toggle_rows(lay)
        self._build_history_rows(lay)
        bottom = QWidget()
        bottom.setFixedHeight(4)
        lay.addWidget(bottom)
        return settings_section("应用与历史", card)

    def _build_recognition_section(self) -> QWidget:
        """Common preferences, with actual runtime feedback supplied by App."""
        card, lay = _card()

        self.meeting_language_combo = ElidedComboBox()
        self.meeting_language_combo.setAccessibleName("识别语言")
        for key, label in (("auto", "自动（中文优先）"), ("zh", "中文"), ("en", "English"), ("ja", "日本語")):
            self.meeting_language_combo.addItem(label, key)
        self.meeting_language_combo.currentIndexChanged.connect(
            lambda _idx=0: self.recognition_setting_changed.emit()
        )
        lay.addWidget(labeled_row("识别语言", self.meeting_language_combo, "支持的模型会按此语言识别"))
        lay.addWidget(group_divider())

        self.meeting_glossary_edit = GlossaryPlainTextEdit()
        self.meeting_glossary_edit.setAccessibleName("自定义词汇")
        self.meeting_glossary_edit.setPlaceholderText("SayInk\n张鑫=张新、张欣")
        self.meeting_glossary_edit.setFixedHeight(96)
        self.meeting_glossary_edit.setTabChangesFocus(True)
        self.paint_glossary_edit()
        self.meeting_glossary_edit.textChanged.connect(self.glossary_text_changed.emit)
        self.meeting_glossary_edit.editing_finished.connect(self.glossary_editing_finished.emit)
        lay.addWidget(stacked_field_row(
            "自定义词汇", self.meeting_glossary_edit,
            "每行填写一个产品名、人名或专业术语，单次转写、持续转写和会议共用。"
            "支持热词的模型会在识别时参考前 30 个词（避免热词过多劣化识别准确率）。\n"
            "填写「正确词=误写1、误写2」可在识别后零延迟替换匹配的文字，适用于所有模型；请避免使用容易误替换的词。\n"
            "最多 500 个词；正确词和每个误写各不超过 20 字，每个词最多 5 个误写。离开输入框、切换页面或关闭设置时保存。",
        ))
        self.glossary_count_label = footnote("")
        self.glossary_clear_btn = _ghost_button(
            "清空词汇",
            self.glossary_clear_requested.emit,
            tooltip="清空全部自定义词汇（弹出确认）",
        )
        self.glossary_clear_btn.setAccessibleName("清空自定义词汇")
        glossary_meta_wrap = QWidget()
        glossary_meta_lay = QHBoxLayout(glossary_meta_wrap)
        glossary_meta_lay.setContentsMargins(16, 0, 16, 8)
        glossary_meta_lay.setSpacing(8)
        glossary_meta_lay.addWidget(self.glossary_count_label, 1)
        glossary_meta_lay.addWidget(self.glossary_clear_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.meeting_glossary_edit.textChanged.connect(self.update_glossary_count)
        lay.addWidget(glossary_meta_wrap)
        self.update_glossary_count()
        self.recognition_capability_label = footnote("")
        self.recognition_capability_row = inline_action_row(self.recognition_capability_label, margins=(16, 0, 16, 10))
        lay.addWidget(self.recognition_capability_row)
        self.recognition_apply_label = footnote("")
        lay.addWidget(inline_action_row(self.recognition_apply_label, margins=(16, 0, 16, 10)))

        self.advanced_recognition_btn = device_selection_link("高级识别设置")
        self.advanced_recognition_btn.setAccessibleName("展开高级识别设置")
        self.advanced_recognition_btn.toggled.connect(self.set_advanced_recognition_expanded)
        lay.addWidget(inline_action_row(self.advanced_recognition_btn, margins=(16, 0, 16, 12)))
        self.advanced_recognition_panel = QWidget()
        self.advanced_recognition_panel.setVisible(False)
        advanced = QVBoxLayout(self.advanced_recognition_panel)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.setSpacing(0)
        advanced.addWidget(group_divider())
        segmentation_hint = footnote("自动按语音和停顿分段；检测模型不可用时按音量分段。分段不决定标点，单次转写在松开快捷键后统一输出。")
        advanced.addWidget(inline_action_row(segmentation_hint, margins=(16, 10, 16, 8)))
        self.vad_runtime_label = footnote("尚未获取语音分段运行状态")
        self.vad_runtime_label.setAccessibleName("语音分段实际运行状态")
        advanced.addWidget(inline_action_row(self.vad_runtime_label, margins=(16, 0, 16, 8)))
        self.vad_download_status = footnote("")
        self.vad_download_status.setProperty("viRole", "importantHint")
        self.vad_download_status_row = inline_action_row(self.vad_download_status, margins=(16, 0, 16, 10))
        advanced.addWidget(self.vad_download_status_row)
        self.vad_download_btn = _ghost_button("下载语音检测模型（约 2 MB）", self.vad_download_requested.emit)
        self.vad_download_row = inline_action_row(self.vad_download_btn, margins=(16, 0, 16, 12))
        self.vad_download_row.layout().setAlignment(self.vad_download_btn, Qt.AlignmentFlag.AlignLeft)
        advanced.addWidget(self.vad_download_row)

        advanced.addWidget(group_divider())
        speaker_diag_title = footnote("说话人区分（会议及使用电脑声音的持续转写中自动启用）")
        speaker_diag_title.setProperty("viRole", "importantHint")
        advanced.addWidget(inline_action_row(speaker_diag_title, margins=(16, 10, 16, 4)))
        self.speaker_runtime_label = footnote("尚未获取说话人区分运行状态")
        advanced.addWidget(inline_action_row(self.speaker_runtime_label, margins=(16, 0, 16, 8)))
        lay.addWidget(self.advanced_recognition_panel)
        section = settings_section("识别", card)
        section.setObjectName("sharedRecognitionSection")
        return section

    def _build_meeting_section(self) -> QWidget:
        from sayink.speech_recognizer import MODEL_REGISTRY

        card, lay = _card()
        self.meeting_source_combo = ElidedComboBox()
        self.meeting_source_combo.setAccessibleName("会议音频来源")
        for key in ("mixed", "microphone", "system"):
            self.meeting_source_combo.addItem(input_source_label(key), key)
        self.meeting_source_combo.currentIndexChanged.connect(
            lambda _idx=0: self.meeting_setting_changed.emit()
        )
        lay.addWidget(labeled_row(
            "默认音频来源", self.meeting_source_combo,
            "会议会区分说话人。姓名来自自报或手动命名，不会做身份核验。线上会议需要包含电脑声音才能录到对方。",
        ))
        lay.addWidget(group_divider())
        self.meeting_model_combo = ElidedComboBox()
        self.meeting_model_combo.setAccessibleName("会议识别模型")
        self.meeting_model_combo.addItem("与转写相同", "")
        for model in MODEL_REGISTRY:
            self.meeting_model_combo.addItem(model["name"], model["id"])
        self.meeting_model_combo.currentIndexChanged.connect(
            lambda _idx=0: self.meeting_setting_changed.emit()
        )
        lay.addWidget(labeled_row("会议识别模型", self.meeting_model_combo, "可为会议单独指定；开始卡片的修改仅用于本场"))
        self.meeting_defaults_hint = footnote("")
        self.meeting_defaults_hint.setProperty("viRole", "importantHint")
        lay.addWidget(inline_action_row(self.meeting_defaults_hint, margins=(16, 0, 16, 10)))
        lay.addWidget(group_divider())
        self.meeting_save_audio_row = ToggleOptionRow(
            "保存会议录音",
            "结束后可点文字回放，只存在本机；可设置自动清理期限或仅清理录音。",
        )
        self.meeting_save_audio_row.toggled.connect(
            lambda _checked=False: self.meeting_setting_changed.emit()
        )
        lay.addWidget(self.meeting_save_audio_row)
        self.meeting_audio_retention_combo = ElidedComboBox()
        self.meeting_audio_retention_combo.setAccessibleName("会议录音保留期限")
        self.meeting_audio_retention_combo.addItem("长期保留（随会议删除）", 0)
        self.meeting_audio_retention_combo.addItem("7 天后自动清理录音", 7)
        self.meeting_audio_retention_combo.addItem("30 天后自动清理录音", 30)
        self.meeting_audio_retention_combo.addItem("90 天后自动清理录音", 90)
        self.meeting_audio_retention_combo.currentIndexChanged.connect(
            lambda _idx=0: self.meeting_audio_retention_changed.emit()
        )
        lay.addWidget(
            labeled_row(
                "录音保留期限",
                self.meeting_audio_retention_combo,
                "仅清理已结束会议的本机录音缓存，文字稿、笔记与纪要始终保留",
            )
        )
        self.recovery_btn = _ghost_button(
            "查看 / 恢复未完成录音",
            self.audio_recovery_requested.emit,
            tooltip="查看异常中断的会议录音缓存，支持导出 WAV 或重新识别文字",
        )
        self.clear_meeting_audio_btn = _ghost_button(
            "清理已保存录音…",
            self.clear_meeting_audio_requested.emit,
            tooltip="仅清理已结束会议的本机录音缓存，保留全部文字稿、笔记与纪要，不删除外部导入文件",
        )
        audio_actions_wrap = QWidget()
        audio_actions_lay = QHBoxLayout(audio_actions_wrap)
        audio_actions_lay.setContentsMargins(0, 0, 0, 0)
        audio_actions_lay.setSpacing(8)
        audio_actions_lay.addWidget(self.recovery_btn)
        audio_actions_lay.addWidget(self.clear_meeting_audio_btn)
        audio_actions_lay.addStretch(1)
        lay.addWidget(inline_action_row(audio_actions_wrap))
        self.meeting_audio_cleanup_hint = footnote("")
        self.meeting_audio_cleanup_hint.setProperty("viRole", "importantHint")
        self.meeting_audio_cleanup_hint.hide()
        lay.addWidget(inline_action_row(self.meeting_audio_cleanup_hint, margins=(16, 0, 16, 10)))
        lay.addWidget(group_divider())
        self.meeting_start_card_row = ToggleOptionRow(
            "开始前显示会议信息卡", "填写标题、参会人与议程；关闭后从托盘直接开始",
        )
        self.meeting_start_card_row.toggled.connect(
            lambda _checked=False: self.meeting_setting_changed.emit()
        )
        lay.addWidget(self.meeting_start_card_row)
        self.meeting_start_card_reset_btn = _ghost_button(
            "开始卡片恢复默认",
            self.meeting_start_card_reset_requested.emit,
            tooltip="仅重新开启开始前的会议信息卡，不改变会议音源、会议模型和纪要模板",
        )
        lay.addWidget(inline_action_row(self.meeting_start_card_reset_btn))
        section = settings_section("会议默认设置", card)
        section.setObjectName("meetingDefaultsSection")
        return section

    # ── Page-owned UI & state helpers ──────────────────────

    def paint_glossary_edit(self) -> None:
        self.meeting_glossary_edit.setStyleSheet(f"""
            QPlainTextEdit {{
                background: {tok.INPUT_BG}; color: {tok.TEXT};
                border: 1px solid {tok.HAIRLINE}; border-radius: {tok.RADIUS_MD}px;
                padding: 8px 12px; font-size: {tok.TYPE_BODY_SM}px; font-family: {tok.FONT};
            }}
            QPlainTextEdit:focus {{
                border: 2px solid {tok.ACCENT_FOCUS};
                padding: 7px 11px;
            }}
        """)

    def paint_hotkey_conflict_label(self) -> None:
        tone = self.hotkey_conflict_label.property("viTone") or "idle"
        color = tok.RED_TEXT if tone == "error" else tok.AMBER_TEXT
        weight = 700 if tone == "error" else 400
        self.hotkey_conflict_label.setStyleSheet(
            f"color: {color}; font-size: {tok.TYPE_FOOTNOTE}px; font-weight: {weight};"
            f" background: transparent; padding: 0 16px 10px 16px;"
        )

    def show_hotkey_feedback(self, text: str, *, error: bool = False) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            self.hotkey_conflict_label.setProperty("viTone", "idle")
            self.hotkey_conflict_label.clear()
            self.hotkey_conflict_label.hide()
            return
        self.hotkey_conflict_label.setProperty("viTone", "error" if error else "warn")
        self.hotkey_conflict_label.setText(cleaned)
        self.paint_hotkey_conflict_label()
        self.hotkey_conflict_label.show()

    def apply_theme(self) -> None:
        from sayink.ui.settings_components import _set_css

        _set_css(
            self.hotkey_hint,
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent; padding: 0 16px 12px 16px;",
        )
        self.paint_hotkey_conflict_label()
        for button in self.general_section_jumps:
            _set_css(button, settings_styles.BTN_GHOST_SM)
        for btn in (
            self.extra_hotkeys_btn,
            self.advanced_audio_btn,
            self.advanced_mixing_btn,
            self.advanced_recognition_btn,
            self.advanced_network_btn,
        ):
            paint_device_selection_link(btn)
        self.paint_glossary_edit()
        meter_css = (
            f"QProgressBar {{ border: none; background: {tok.SURFACE_PEARL}; border-radius: 3px; }}"
            f"QProgressBar::chunk {{ background: {tok.ACCENT}; border-radius: 3px; }}"
        )
        _set_css(self.mic_level_bar, meter_css)
        _set_css(self.system_level_bar, meter_css)

    def selected_input_source(self) -> str:
        if self.src_sys_rb.isChecked():
            return INPUT_SOURCE_SYSTEM
        if self.src_mixed_rb.isChecked():
            return INPUT_SOURCE_MIXED
        return INPUT_SOURCE_MICROPHONE

    def selected_trigger_mode(self) -> str:
        if self.trigger_hotkey_rb.isChecked():
            return TRIGGER_MODE_HOTKEY
        return TRIGGER_MODE_CONTINUOUS

    def sync_source_device_controls(self) -> None:
        src = self.selected_input_source()
        mic_on = src in (INPUT_SOURCE_MICROPHONE, INPUT_SOURCE_MIXED)
        sys_on = src in (INPUT_SOURCE_SYSTEM, INPUT_SOURCE_MIXED)
        self.mic_device_combo.setEnabled(mic_on)
        self.system_device_combo.setEnabled(sys_on)
        mixed = self.src_mixed_rb.isChecked()
        show_note = mixed or src == INPUT_SOURCE_SYSTEM
        self.mixed_audio_callout.setText(MIXED_AUDIO_NOTE if mixed else SYSTEM_AUDIO_NOTE)
        self.mixed_audio_callout.setVisible(show_note)
        set_section_visible(self.mixed_audio_callout_wrap, show_note)

    def apply_input_source_radios(self, source: str) -> None:
        if source == INPUT_SOURCE_SYSTEM:
            self.src_sys_rb.setChecked(True)
        elif source == INPUT_SOURCE_MIXED:
            self.src_mixed_rb.setChecked(True)
        else:
            self.src_mic_rb.setChecked(True)
        self.sync_source_device_controls()
        sync_group_tab_stop(self.source_group)

    def apply_trigger_mode_radios(self, mode: str) -> None:
        if mode == TRIGGER_MODE_HOTKEY:
            self.trigger_hotkey_rb.setChecked(True)
        else:
            self.trigger_continuous_rb.setChecked(True)
        sync_group_tab_stop(self.trigger_group)

    def ensure_automatic_device_items(self) -> None:
        for combo in (self.mic_device_combo, self.system_device_combo):
            blocker = QSignalBlocker(combo)
            if combo.findData(-1) < 0:
                combo.insertItem(0, "自动选择", -1)
            del blocker

    def saved_devices_are_listed(self, mic: int, system: int) -> bool:
        return (
            self.mic_device_combo.findData(mic) >= 0
            and self.system_device_combo.findData(system) >= 0
        )

    def populate_audio_device_combos(
        self,
        mic_devices_fn: Callable[[], list],
        system_devices_fn: Callable[[], list],
    ) -> None:
        mic_sel = self.mic_device_combo.currentData() if self.mic_device_combo.count() else -1
        sys_sel = self.system_device_combo.currentData() if self.system_device_combo.count() else -1
        enum_failed: list[str] = []

        mic_blocker = QSignalBlocker(self.mic_device_combo)
        sys_blocker = QSignalBlocker(self.system_device_combo)

        self.mic_device_combo.clear()
        self.mic_device_combo.addItem("自动选择", -1)
        try:
            for dev in mic_devices_fn():
                self.mic_device_combo.addItem(dev.label, dev.index)
        except Exception as exc:
            log.warning("枚举麦克风设备失败: %s", exc)
            enum_failed.append("麦克风")

        self.system_device_combo.clear()
        self.system_device_combo.addItem("自动选择", -1)
        try:
            for dev in system_devices_fn():
                self.system_device_combo.addItem(dev.label, dev.index)
        except Exception as exc:
            log.warning("枚举电脑声音设备失败: %s", exc)
            enum_failed.append("电脑声音")

        self.audio_enum_warning = (
            f"{'、'.join(enum_failed)}列表读取受限，已保持自动选择；可点击「刷新列表」重试"
            if enum_failed
            else ""
        )

        for combo, selected in ((self.mic_device_combo, mic_sel), (self.system_device_combo, sys_sel)):
            if selected is None:
                continue
            if int(selected) >= 0 and combo.findData(int(selected)) < 0:
                combo.addItem("原设备已不可用，请重新选择", int(selected))
            set_combo_by_data(combo, int(selected))
        del mic_blocker, sys_blocker

    def current_audio_probe_config(self) -> tuple[str, int, int]:
        return (
            self.selected_input_source(),
            int(self.mic_device_combo.currentData() if self.mic_device_combo.currentData() is not None else -1),
            int(self.system_device_combo.currentData() if self.system_device_combo.currentData() is not None else -1),
        )

    def update_audio_device_summary(self) -> None:
        source = self.selected_input_source()
        lines = []
        for key, title, combo in (
            (INPUT_SOURCE_MICROPHONE, "麦克风", self.mic_device_combo),
            (INPUT_SOURCE_SYSTEM, "电脑声音", self.system_device_combo),
        ):
            if source not in (key, INPUT_SOURCE_MIXED):
                continue
            automatic = device_index(combo.currentData()) < 0
            device = "自动选择（测试或录音时确定设备）" if automatic else combo.currentText()
            lines.append(f"{title}：{device}")
        if self.audio_enum_warning:
            lines.append(self.audio_enum_warning)
        self.audio_device_summary.setText("\n".join(lines))
        summary_height = self.audio_device_summary.fontMetrics().lineSpacing() * 2 + 2
        if self.audio_device_summary.minimumHeight() < summary_height:
            self.audio_device_summary.setMinimumHeight(summary_height)

    def show_probe_meters(self, *, mixed: bool) -> None:
        self.mic_level_bar.setValue(0)
        self.system_level_bar.setValue(0)
        self.mic_level_label.setVisible(mixed)
        self.mic_level_bar.show()
        self.mic_level_wrap.show()
        if mixed:
            self.system_level_bar.show()
            self.system_level_wrap.show()
        else:
            self.system_level_bar.hide()
            self.system_level_wrap.hide()

    def hide_probe_meters(self) -> None:
        self.mic_level_label.hide()
        self.mic_level_bar.hide()
        self.mic_level_wrap.hide()
        self.system_level_bar.hide()
        self.system_level_wrap.hide()

    def set_probe_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.mic_test_btn,
            self.mic_reset_btn,
            self.advanced_audio_btn,
            self.advanced_audio_panel,
            self.src_mic_rb.parentWidget(),
            self.src_sys_rb.parentWidget(),
            self.src_mixed_rb.parentWidget(),
        ):
            if widget is not None:
                widget.setEnabled(enabled)

    def set_advanced_audio_expanded(
        self,
        visible: bool,
        *,
        before_show: Callable[[], None] | None = None,
    ) -> None:
        def change() -> None:
            if visible and before_show is not None:
                before_show()
            set_section_visible(self.advanced_audio_panel, visible)
            self.advanced_audio_btn.setText(
                "收起音频设备" if visible else "手动选择音频设备"
            )
            self.advanced_audio_btn.setAccessibleName(
                "收起手动选择音频设备" if visible else "展开手动选择音频设备"
            )
            set_checked_link(self.advanced_audio_btn, visible)

        without_scroll_jump(self.advanced_audio_btn, change)

    def set_advanced_mixing_expanded(self, visible: bool) -> None:
        def change() -> None:
            set_section_visible(self.advanced_mixing_panel, visible)
            self.advanced_mixing_btn.setText(
                "收起实验性混音选项" if visible else "实验性混音选项"
            )
            self.advanced_mixing_btn.setAccessibleName(
                "收起实验性混音选项" if visible else "展开实验性混音选项"
            )
            set_checked_link(self.advanced_mixing_btn, visible)

        without_scroll_jump(self.advanced_mixing_btn, change)

    def set_advanced_network_expanded(self, visible: bool) -> None:
        def change() -> None:
            set_section_visible(self.advanced_network_panel, visible)
            self.advanced_network_btn.setText(
                "收起网络代理与内网直连" if visible else "网络代理与内网直连"
            )
            self.advanced_network_btn.setAccessibleName(
                "收起网络代理与内网直连" if visible else "展开网络代理与内网直连"
            )
            set_checked_link(self.advanced_network_btn, visible)

        without_scroll_jump(self.advanced_network_btn, change)

    def reveal_proxy_settings(self) -> None:
        self.set_advanced_network_expanded(True)
        _reveal_section(self, self.advanced_network_btn)
        self.llm_proxy_combo.setFocus()

    def set_advanced_recognition_expanded(self, visible: bool) -> None:
        def change() -> None:
            set_section_visible(self.advanced_recognition_panel, visible)
            self.advanced_recognition_btn.setText(
                "收起高级识别设置" if visible else "高级识别设置"
            )
            self.advanced_recognition_btn.setAccessibleName(
                "收起高级识别设置" if visible else "展开高级识别设置"
            )
            set_checked_link(self.advanced_recognition_btn, visible)

        without_scroll_jump(self.advanced_recognition_btn, change)

    def refresh_history_controls(self) -> None:
        prefix = "" if self.history_enabled_row.isChecked() else "已停止新增转写；"
        self.history_cleanup_hint.setText(
            prefix + "已有转写仍按以上规则保留，超限清理无法撤销。保存新转写及启动时执行；会议记录不受影响。"
        )

    @staticmethod
    def _is_default_hotkey(raw_hotkey: str | None) -> bool:
        normalized = "+".join(
            part.strip().lower()
            for part in str(raw_hotkey or "").strip().split("+")
            if part.strip()
        )
        return normalized == DEFAULT_HOTKEY.lower()

    def sync_hotkey_reset_state(self, raw_hotkey: str | None = None) -> None:
        value = self.hotkey_edit.value if raw_hotkey is None else raw_hotkey
        is_default = self._is_default_hotkey(value)
        self.hotkey_reset_btn.setEnabled(not is_default)
        self.hotkey_reset_btn.setToolTip(
            "当前已是默认快捷键 Alt+X。"
            if is_default else
            "恢复为 Alt+X，不改变转写模式、Esc、音频来源和结果去向。"
        )

    def refresh_hotkey_hint(self, config: Config, *, deferred_notice: bool = False) -> None:
        raw_hotkey = str(config.get("hotkey", DEFAULT_HOTKEY) or "")
        if not raw_hotkey:
            hint_text = (
                "当前未绑定录音快捷键。点击上方输入框后按下组合键即可重新绑定，或点击下方「快捷键恢复默认」。"
            )
            self.show_hotkey_feedback("", error=False)
        else:
            hint_text = dictation_hints(config).detail
            self.show_hotkey_feedback(hotkey_conflict_warning(raw_hotkey), error=False)
        if deferred_notice:
            hint_text = f"已保存，下次转写生效。{hint_text}"
        self.hotkey_hint.setText(hint_text)
        fg = tok.AMBER_TEXT if deferred_notice else tok.TEXT_SEC
        self.hotkey_hint.setStyleSheet(
            f"color: {fg}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent; padding: 0 16px 12px 16px;"
        )
        self.hotkey_hint.setToolTip("启动阈值：单次转写按住约 0.18 秒；持续转写按住约 0.30 秒，避免误触。")
        self.sync_hotkey_reset_state(raw_hotkey)
        continuous = self.selected_trigger_mode() == TRIGGER_MODE_CONTINUOUS
        set_section_visible(self.esc_stop_row, continuous)
        set_section_visible(self.esc_stop_divider, continuous)

    def refresh_output_controls(self, config: Config, *, deferred_notice: bool = False) -> None:
        hints = dictation_hints(config)
        automatic = config.output_follows_input_source()
        choice = "auto" if automatic else config.output_mode()
        was_blocked = self.output_mode_combo.blockSignals(True)
        set_combo_by_data(self.output_mode_combo, choice)
        self.output_mode_combo.blockSignals(was_blocked)
        history_only = config.history_only_output()
        destination = "仅保存到历史，不输入其他应用" if history_only else "输入当前光标"
        rule = (
            "自动规则：麦克风输入当前光标，电脑声音和混合音源仅保存到历史"
            if automatic else "固定选择，切换音源后保持不变"
        )
        is_cont = self.selected_trigger_mode() == TRIGGER_MODE_CONTINUOUS
        mode_name = "持续转写" if is_cont else "单次转写"
        other_name = "单次转写" if is_cont else "持续转写"
        other_trigger = TRIGGER_MODE_HOTKEY if is_cont else TRIGGER_MODE_CONTINUOUS
        other_mode, other_follows = Config._destination_for(config, other_trigger)
        if other_follows:
            other_dest = (
                "自动随音源（当前仅保存到历史）"
                if self.selected_input_source() != INPUT_SOURCE_MICROPHONE
                else "自动随音源（当前输入光标）"
            )
        else:
            other_dest = "仅保存到历史" if other_mode == OUTPUT_MODE_HISTORY else "输入当前光标"
        self.output_mode_row_title.setText(f"结果去向（{mode_name}）")
        text = f"当前是{mode_name}：{destination}。{rule}。{other_name}独立配置为：{other_dest}。"
        color = tok.TEXT_SEC
        if hints.output_warning:
            text = "历史已关闭：结果不会保存或输入其他应用。请开启转写历史，或改为输入当前光标。"
            color = tok.RED
        else:
            if not history_only and self.selected_input_source() != INPUT_SOURCE_MICROPHONE:
                text += " 电脑声音的识别结果也会输入光标处，请确认目标窗口。"
            if deferred_notice:
                text = f"已保存，下次转写生效。{text}"
                color = tok.AMBER_TEXT
        self.output_mode_hint.setText(text)
        self.output_mode_hint.setStyleSheet(
            f"color: {color}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )
        set_section_visible(self.enable_history_wrap, hints.output_warning)
        self.restore_clipboard_row.setEnabled(not history_only)
        self.restore_clipboard_row.setToolTip("仅在结果输入当前光标时使用" if history_only else "")

    def refresh_meeting_defaults(self, config: Config) -> None:
        from sayink.speech_recognizer import get_model_info, is_model_downloaded

        model_id = config.get("stt.model_id", "")
        info = get_model_info(model_id)
        model_name = info["name"] if info else model_id or "尚未选择"
        if self.meeting_model_combo.count():
            self.meeting_model_combo.setItemText(0, f"与转写相同（当前：{model_name}）")
        selected = self.meeting_model_combo.currentData()
        selected_info = get_model_info(selected) if selected else None
        effective_name = selected_info["name"] if selected_info else model_name
        model_missing = bool(selected and not is_model_downloaded(selected))
        if model_missing:
            effective_name = f"{effective_name} 未下载，请到「引擎」下载或改选「与转写相同」"
        effective_source = self.meeting_source_combo.currentText()
        self.meeting_defaults_hint.setText(
            f"新会议：{effective_source} · {effective_name}。仅影响之后开始的会议。"
        )
        self.meeting_defaults_hint.setStyleSheet(
            f"color: {tok.AMBER_TEXT if model_missing else tok.TEXT_SEC};"
            f" font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )

    def refresh_recognition_feedback(
        self,
        config: Config,
        *,
        segmentation_status: SegmentationStatus | None,
        speaker_runtime_text: str,
        recognition_pending: bool,
        glossary_skip_note: str = "",
        vad_downloading: bool = False,
        save_failed: bool = False,
    ) -> None:
        from sayink.speech_recognizer import AUX_MODEL_SILERO_VAD, is_model_downloaded

        shared = RecognitionSettings.from_config(config)
        downloaded = is_model_downloaded(AUX_MODEL_SILERO_VAD)
        failed = bool(segmentation_status is not None and segmentation_status.error)
        if segmentation_status is not None:
            scope = "当前会议" if segmentation_status.meeting else "当前转写"
            text = f"{scope}：{segmentation_status.label}"
            if (
                recognition_pending
                and downloaded
                and segmentation_status.requested == "silero"
                and not segmentation_status.model_available
            ):
                text = f"{scope}：Silero VAD 已下载，待本场结束后加载 · 当前使用能量断句"
            self.vad_runtime_label.setToolTip(segmentation_status.error)
        elif downloaded:
            text = "Silero VAD 已下载 · 尚未确认加载状态"
        else:
            text = "Silero VAD 未下载 · 自动使用能量断句"
        self.vad_runtime_label.setText(text)
        fg = tok.TEXT_SEC
        if segmentation_status is not None:
            if segmentation_status.error:
                fg = tok.RED
            elif segmentation_status.effective == "silero":
                fg = tok.GREEN_TEXT
            elif segmentation_status.requested == "silero":
                fg = tok.AMBER_TEXT
        self.vad_runtime_label.setStyleSheet(
            f"color: {fg}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )
        apply_fg = tok.RED_TEXT if save_failed else (tok.AMBER_TEXT if recognition_pending else tok.TEXT_SEC)
        apply_weight = 700 if save_failed else 400
        self.recognition_apply_label.setStyleSheet(
            f"color: {apply_fg}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" font-weight: {apply_weight}; background: transparent;"
        )
        self.speaker_runtime_label.setText(speaker_runtime_text)
        self.recognition_capability_label.setText("\n".join(shared.notes))
        self.recognition_capability_label.setVisible(bool(shared.notes))
        set_section_visible(self.recognition_capability_row, bool(shared.notes))
        apply_parts: list[str] = []
        if save_failed:
            apply_parts.append("配置写入磁盘失败，请检查配置文件目录权限。")
        elif recognition_pending:
            apply_parts.append("已保存 · 待本场结束且已录语音处理完成后生效。")
        if glossary_skip_note:
            apply_parts.append(glossary_skip_note)
        if failed:
            apply_parts.append("语音检测模型加载失败，当前按音量分段。可展开高级设置修复。")
        apply_text = " ".join(apply_parts)
        self.recognition_apply_label.setText(apply_text)
        show_apply = bool(apply_text)
        self.recognition_apply_label.setVisible(show_apply)
        apply_row = self.recognition_apply_label.parentWidget()
        if apply_row is not None:
            set_section_visible(apply_row, show_apply)
        if not vad_downloading:
            set_section_visible(self.vad_download_row, not downloaded or failed)
            set_section_visible(self.vad_download_status_row, False)
            self.vad_download_btn.setEnabled(True)
            self.vad_download_btn.setText("修复语音检测模型" if downloaded and failed else "下载语音检测模型（约 2 MB）")
            self.vad_download_btn.setToolTip(
                "校验或重新下载模型，并在空闲时重新加载。" if downloaded and failed else ""
            )

    def update_vad_download_progress(self, pct: int) -> None:
        self.vad_download_row.show()
        self.vad_download_status_row.hide()
        self.vad_download_btn.setEnabled(False)
        self.vad_download_btn.setText(f"下载中 {int(pct)}%")

    def load_config(self, config: Config) -> None:
        from sayink.ui.island_chrome import normalize_listen_bar_placement

        proxy_mode = config.get("llm.proxy_mode", "system")
        resolved_proxy = proxy_mode if proxy_mode in ("system", "direct") else "system"
        set_combo_by_data(self.llm_proxy_combo, resolved_proxy)
        proxy_suffix = str(config.get("llm.proxy_bypass_suffixes", "") or "")
        self.llm_proxy_suffix_edit.setText(proxy_suffix)
        self.hotkey_edit.set_value(config.get("hotkey", DEFAULT_HOTKEY))
        self.sync_hotkey_reset_state(config.get("hotkey", DEFAULT_HOTKEY))
        paste_last_hk = str(config.get("audio.paste_last_hotkey", "") or "")
        rewrite_hk = str(config.get("audio.rewrite_hotkey", "") or "")
        self.paste_last_hotkey_edit.set_value(paste_last_hk)
        self.rewrite_hotkey_edit.set_value(rewrite_hk)
        if paste_last_hk or rewrite_hk:
            self.set_extra_hotkeys_expanded(True)
        self.auto_start_row.setChecked(config.get("auto_start", False))
        self.sound_row.setChecked(config.get("sound_enabled", True))
        self.restore_clipboard_row.setChecked(bool(config.get("output.restore_clipboard", True)))
        output_choice = "auto" if config.output_follows_input_source() else config.output_mode()
        set_combo_by_data(self.output_mode_combo, output_choice)
        self.esc_stop_row.setChecked(bool(config.get("audio.esc_stops_continuous", True)))
        self.history_enabled_row.setChecked(config.get("history.enabled", True))
        separate_on = bool(config.get("audio.separate_lanes", False))
        self.separate_lanes_row.setChecked(separate_on)
        if separate_on:
            self.set_advanced_mixing_expanded(True)
        if resolved_proxy != "system" or bool(proxy_suffix.strip()):
            self.set_advanced_network_expanded(True)
        self.history_retention_days_spin.setValue(
            int_or(config.get("history.retention_days", 90), 90)
        )
        self.history_max_entries_spin.setValue(
            int_or(config.get("history.max_entries", 5000), 5000)
        )
        self.refresh_history_controls()

        theme_mode = normalize_theme_mode(config.get("appearance.theme_mode", "dark"))
        idx = self.theme_combo.findData(theme_mode)
        if idx < 0:
            idx = self.theme_combo.findData("system")
        self.theme_combo.blockSignals(True)
        self.theme_combo.setCurrentIndex(max(0, idx))
        self.theme_combo.blockSignals(False)

        set_combo_by_data(
            self.listen_bar_combo,
            normalize_listen_bar_placement(config.get("appearance.listen_bar_placement", "auto")),
        )
        self.listen_bar_autohide_row.setChecked(bool(config.get("appearance.listen_bar_autohide", True)))

        self.apply_input_source_radios(config.get("audio.input_source", INPUT_SOURCE_MICROPHONE))
        self.apply_trigger_mode_radios(config.get("audio.trigger_mode", TRIGGER_MODE_HOTKEY))

    def load_recognition_and_meeting(self, config: Config) -> None:
        from sayink.asr_correction import format_glossary_line

        set_combo_by_data(self.meeting_source_combo, audio_source(config, meeting=True))
        set_combo_by_data(self.meeting_model_combo, config.get("meeting.model_id", "") or "")
        set_combo_by_data(self.meeting_language_combo, config.get("stt.language", "auto"))
        self.meeting_start_card_row.setChecked(bool(config.get("meeting.show_start_card", True)))
        self.meeting_save_audio_row.setChecked(bool(config.get("meeting.save_audio", True)))
        from sayink.audio_recovery import normalize_meeting_audio_retention_days

        ret_days = normalize_meeting_audio_retention_days(config.get("meeting.audio_retention_days", 0))
        if self.meeting_audio_retention_combo.findData(ret_days) < 0:
            self.meeting_audio_retention_combo.addItem(f"{ret_days} 天后自动清理录音", ret_days)
        set_combo_by_data(self.meeting_audio_retention_combo, ret_days)

        glossary = config.get("stt.glossary", []) or []
        lines = (format_glossary_line(g) for g in glossary)
        text = "\n".join(line for line in lines if line)
        if self.meeting_glossary_edit.toPlainText() != text:
            blocker = QSignalBlocker(self.meeting_glossary_edit)
            self.meeting_glossary_edit.setPlainText(text)
            del blocker
        self.update_glossary_count()

    def update_glossary_count(self) -> None:
        from sayink.asr_correction import MAX_GLOSSARY_ENTRIES
        from sayink.speech_recognizer import MAX_HOTWORDS

        count = sum(bool(line.strip()) for line in self.meeting_glossary_edit.toPlainText().splitlines())
        self.glossary_count_label.setText(
            f"已填写 {count} 行 / 最多 {MAX_GLOSSARY_ENTRIES} 个词（前 {MAX_HOTWORDS} 个作为识别热词）"
        )
        self.glossary_clear_btn.setEnabled(count > 0)

    def parse_glossary_editor(self) -> tuple[list[dict], str]:
        from sayink.asr_correction import MAX_GLOSSARY_ENTRIES, parse_glossary_line_with_warnings
        from sayink.speech_recognizer import MAX_HOTWORD_CHARS

        terms: list[dict] = []
        seen: set[str] = set()
        skipped: list[str] = []
        for line_number, raw in enumerate(self.meeting_glossary_edit.toPlainText().splitlines(), 1):
            entry, warnings = parse_glossary_line_with_warnings(raw)
            if warnings:
                skipped.append(f"第 {line_number} 行：{'、'.join(warnings)}，相关内容未保存")
            if entry is None:
                continue
            term = entry["term"]
            if len(term) > MAX_HOTWORD_CHARS:
                skipped.append(f"「{term[:8]}…」超过 {MAX_HOTWORD_CHARS} 字，未写入")
                continue
            if term in seen:
                skipped.append(f"第 {line_number} 行：正确词重复，未保存")
                continue
            if len(terms) >= MAX_GLOSSARY_ENTRIES:
                skipped.append(f"超过 {MAX_GLOSSARY_ENTRIES} 个词，其余未保存")
                break
            seen.add(term)
            entry["term"] = term
            terms.append(entry)
        return terms, " ".join(skipped)


def build_general_page(_owner: object = None, *, parent: QWidget | None = None) -> GeneralSettingsPage:
    """Construct a typed ``GeneralSettingsPage`` without mutating external window state."""
    return GeneralSettingsPage(parent=parent)
