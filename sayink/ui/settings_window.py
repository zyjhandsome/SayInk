from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

import numpy as np
from PyQt6.QtCore import QSignalBlocker, QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from sayink.audio_devices import (
    INPUT_SOURCE_MICROPHONE,
    INPUT_SOURCE_MIXED,
    INPUT_SOURCE_SYSTEM,
    list_microphone_devices,
    list_system_capture_devices_for_settings,
    sanitize_system_device_index,
)
from sayink.audio_recorder import AudioRecorder
from sayink.config import (
    Config,
    DEFAULT_HOTKEY,
    OUTPUT_MODE_HISTORY,
    OUTPUT_MODE_PASTE,
    TRIGGER_MODE_HOTKEY,
    format_hotkey,
    is_reserved_hotkey,
)
from sayink.recognition_settings import ADVANCED_RECOGNITION_PATH
from sayink.runtime_status import RuntimeState, SegmentationStatus, coerce_runtime_status
from sayink.ui import settings_styles as _settings_styles
from sayink.ui.settings_pages import (
    AboutSettingsPage,
    GeneralSettingsPage,
    ModelSettingsPage,
    PolishSettingsPage,
)
from sayink.ui.settings_pages.general import (
    device_index as _device_index,
    int_or as _int_or,
    set_combo_by_data,
    without_scroll_jump,
)
from sayink.ui.native_dialog import native_file_dialog
from sayink.ui.theme import normalize_theme_mode

log = logging.getLogger("SayInk")

# Explicit legacy private-attribute delegation map preserving 100% compatibility
# for callers/tests inspecting ``win._*`` while keeping 0 dynamic injections in
# ``sayink/ui/settings_pages/*.py``.
_GENERAL_LEGACY_NAMES = (
    "_trigger_group",
    "_trigger_continuous_rb",
    "_trigger_hotkey_rb",
    "_hotkey_edit",
    "_hotkey_hint",
    "_hotkey_reset_btn",
    "_esc_stop_divider",
    "_esc_stop_row",
    "_audio_device_buttons",
    "_source_group",
    "_src_mic_rb",
    "_src_sys_rb",
    "_src_mixed_rb",
    "_mixed_audio_callout",
    "_mixed_audio_callout_wrap",
    "_output_mode_combo",
    "_output_mode_hint",
    "_enable_history_btn",
    "_enable_history_wrap",
    "_mic_test_btn",
    "_audio_device_summary",
    "_mic_reset_btn",
    "_mic_level_bar",
    "_mic_test_status",
    "_advanced_audio_btn",
    "_advanced_audio_panel",
    "_mic_device_combo",
    "_system_device_combo",
    "_theme_combo",
    "_theme_title_label",
    "_theme_desc_label",
    "_auto_start_row",
    "_sound_row",
    "_restore_clipboard_row",
    "_history_enabled_row",
    "_history_retention_days_spin",
    "_history_max_entries_spin",
    "_history_retention_divider",
    "_history_retention_row",
    "_history_max_entries_row",
    "_history_max_entries_divider",
    "_history_cleanup_hint",
    "_history_cleanup_hint_wrap",
    "_listen_bar_combo",
    "_llm_proxy_combo",
    "_llm_proxy_suffix_edit",
    "_listen_bar_autohide_row",
    "_meeting_save_audio_row",
    "_meeting_language_combo",
    "_meeting_glossary_edit",
    "_recognition_capability_label",
    "_recognition_capability_row",
    "_recognition_apply_label",
    "_advanced_recognition_btn",
    "_advanced_recognition_panel",
    "_vad_runtime_label",
    "_vad_download_status",
    "_vad_download_status_row",
    "_vad_download_btn",
    "_vad_download_row",
    "_speaker_runtime_label",
    "_meeting_source_combo",
    "_meeting_model_combo",
    "_meeting_defaults_hint",
    "_meeting_start_card_row",
    "_meeting_start_card_reset_btn",
    "_general_section_jumps",
    "_general_footer_note",
    "_general_tab_chain",
)

_MODEL_LEGACY_NAMES = (
    "_model_hero_host",
    "_model_hero_layout",
    "_model_hero_status",
    "_storage_summary_label",
    "_download_source_combo",
    "_cards_container",
    "_cards_layout",
    "_model_cards",
    "_model_cards_for_id",
    "_model_cards_downloaded",
)

_POLISH_LEGACY_NAMES = (
    "_llm_url_edit",
    "_llm_key_edit",
    "_llm_key_toggle",
    "_llm_model_edit",
    "_llm_test_btn",
    "_llm_test_status",
    "_llm_connection_section",
    "_llm_enable_row",
    "_llm_preview_divider",
    "_llm_preview_card",
    "_llm_prompt_container",
    "_prompt_reset_btn",
    "_llm_prompt_edit",
    "_minutes_model_edit",
    "_minutes_test_btn",
    "_minutes_test_status",
    "_minutes_template_combo",
    "_minutes_manage_btn",
    "_minutes_language_combo",
    "_minutes_auto_row",
    "_minutes_auto_reset_btn",
    "_llm_prompt_timer",
    "_llm_prompt_mode",
)

_ABOUT_LEGACY_NAMES = (
    "_about_info_group",
    "_about_info_lay",
    "_about_version_label",
    "_about_update_status",
    "_about_update_checked_at",
    "_about_update_btn",
    "_about_auto_update_row",
    "_about_runtime_wrap",
    "_about_runtime_lay",
    "_about_summary_rows",
    "_about_paths_toggle",
    "_about_paths_wrap",
    "_about_paths_lay",
)

_LEGACY_PAGE_ATTRS: dict[str, tuple[str, str]] = {
    **{name: ("general_page", name[1:]) for name in _GENERAL_LEGACY_NAMES},
    **{name: ("model_page", name[1:]) for name in _MODEL_LEGACY_NAMES},
    **{name: ("polish_page", name[1:]) for name in _POLISH_LEGACY_NAMES},
    **{name: ("about_page", name[1:]) for name in _ABOUT_LEGACY_NAMES},
}


def _host_surface(selector: str) -> str:
    """Opaque page color for a settings host. Transparent hosts show the desktop."""
    from sayink.ui import design_tokens as tok

    return f"{selector} {{ background: {tok.BG}; }}"


from sayink.llm.endpoint import (
    confirm_llm_remote_host as confirm_llm_remote_host,
    llm_remote_host_needing_confirmation as llm_remote_host_needing_confirmation,
)


_ACTIVE_SETTINGS_WORKERS: set[QThread] = set()


def _track_settings_worker(worker: QThread) -> None:
    """Keep background QThreads unparented from SettingsWindow so closing never triggers qFatal."""
    _ACTIVE_SETTINGS_WORKERS.add(worker)

    def _release(w: QThread = worker) -> None:
        _ACTIVE_SETTINGS_WORKERS.discard(w)
        w.deleteLater()

    worker.finished.connect(_release)


class _ModelDirMoveWorker(QThread):
    """Background worker moving model folders off the UI thread."""

    finished_move = pyqtSignal(object, int, list, list)

    def __init__(self, items: list[Path], dest_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items = list(items)
        self._dest_dir = dest_dir

    def run(self) -> None:
        moved = 0
        skipped_existing: list[str] = []
        failed: list[str] = []
        for item in self._items:
            target = self._dest_dir / item.name
            if target.exists():
                skipped_existing.append(item.name)
                continue
            try:
                shutil.move(str(item), str(target))
                moved += 1
            except OSError as exc:
                log.warning("模型目录迁移失败 %s: %s", item.name, exc)
                failed.append(item.name)
        self.finished_move.emit(self._dest_dir, moved, skipped_existing, failed)


class SettingsWindow(QWidget):
    hotkey_updated = pyqtSignal(str)
    extra_hotkeys_updated = pyqtSignal()
    settings_changed = pyqtSignal()
    audio_options_changed = pyqtSignal()
    audio_recovery_requested = pyqtSignal()
    meeting_audio_cleared = pyqtSignal()
    auto_start_changed = pyqtSignal(bool)
    sound_enabled_changed = pyqtSignal(bool)
    restore_clipboard_changed = pyqtSignal(bool)
    models_changed = pyqtSignal()
    download_completed_notice = pyqtSignal(str)
    recognition_changed = pyqtSignal()
    theme_changed = pyqtSignal(str)
    listen_bar_prefs_changed = pyqtSignal()
    hotkey_capture_started = pyqtSignal()
    hotkey_capture_ended = pyqtSignal()
    update_check_requested = pyqtSignal()
    update_install_requested = pyqtSignal()
    runtime_status_changed = pyqtSignal(object)  # RuntimeStatus
    navigation_requested = pyqtSignal(str)
    usage_hint_changed = pyqtSignal()
    data_restored = pyqtSignal()
    finished = pyqtSignal(int)

    # Strongly-typed subpage references
    general_page: GeneralSettingsPage
    model_page: ModelSettingsPage
    polish_page: PolishSettingsPage
    about_page: AboutSettingsPage

    def __init__(
        self,
        config: Config,
        parent: QWidget | None = None,
        pending_segment_count=None,
        *,
        defer_heavy_pages: bool = False,
    ):
        super().__init__(parent)
        self._config = config
        self._pending_segment_count = pending_segment_count
        self._heavy_pages_deferred = bool(defer_heavy_pages)
        self._recording_busy = None
        self._meeting_restore_busy = None
        self._hotkey_diagnostics_provider = None
        self._capture_active_checker = None
        self._preserves_pending_checker = None
        self._preserving_change_in_flight = False
        self._deferred_trigger_mode_hint = False
        self._deferred_output_mode_hint = False
        self._history_store = None
        self._history_limits_dirty = False
        self._dl_workers: dict[str, object] = {}
        self._download_threads: list[QThread] = []
        self._move_workers: list[QThread] = []
        self._test_workers: list[QThread] = []
        self._llm_test_worker: QThread | None = None
        self._minutes_test_worker: QThread | None = None
        self._llm_test_stamp: tuple | None = None
        self._llm_url_error = ""
        self._mic_test_recorder_instance: AudioRecorder | None = None
        self._mic_probe_active = False
        self._mic_probe_max = 0.0
        self._mic_probe_mic_max = 0.0
        self._mic_probe_sys_max = 0.0
        self._mic_probe_warning = ""
        self._last_audio_test_config: tuple[str, int, int] | None = None
        self._mic_probe_timer = QTimer(self)
        self._mic_probe_timer.setSingleShot(True)
        self._mic_probe_timer.timeout.connect(self._finish_mic_probe)
        self._loading = False
        self._runtime_status = coerce_runtime_status(RuntimeState.LOADING)
        self._segmentation_status: SegmentationStatus | None = None
        self._recognition_pending = False
        self._meeting_glossary_dirty = False
        self._glossary_skip_note = ""
        self._speaker_runtime_text = "尚未获取说话人区分运行状态"
        self._setup_window()
        self._setup_ui()
        self._connect_page_signals()
        self._load_settings(heavy=not self._heavy_pages_deferred)
        self.reapply_theme()

    def __getattr__(self, name: str):
        target = _LEGACY_PAGE_ATTRS.get(name)
        if target is not None:
            page = self.__dict__.get(target[0])
            if page is not None:
                return getattr(page, target[1])
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __setattr__(self, name: str, value: object) -> None:
        target = _LEGACY_PAGE_ATTRS.get(name)
        if target is not None:
            page = self.__dict__.get(target[0])
            if page is not None:
                setattr(page, target[1], value)
                return
        super().__setattr__(name, value)

    def _setup_window(self) -> None:
        self.setWindowTitle("设置")
        self.setStyleSheet(_settings_styles.WINDOW_CSS)

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        content_wrap = QWidget()
        self._content_wrap = content_wrap
        content_wrap.setObjectName("settingsContent")
        content_wrap.setStyleSheet(_host_surface("QWidget#settingsContent"))
        content_lay = QVBoxLayout(content_wrap)
        content_lay.setContentsMargins(0, 0, 0, 0)
        content_lay.setSpacing(0)

        pages_host = QWidget()
        self._pages_host = pages_host
        pages_host.setObjectName("settingsPagesHost")
        pages_host.setStyleSheet(_host_surface("QWidget#settingsPagesHost"))
        pages_lay = QHBoxLayout(pages_host)
        pages_lay.setContentsMargins(6, 8, 6, 20)
        pages_lay.setSpacing(0)

        self._pages = QStackedWidget()
        self._pages.setObjectName("settingsPages")
        self._pages.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._pages.setStyleSheet(_host_surface("QStackedWidget#settingsPages"))

        self.general_page = GeneralSettingsPage()
        self.model_page = ModelSettingsPage()
        self.polish_page = PolishSettingsPage(self._config)
        self.about_page = AboutSettingsPage(self._config)

        self._pages.addWidget(self.general_page)
        self._pages.addWidget(self.model_page)
        self._pages.addWidget(self.polish_page)
        self._pages.addWidget(self.about_page)
        pages_lay.addWidget(self._pages, 1)
        content_lay.addWidget(pages_host, 1)
        root.addWidget(content_wrap, 1)

    def _connect_page_signals(self) -> None:
        gp = self.general_page
        gp.trigger_mode_toggled.connect(self._on_trigger_mode_radio_toggled)
        gp.hotkey_capture_started.connect(self.hotkey_capture_started.emit)
        gp.hotkey_capture_ended.connect(self.hotkey_capture_ended.emit)
        gp.hotkey_changed.connect(self._apply_hotkey_setting)
        gp.hotkey_reset_requested.connect(self._restore_default_hotkey)
        gp.paste_last_hotkey_changed.connect(
            lambda hk: self._apply_optional_hotkey("audio.paste_last_hotkey", hk, gp.paste_last_hotkey_edit)
        )
        gp.rewrite_hotkey_changed.connect(
            lambda hk: self._apply_optional_hotkey("audio.rewrite_hotkey", hk, gp.rewrite_hotkey_edit)
        )
        gp.esc_stop_toggled.connect(self._on_esc_stop_toggled)
        gp.input_source_toggled.connect(self._on_input_source_radio_toggled)
        gp.output_mode_changed.connect(self._on_output_mode_changed)
        gp.mic_probe_requested.connect(self._run_mic_probe)
        gp.audio_devices_reset_requested.connect(self._reset_audio_devices_to_auto)
        gp.advanced_audio_toggled.connect(self._toggle_advanced_audio)
        gp.audio_device_changed.connect(self._on_audio_device_changed)
        gp.audio_devices_refresh_requested.connect(self._refresh_audio_device_lists)
        gp.recognition_setting_changed.connect(self._on_recognition_setting_changed)
        gp.glossary_text_changed.connect(self._on_meeting_glossary_changed)
        gp.glossary_editing_finished.connect(self._flush_meeting_glossary)
        gp.glossary_clear_requested.connect(self._clear_meeting_glossary)
        gp.vad_download_requested.connect(self._download_shared_vad)
        gp.meeting_setting_changed.connect(self._on_meeting_setting_changed)
        gp.meeting_audio_retention_changed.connect(self._on_meeting_audio_retention_changed)
        gp.meeting_start_card_reset_requested.connect(self._restore_default_meeting_start_card)
        gp.audio_recovery_requested.connect(self.audio_recovery_requested.emit)
        gp.clear_meeting_audio_requested.connect(self._on_clear_meeting_audio_requested)
        gp.llm_proxy_changed.connect(self._on_llm_proxy_changed)
        gp.llm_proxy_suffix_changed.connect(self._on_llm_proxy_suffix_changed)
        gp.theme_mode_changed.connect(self._on_theme_mode_changed)
        gp.listen_bar_placement_changed.connect(self._on_listen_bar_placement_changed)
        gp.listen_bar_autohide_toggled.connect(self._on_listen_bar_autohide_toggled)
        gp.auto_start_toggled.connect(self._on_auto_start_toggled)
        gp.sound_toggled.connect(self._on_sound_toggled)
        gp.restore_clipboard_toggled.connect(self._on_restore_clipboard_toggled)
        gp.history_enabled_toggled.connect(self._on_history_enabled_toggled)
        gp.history_limits_changed.connect(self._on_history_limits_changed)
        gp.history_limits_editing_finished.connect(self._commit_pending_history_limits)

        mp = self.model_page
        mp.change_model_dir_requested.connect(self._change_model_dir)
        mp.download_source_changed.connect(self._on_download_source_changed)
        mp.card_action_requested.connect(self._on_card_action)

        pp = self.polish_page
        pp.llm_enable_toggled.connect(self._on_llm_enable_toggled)
        pp.llm_mode_changed.connect(self._on_llm_mode_changed)
        pp.llm_fields_edited.connect(self._flush_llm_fields)
        pp.llm_url_editing_finished.connect(self._on_llm_url_editing_finished)
        pp.app_presets_edited.connect(self._flush_app_presets)
        pp.prompt_reset_requested.connect(self._reset_prompt)
        pp.llm_test_requested.connect(self._test_llm)
        pp.proxy_settings_requested.connect(self._open_proxy_settings)
        pp.secret_retry_migration_requested.connect(self._retry_secret_migration)
        pp.secret_clear_legacy_requested.connect(self._clear_legacy_plaintext_key)
        pp.minutes_fields_edited.connect(self._flush_minutes_fields)
        pp.minutes_test_requested.connect(self._test_minutes_model)
        pp.minutes_auto_toggled.connect(self._on_minutes_auto_toggled)
        pp.minutes_send_notes_toggled.connect(self._on_minutes_send_notes_toggled)
        pp.minutes_auto_reset_requested.connect(self._restore_default_auto_minutes)
        pp.manage_templates_requested.connect(self._manage_minutes_templates)

        ap = self.about_page
        ap.update_check_requested.connect(self.update_check_requested.emit)
        ap.update_install_requested.connect(self.update_install_requested.emit)
        ap.auto_update_toggled.connect(self._on_about_auto_update_toggled)
        ap.setting_navigation_requested.connect(self._open_about_setting)
        ap.diagnostics_export_requested.connect(self._export_diagnostics_bundle)
        ap.backup_export_requested.connect(self._export_data_backup)
        ap.backup_restore_requested.connect(self._restore_data_backup)

    def reapply_theme(self) -> None:
        """Refresh dialog chrome after design tokens were activated."""
        from sayink.ui import design_tokens as tok
        from sayink.ui.settings_components import (
            _set_css,
            reapply_subtree as _reapply_subtree,
        )

        _set_css(self, _settings_styles.WINDOW_CSS)
        if isinstance(self, SettingsWindow):
            _set_css(self._content_wrap, _host_surface("QWidget#settingsContent"))
            _set_css(self._pages_host, _host_surface("QWidget#settingsPagesHost"))
            _set_css(self._pages, _host_surface("QStackedWidget#settingsPages"))
        _reapply_subtree(self)
        if isinstance(self, SettingsWindow):
            self.general_page.apply_theme()
            self.model_page.apply_theme()
            self.polish_page.apply_theme()
            self.about_page.apply_theme()
            self._paint_model_hero_status()
        else:
            self._paint_model_hero_status()
            _set_css(
                self._mic_level_bar,
                f"QProgressBar {{ border: none; background: {tok.SURFACE_PEARL}; border-radius: 3px; }}"
                f"QProgressBar::chunk {{ background: {tok.ACCENT}; border-radius: 3px; }}",
            )
        self._refresh_recognition_feedback()
        self._refresh_output_controls()
        self._refresh_meeting_defaults()

    def show_page(self, index: int) -> None:
        self._flush_meeting_glossary()
        self._commit_pending_history_limits()
        if self._pages.currentIndex() == 2 and index != 2:
            self._flush_llm_fields()
            self._flush_minutes_fields()
        self._pages.setCurrentIndex(index)
        if index == 1 and not self.model_page.cards_match_config(self._config):
            self._rebuild_model_cards()
        if index == 2:
            self.polish_page.sync_proxy_summary(self._config)
            self.polish_page.refresh_templates(self._config)
        if index == 3:
            self._refresh_about_info()
            self.about_page.refresh_update_check_time(self._config)

    def _open_proxy_settings(self) -> None:
        self.show_page(0)
        self.navigation_requested.emit("general")
        self.general_page.reveal_proxy_settings()

    def _export_diagnostics_bundle(self) -> None:
        from pathlib import Path

        from sayink.diagnostics_export import export_diagnostics_bundle, suggest_diagnostics_filename
        from sayink.ui.history_export import export_save_path

        default_path = export_save_path(suggest_diagnostics_filename())
        with native_file_dialog(self):
            chosen, _selected_filter = QFileDialog.getSaveFileName(
                self,
                "导出脱敏诊断包",
                default_path,
                "诊断压缩包 (*.zip);;所有文件 (*)",
            )
        if not chosen:
            return
        target = Path(chosen)
        if not target.suffix:
            target = target.with_suffix(".zip")
        try:
            hk_diag = (
                self._hotkey_diagnostics_provider()
                if callable(self._hotkey_diagnostics_provider)
                else None
            )
            result = export_diagnostics_bundle(
                target,
                config=self._config,
                hotkey_diagnostics=hk_diag if isinstance(hk_diag, dict) else None,
            )
        except OSError as exc:
            log.warning("导出脱敏诊断包失败: %s", exc)
            self.about_page.set_diagnostics_status("导出失败，请检查目标目录权限后重试", error=True)
            return
        log.info("已导出脱敏诊断包: %s (%d files)", result.path.name, len(result.included_files))
        self.about_page.set_diagnostics_status(f"已导出：{result.path.name}")

    def set_restore_busy_checker(self, checker) -> None:
        self._meeting_restore_busy = checker

    def _restore_blocked(self) -> bool:
        for checker in (self._capture_active_checker, self._recording_busy, self._meeting_restore_busy):
            if callable(checker):
                try:
                    if bool(checker()):
                        return True
                except Exception:
                    log.exception("无法确认是否有任务正在运行，已取消恢复")
                    return True
        return False

    def _export_data_backup(self) -> None:
        from pathlib import Path

        from sayink.data_backup import DataBackupError, export_data_backup, suggest_backup_filename
        from sayink.ui.history_export import export_save_path

        self._flush_meeting_glossary()
        self._commit_pending_history_limits()
        self._flush_llm_fields()
        self._flush_minutes_fields()

        default_path = export_save_path(suggest_backup_filename())
        with native_file_dialog(self):
            chosen, _selected_filter = QFileDialog.getSaveFileName(
                self,
                "导出本机数据备份",
                default_path,
                "SayInk 备份包 (*.zip);;所有文件 (*)",
            )
        if not chosen:
            return
        target = Path(chosen)
        if not target.suffix:
            target = target.with_suffix(".zip")
        try:
            result = export_data_backup(
                target,
                config=self._config,
                history_store=self._history_store,
            )
        except (DataBackupError, OSError) as exc:
            log.warning("导出本机数据备份失败: %s", exc)
            msg = str(exc) if isinstance(exc, DataBackupError) else "导出失败，请检查目标目录权限或磁盘空间后重试。"
            self.about_page.set_backup_status(msg, error=True)
            return
        log.info(
            "已导出本机数据备份: %s (sessions=%d, meetings=%d)",
            result.path.name,
            result.history_sessions,
            result.meetings_count,
        )
        self.about_page.set_backup_status(
            f"已导出：{result.path.name}（转写 {result.history_sessions} 条、会议 {result.meetings_count} 场、词汇 {result.glossary_entries} 项）"
        )

    def _restore_data_backup(self) -> None:
        from pathlib import Path

        from sayink.data_backup import DataBackupError, restore_data_backup
        from sayink.ui.history_export import export_save_path

        if self._restore_blocked():
            self.about_page.set_backup_status("录音、转写、导入或生成任务尚未结束，或有未保存的会议数据。请处理后再恢复。", error=True)
            return

        start_dir = str(Path(export_save_path("backup.zip")).parent)
        with native_file_dialog(self):
            chosen, _selected_filter = QFileDialog.getOpenFileName(
                self,
                "选择要恢复的本机备份包",
                start_dir,
                "SayInk 备份包 (*.zip);;所有文件 (*)",
            )
        if not chosen:
            return
        if not self._confirm(
            "从备份恢复本机数据",
            "恢复将替换当前的转写历史、会议记录与常规配置，并清空生成队列。保留本机的 AI 服务、密钥和外发授权，不续跑备份中的任务。确定继续吗？",
            accept="确认恢复",
            destructive=True,
        ):
            return
        if self._restore_blocked():
            self.about_page.set_backup_status("存在正在运行的任务或未保存的会议数据，请处理后再恢复。", error=True)
            return
        try:
            result = restore_data_backup(
                Path(chosen),
                config=self._config,
                history_store=self._history_store,
            )
        except (DataBackupError, OSError) as exc:
            log.warning("恢复本机数据备份失败: %s", exc)
            msg = str(exc) if isinstance(exc, DataBackupError) else f"恢复失败：{exc}"
            self.about_page.set_backup_status(msg, error=True)
            return
        self.reload_settings(refresh_devices=False, heavy=not self._heavy_pages_deferred)
        self._refresh_about_info()
        self.about_page.set_backup_status(
            f"恢复完成：转写 {result.history_sessions} 条、会议 {result.meetings_count} 场、词汇 {result.glossary_entries} 项。"
        )
        self.settings_changed.emit()
        self.recognition_changed.emit()
        self.usage_hint_changed.emit()
        self.data_restored.emit()

    def _open_about_setting(self, page: str, focus: str = "") -> None:
        self.show_page({"general": 0, "engine": 1, "polish": 2}[page])
        self.navigation_requested.emit(page)
        if focus == "hotkey":
            from PyQt6 import sip

            edit = self.general_page.hotkey_edit
            self.general_page.ensureWidgetVisible(edit)
            edit.setFocus(Qt.FocusReason.TabFocusReason)
            QTimer.singleShot(0, lambda e=edit: None if sip.isdeleted(e) else e.begin_capture())
        elif focus == "source":
            target_widget = self.general_page.src_mic_rb
            self.general_page.ensureWidgetVisible(target_widget)
            target_widget.setFocus(Qt.FocusReason.TabFocusReason)
        elif focus == "mode":
            target_widget = self.general_page.trigger_hotkey_rb
            self.general_page.ensureWidgetVisible(target_widget)
            target_widget.setFocus(Qt.FocusReason.TabFocusReason)
        elif focus == "output":
            target_widget = self.general_page.output_mode_combo
            self.general_page.ensureWidgetVisible(target_widget)
            target_widget.setFocus(Qt.FocusReason.TabFocusReason)
        elif focus == "polish":
            self.polish_page.ensureWidgetVisible(self.polish_page.llm_enable_row)
            self.polish_page.llm_enable_row.setFocus(Qt.FocusReason.TabFocusReason)

    def hideEvent(self, event) -> None:
        self._flush_meeting_glossary()
        super().hideEvent(event)
        if self.parent() is None:
            self.finished.emit(0)

    # ── Runtime & Recognition Status ───────────────────────

    def set_runtime_status(
        self,
        state_or_label: RuntimeState | str,
        label: str | None = None,
    ) -> None:
        self._runtime_status = coerce_runtime_status(state_or_label, label)
        self._paint_model_hero_status()
        self.runtime_status_changed.emit(self._runtime_status)

    def _paint_model_hero_status(self) -> None:
        self.model_page.paint_hero_status(
            self._runtime_status,
            recognition_pending=self._recognition_pending,
        )

    def set_recognition_runtime_status(
        self,
        status: SegmentationStatus,
        *,
        speaker_status: str,
        pending: bool = False,
    ) -> None:
        self._segmentation_status = status
        self._speaker_runtime_text = speaker_status
        self._recognition_pending = pending
        self._paint_model_hero_status()
        self._refresh_recognition_feedback()

    def _refresh_recognition_feedback(self) -> None:
        from sayink.speech_recognizer import AUX_MODEL_SILERO_VAD

        self.general_page.refresh_recognition_feedback(
            self._config,
            segmentation_status=self._segmentation_status,
            speaker_runtime_text=self._speaker_runtime_text,
            recognition_pending=self._recognition_pending,
            glossary_skip_note=self._glossary_skip_note,
            vad_downloading=AUX_MODEL_SILERO_VAD in self._dl_workers,
            save_failed=getattr(self._config, "last_save_failed", False) is True,
        )

    # ── Engine / Model Management ──────────────────────────

    def _download_shared_vad(self) -> None:
        from sayink.speech_recognizer import AUX_MODEL_SILERO_VAD

        self._start_download(AUX_MODEL_SILERO_VAD, show_error=True)

    def _on_shared_download_progress(self, model_id: str, pct: int) -> None:
        from sayink.speech_recognizer import AUX_MODEL_SILERO_VAD

        if model_id == AUX_MODEL_SILERO_VAD:
            self.general_page.update_vad_download_progress(pct)

    def _refresh_dir_label(self) -> None:
        self.model_page.refresh_storage_summary(self._config)

    def _change_model_dir(self) -> None:
        if any(w.isRunning() for w in self._move_workers):
            return
        cur = str(self._config.models_dir)
        with native_file_dialog(self):
            d = QFileDialog.getExistingDirectory(self, "选择模型存储目录", cur)
        if not d:
            return
        new_p = Path(d)
        old_p = self._config.models_dir
        if new_p == old_p:
            return
        from sayink.speech_recognizer import is_dir_writable, model_dir_names

        if not is_dir_writable(new_p):
            self.model_page.show_notice(f"没有写入权限或无法创建目录：{new_p}", "error")
            return
        movable = [old_p / name for name in model_dir_names() if (old_p / name).is_dir()]
        if movable:
            box = QMessageBox(self)
            box.setWindowTitle("迁移已下载的模型")
            box.setIcon(QMessageBox.Icon.Question)
            box.setText(f"要把 {len(movable)} 个已下载的模型文件夹移动到新目录吗？")
            box.setInformativeText("只移动 SayInk 自己的模型文件夹，原目录中的其他内容不会被改动。选择「不移动」则需要重新下载。")
            move_btn = box.addButton("移动", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("不移动", QMessageBox.ButtonRole.DestructiveRole)
            cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            from sayink.ui.prompts import retire_modal_dialog

            box.setDefaultButton(move_btn)
            try:
                box.exec()
                clicked = box.clickedButton()
            finally:
                retire_modal_dialog(box)
            if clicked == cancel_btn:
                return
            if clicked != move_btn:
                movable = []
        if not movable:
            self._finalize_model_dir_change(new_p, 0, [], [])
            return
        self.model_page.change_dir_btn.setEnabled(False)
        self.model_page.show_notice(f"正在后台迁移 {len(movable)} 个模型文件夹，请稍候…", "busy")
        import weakref
        from PyQt6 import sip

        worker = _ModelDirMoveWorker(movable, new_p, None)
        self._move_workers.append(worker)
        _track_settings_worker(worker)
        self_ref = weakref.ref(self)

        def _deliver_move(dest, moved_cnt, skipped_list, failed_list) -> None:
            win = self_ref()
            if win is None or sip.isdeleted(win):
                return
            win._on_model_dir_move_done(dest, moved_cnt, skipped_list, failed_list)

        def _reap(w: QThread = worker) -> None:
            win = self_ref()
            if win is not None and not sip.isdeleted(win):
                win._reap_move_worker(w)

        worker.finished_move.connect(_deliver_move)
        worker.finished.connect(_reap)
        worker.start()

    def _reap_move_worker(self, worker: QThread) -> None:
        if worker.isRunning():
            return
        if worker in self._move_workers:
            self._move_workers.remove(worker)

    def _on_model_dir_move_done(
        self,
        new_p: object,
        moved: int,
        skipped_existing: list[str],
        failed: list[str],
    ) -> None:
        self.model_page.change_dir_btn.setEnabled(True)
        self._finalize_model_dir_change(Path(str(new_p)), moved, skipped_existing, failed)

    def _finalize_model_dir_change(
        self,
        new_p: Path,
        moved: int,
        skipped_existing: list[str],
        failed: list[str],
    ) -> None:
        from sayink.speech_recognizer import set_models_dir

        self._config.set("stt.models_dir", str(new_p))
        set_models_dir(new_p)
        self._refresh_dir_label()
        self._rebuild_model_cards()
        self.models_changed.emit()
        parts: list[str] = []
        if moved > 0:
            parts.append(f"已将 {moved} 个模型迁移到新目录。")
        elif not skipped_existing and not failed:
            parts.append(f"模型存储目录已切换为 {new_p}。")
        if skipped_existing:
            parts.append(
                f"目标目录已存在同名文件夹未覆盖（原目录副本保留）：{'、'.join(skipped_existing)}。"
            )
        if failed:
            parts.append(f"以下模型未能迁移，请手动复制后重试：{'、'.join(failed)}。")
        tone = "error" if failed else ("warn" if skipped_existing else "ok")
        self.model_page.show_notice(" ".join(parts), tone)

    def _refresh_active_model_hero(self) -> None:
        self._refresh_meeting_defaults()
        self.model_page.refresh_active_hero(
            self._config,
            self._runtime_status,
            recognition_pending=self._recognition_pending,
        )

    def _rebuild_model_cards(self) -> None:
        self._refresh_meeting_defaults()
        self.model_page.rebuild_cards(
            self._config,
            self._runtime_status,
            recognition_pending=self._recognition_pending,
        )
        migration_notice = str(getattr(self._config, "retired_model_migration_notice", "") or "").strip()
        if migration_notice and not self.model_page.model_notice_label.isVisible():
            self.model_page.show_notice(migration_notice, "warn")

    def _on_card_action(self, model_id: str, action: str) -> None:
        if action == "select":
            self._config.set("stt.model_id", model_id)
            self._rebuild_model_cards()
            self._refresh_about_info()
            self.models_changed.emit()
        elif action == "download":
            self._start_download(model_id)
        elif action == "cancel":
            worker = self._dl_workers.get(model_id)
            if worker is not None:
                worker.cancel()
        elif action == "delete":
            self._delete_model(model_id)

    def _start_download(self, model_id: str, *, show_error: bool = False) -> None:
        if model_id in self._dl_workers:
            return
        from PyQt6 import sip

        from sayink.speech_recognizer import ModelDownloadWorker

        worker = ModelDownloadWorker(
            model_id,
            source=self._config.get("stt.download_source", "auto"),
        )
        self._dl_workers[model_id] = worker
        if isinstance(worker, QThread):
            self._download_threads.append(worker)
            worker.finished.connect(
                lambda w=worker: None if sip.isdeleted(self) else self._reap_download_thread(w)
            )
        self._on_shared_download_progress(model_id, 0)
        self.model_page.update_download_progress(model_id, 0)
        worker.progress.connect(
            lambda pct, mid=model_id: None if sip.isdeleted(self) else self.model_page.update_download_progress(mid, pct)
        )
        worker.progress.connect(
            lambda pct, mid=model_id: None if sip.isdeleted(self) else self._on_shared_download_progress(mid, pct)
        )
        worker.finished_ok.connect(
            lambda mid: None if sip.isdeleted(self) else self._on_dl_done(mid)
        )
        worker.error.connect(
            lambda msg: None
            if sip.isdeleted(self)
            else self._on_dl_error(
                msg, self.model_page.model_cards.get(model_id), model_id, show_error=show_error,
            )
        )
        worker.start()

    def _reap_download_thread(self, worker) -> None:
        if worker.isRunning():
            return
        if worker in self._download_threads:
            self._download_threads.remove(worker)
        for model_id, active in list(self._dl_workers.items()):
            if active is worker:
                self._dl_workers.pop(model_id, None)

    def _on_dl_done(self, model_id: str) -> None:
        worker = self._dl_workers.pop(model_id, None)
        if worker is not None and getattr(worker, "_cancelled", False) is True:
            return
        from sayink.speech_recognizer import (
            AUX_MODEL_SILERO_VAD,
            delete_retired_model_downloads,
            get_downloaded_models,
            get_model_info,
            is_aux_model,
        )

        downloaded = get_downloaded_models()
        if len(downloaded) == 1 and downloaded[0] == model_id:
            self._config.set("stt.model_id", model_id)
        if downloaded and not is_aux_model(model_id) and getattr(self._config, "retired_model_cleanup_deferred", False):
            custom_dir = str(self._config.get("stt.models_dir", "") or "").strip()
            extra_roots = [Path(custom_dir)] if custom_dir else []
            delete_retired_model_downloads(extra_roots)
            self._config.retired_model_cleanup_deferred = False
            self._config.retired_model_migration_notice = ""
        self._rebuild_model_cards()
        self.models_changed.emit()
        self._refresh_recognition_feedback()
        info = get_model_info(model_id)
        name = info["name"] if info else model_id
        if model_id == AUX_MODEL_SILERO_VAD:
            text = (
                f"{name} 文件已通过校验。正在录音或处理语音时，待本场结束后加载。"
                f"可在 {ADVANCED_RECOGNITION_PATH} 查看加载结果。"
            )
        elif is_aux_model(model_id):
            text = (
                f"{name} 已下载。将按当前模式与音源自动启用；正在录音或处理语音时，"
                f"待本场结束后生效。可在 {ADVANCED_RECOGNITION_PATH} 查看实际加载状态。"
            )
        elif self._config.get("stt.model_id", "") == model_id:
            if self._recognition_pending:
                text = f"{name} 已下载，待本场结束且已录语音处理完成后载入。可在通用 → 识别查看生效状态。"
            else:
                text = f"{name} 已下载，正在载入内存（约需数十秒）。载入完成前请勿开始录音。"
        else:
            text = f"{name} 已下载。当前仍使用原来的模型；点击该模型卡片上的「使用此模型」即可切换。"
        self.model_page.show_notice(text, "ok")
        if model_id == AUX_MODEL_SILERO_VAD:
            self.general_page.vad_download_status.setText(text)
            self.general_page.vad_download_status_row.show()
        self.download_completed_notice.emit(text)

    def _on_dl_error(self, msg: str, card, model_id: str = "", *, show_error: bool = False) -> None:
        worker = self._dl_workers.pop(model_id or (card._model_id if card else ""), None)
        cancelled = worker is not None and getattr(worker, "_cancelled", False) is True
        if card:
            if cancelled:
                card.set_download_cancelled()
            else:
                card.set_download_error(msg)
        self._refresh_recognition_feedback()
        if not cancelled and (show_error or card is None):
            from sayink.speech_recognizer import AUX_MODEL_SILERO_VAD

            if model_id == AUX_MODEL_SILERO_VAD:
                self.general_page.vad_download_status.setText(f"下载失败：{msg}")
                self.general_page.vad_download_status_row.show()
            self.model_page.show_notice(f"下载失败：{msg}", "error")

    def _delete_model(self, model_id: str) -> None:
        from sayink.speech_recognizer import delete_model, get_downloaded_models, get_model_info, is_aux_model

        info = get_model_info(model_id)
        name = info["name"] if info else model_id
        impact = ""
        if is_aux_model(model_id):
            impact = "\n删除后相关识别增强会自动降级；可稍后重新下载。"
        if not self._confirm(
            "删除模型",
            f"确定删除「{name}」吗？删除后需重新下载。{impact}",
            accept="删除",
            destructive=True,
        ):
            return
        active_id = "" if is_aux_model(model_id) else self._config.get("stt.model_id", "")
        if not delete_model(model_id):
            QMessageBox.warning(
                self,
                "删除模型",
                f"未能删除「{name}」。它可能是安装包自带的模型、正被占用，"
                "或所在目录没有写入权限。",
            )
            self._rebuild_model_cards()
            return
        if active_id == model_id:
            remaining = get_downloaded_models()
            self._config.set("stt.model_id", remaining[0] if remaining else "")
        self._rebuild_model_cards()
        self.models_changed.emit()

    # ── Polish / AI Service ────────────────────────────────

    def _ensure_llm_remote_consent(self) -> bool:
        raw_url = (
            self.polish_page.llm_url_edit.text().strip()
            or str(self._config.get("llm.api_url", "") or "").strip()
        )
        host = llm_remote_host_needing_confirmation(self._config, api_url_override=raw_url)
        if not host:
            return True
        if not self._confirm(
            "启用远程文字润色",
            f"开启后，口述转写文本、自定义词汇，以及同窗口近期上下文会自动发送到 {host} "
            "进行润色或纠错（不发送音频；绑定为「直出原文」的应用不会发送，也不会进入上下文）。\n"
            "确认后本机记住该地址，之后不再询问。",
            accept="确认并开启",
        ):
            self._loading = True
            try:
                self.polish_page.llm_enable_row.setChecked(False)
                self.polish_page.set_prompt_section_visible(False)
            finally:
                self._loading = False
            self._config.set("llm.enabled", False)
            self._update_llm_configuration_status()
            return False
        confirm_llm_remote_host(self._config, host)
        save_immediate = getattr(self._config, "save_immediate", None)
        if callable(save_immediate):
            save_immediate()
        return True

    def _on_llm_enable_toggled(self, enabled: bool) -> None:
        self.polish_page.set_prompt_section_visible(enabled)
        if self._loading:
            return
        if enabled and not self._ensure_llm_remote_consent():
            return
        self._config.set("llm.enabled", enabled)
        self._flush_llm_fields()

    def _on_llm_url_editing_finished(self) -> None:
        if self._loading or not self.isVisible() or self._llm_url_error:
            return
        if self.polish_page.llm_enable_row.isChecked():
            self._ensure_llm_remote_consent()
        if self._config.get("meeting.auto_generate", False) and not self._confirm_minutes_remote_host():
            self.polish_page.minutes_auto_row.setChecked(False)

    def _llm_missing_fields(self) -> list[str]:
        return self.polish_page.missing_fields()

    def _set_llm_status(self, label: QLabel, text: str, tone: str) -> None:
        raw_suffixes = self.general_page.llm_proxy_suffix_edit.text()
        self.polish_page.set_status(label, text, tone, proxy_suffix_raw=raw_suffixes)

    def _retry_secret_migration(self) -> None:
        self._flush_llm_fields()
        retry_fn = getattr(self._config, "retry_secret_migration", None)
        ok = bool(retry_fn()) if callable(retry_fn) else False
        self._update_llm_configuration_status()
        if ok:
            self._set_llm_status(
                self.polish_page.llm_test_status,
                "已将 API 密钥存入 Windows 凭据管理器，并已清理配置文件中的明文。",
                "ok",
            )

    def _clear_legacy_plaintext_key(self) -> None:
        clear_fn = getattr(self._config, "clear_legacy_plaintext_key", None)
        ok = bool(clear_fn()) if callable(clear_fn) else False
        self._update_llm_configuration_status()
        if ok and not getattr(self._config, "secret_persist_failed", False):
            self._set_llm_status(
                self.polish_page.llm_test_status,
                "已清理配置文件中的旧版明文密钥。",
                "ok",
            )

    def _update_llm_configuration_status(self) -> None:
        status_lbl = self.polish_page.llm_test_status
        has_legacy_file = bool(getattr(self._config, "has_legacy_plaintext_key", False))
        persist_failed = getattr(self._config, "secret_persist_failed", False) is True
        self.polish_page.sync_secret_recovery_actions(
            show_retry=(persist_failed or has_legacy_file),
            show_clear_file=has_legacy_file,
        )
        if getattr(self._config, "last_save_failed", False) is True:
            self._set_llm_status(
                status_lbl,
                "配置写入磁盘失败，请检查配置文件目录权限。",
                "error",
            )
            return
        if self._llm_url_error:
            self._set_llm_status(status_lbl, self._llm_url_error, "error")
            return
        if has_legacy_file:
            legacy_val = str(getattr(self._config, "legacy_plaintext_key", "") or "")
            active_val = str(self._config.get("llm.api_key", "") or "")
            if active_val and active_val != legacy_val:
                msg = (
                    "新填写的 API 密钥未能存入 Windows 凭据管理器（仅本次运行有效，未写入配置文件）；"
                    "配置文件中仍留有旧版未迁移的明文密钥，可点击下方重试迁移或清理明文。"
                )
            else:
                msg = (
                    "配置文件中的旧版 API 密钥未能迁移到 Windows 凭据管理器，当前仍保留在配置文件中；"
                    "可点击下方重试存入凭据管理器，或清理配置文件明文。"
                )
            self._set_llm_status(status_lbl, msg, "error")
            return
        if persist_failed:
            self._set_llm_status(
                status_lbl,
                "API 密钥未能存入 Windows 凭据管理器，仅本次运行有效，"
                "也没有写入配置文件；重启后需重新填写。",
                "error",
            )
            return
        if getattr(self._config, "secret_read_failed", False) is True:
            self._set_llm_status(
                status_lbl,
                "无法从 Windows 凭据管理器读取已保存的 API 密钥，这里暂时显示为空；"
                "重启后仍为空请重新填写。",
                "error",
            )
            return
        missing = self._llm_missing_fields()
        if missing and self.polish_page.llm_enable_row.isChecked():
            self._set_llm_status(
                status_lbl,
                f"未配置：缺少{'、'.join(missing)}。转写会直接输出原文。",
                "idle",
            )
        elif missing:
            self._set_llm_status(
                status_lbl,
                f"尚未填写：{'、'.join(missing)}。文字润色和会议纪要都要用到这组配置。",
                "idle",
            )
        else:
            self._show_completed_llm_status()

    def _reset_prompt(self) -> None:
        if self.polish_page.llm_prompt_edit.toPlainText().strip():
            if not self._confirm(
                "恢复默认提示词",
                "当前模式的自定义提示词将被清空，恢复使用内置默认提示词。\n确定恢复默认吗？",
                accept="恢复默认",
                destructive=True,
            ):
                return
        self.polish_page.llm_prompt_edit.clear()
        self._flush_llm_fields()

    def _on_llm_mode_changed(self, _index: int = 0) -> None:
        mode = self.polish_page.sync_mode_preview()
        if self._loading:
            return
        previous = self.polish_page.llm_prompt_mode
        if previous != mode:
            from sayink.text_polisher import prompt_config_key

            self._config.set(
                prompt_config_key(previous),
                self.polish_page.llm_prompt_edit.toPlainText().strip(),
            )
            self._loading = True
            try:
                self.polish_page.load_prompt_for_mode(self._config, mode)
            finally:
                self._loading = False
        self._flush_llm_fields()

    def _manage_minutes_templates(self) -> None:
        if self.polish_page.open_templates_dialog(self._config, self):
            self._flush_minutes_fields()

    # ── About Page Coordination ────────────────────────────

    def _refresh_about_runtime_rows(self) -> None:
        self.about_page.refresh_runtime_rows(self._config)

    def _refresh_about_info(self) -> None:
        self.about_page.refresh_info(self._config)

    def _on_about_auto_update_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._config.set("update.auto_check", bool(checked))

    def set_update_status(self, text: str, *, action: str = "check") -> None:
        self.about_page.set_update_status(self._config, text, action=action)

    # ── Audio Devices & Mic Probe ──────────────────────────

    def _selected_input_source(self) -> str:
        return self.general_page.selected_input_source()

    def _selected_trigger_mode(self) -> str:
        return self.general_page.selected_trigger_mode()

    def _set_mic_test_status(self, text: str) -> None:
        self.general_page.mic_test_status.setText(text)

    def _sync_source_device_widgets(self) -> None:
        self.general_page.sync_source_device_controls()
        self._refresh_audio_device_summary()

    def _saved_device_indices(self) -> tuple[int, int]:
        return (
            int(self._config.get("audio.mic_device_index", -1)),
            int(self._config.get("audio.system_device_index", -1)),
        )

    def _sync_saved_audio_devices(self, *, refresh_devices: bool) -> None:
        mic, system = self._saved_device_indices()
        automatic = mic < 0 and system < 0
        missing = not self.general_page.saved_devices_are_listed(mic, system)
        if refresh_devices and not automatic and missing:
            self._refresh_audio_device_lists()
        else:
            self.general_page.ensure_automatic_device_items()
        mic_ok = set_combo_by_data(self.general_page.mic_device_combo, mic)
        sys_ok = set_combo_by_data(self.general_page.system_device_combo, system)
        if refresh_devices and (not mic_ok or not sys_ok):
            self._reset_audio_devices_to_auto()

    def _reset_audio_devices_to_auto(self) -> None:
        self._cancel_mic_probe_if_active()
        if not self._loading and not self._confirm_discard_pending():
            return
        was_loading = self._loading
        self._loading = True
        set_combo_by_data(self.general_page.mic_device_combo, -1)
        set_combo_by_data(self.general_page.system_device_combo, -1)
        self._loading = was_loading
        if not was_loading:
            self._persist_runtime_settings()
        self._refresh_audio_device_summary()
        self._set_mic_test_status("已恢复为「自动选择」，请再点「测试声音」。")

    def _refresh_audio_device_lists(self) -> None:
        self.general_page.populate_audio_device_combos(
            list_microphone_devices,
            list_system_capture_devices_for_settings,
        )
        self._refresh_audio_device_summary()

    def _toggle_advanced_audio(self, visible: bool) -> None:
        def ensure_listed() -> None:
            if self.general_page.mic_device_combo.count() <= 1:
                self._refresh_audio_device_lists()

        self.general_page.set_advanced_audio_expanded(visible, before_show=ensure_listed)

    def _refresh_audio_device_summary(self) -> None:
        current = self.general_page.current_audio_probe_config()
        if current != self._last_audio_test_config:
            self._cancel_mic_probe_if_active()
            self._last_audio_test_config = current
            self._set_mic_test_status("测试会临时采集约 2 秒声音，不保存音频或转写文本。")
        self.general_page.update_audio_device_summary()

    @property
    def _mic_test_recorder(self) -> AudioRecorder:
        rec = self.__dict__.get("_mic_test_recorder_instance")
        if rec is None:
            rec = AudioRecorder(self)
            self.__dict__["_mic_test_recorder_instance"] = rec
        return rec

    @_mic_test_recorder.setter
    def _mic_test_recorder(self, value: AudioRecorder) -> None:
        self.__dict__["_mic_test_recorder_instance"] = value

    def _disconnect_mic_probe_signals(self) -> None:
        rec = self.__dict__.get("_mic_test_recorder_instance")
        if rec is None:
            return
        for sig, slot in (
            (rec.volume_changed, self._on_mic_probe_volume),
            (rec.error, self._on_mic_probe_error),
            (rec.warning, self._on_mic_probe_warning),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass

    def set_recording_busy_checker(self, checker) -> None:
        self._recording_busy = checker

    def set_capture_active_checker(self, checker) -> None:
        self._capture_active_checker = checker

    def set_preserves_pending_checker(self, checker) -> None:
        self._preserves_pending_checker = checker

    def _is_capture_or_processing_active(self) -> bool:
        if callable(self._capture_active_checker) and bool(self._capture_active_checker()):
            return True
        if callable(self._recording_busy) and bool(self._recording_busy()):
            return True
        if self._recognition_pending:
            return True
        if callable(self._pending_segment_count):
            try:
                if int(self._pending_segment_count() or 0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _active_utterances_preserved(self, *, force_preserve: bool = False) -> bool:
        if force_preserve or self._preserving_change_in_flight:
            return True
        if callable(self._preserves_pending_checker) and bool(self._preserves_pending_checker()):
            return True
        # Busy capture is deferred by the reload coordinator, so the dialog
        # must not offer to discard speech that will actually be kept.
        if callable(self._capture_active_checker) and bool(self._capture_active_checker()):
            return True
        if callable(self._recording_busy) and bool(self._recording_busy()):
            return True
        return False

    def _run_mic_probe(self) -> None:
        if self._mic_probe_active or self._mic_test_recorder.is_recording:
            return
        busy = self._recording_busy
        if callable(busy) and busy():
            self._set_mic_test_status("请先暂停或结束当前录音或会议，再测试声音。")
            return
        gp = self.general_page
        if gp.mic_device_combo.count() <= 1 or gp.system_device_combo.count() <= 1:
            self._refresh_audio_device_lists()
        src, mic_idx, sys_idx = gp.current_audio_probe_config()
        if mic_idx >= 0 and gp.mic_device_combo.findData(mic_idx) < 0:
            mic_idx = -1
        if sys_idx >= 0 and gp.system_device_combo.findData(sys_idx) < 0:
            sys_idx = -1
        sys_idx = sanitize_system_device_index(sys_idx)
        if sys_idx < 0:
            set_combo_by_data(gp.system_device_combo, -1)
        self._mic_test_recorder.configure(
            input_source=src,
            mic_device_index=mic_idx,
            system_device_index=sys_idx,
        )
        self._mic_probe_active = True
        self._mic_probe_max = 0.0
        self._mic_probe_mic_max = 0.0
        self._mic_probe_sys_max = 0.0
        self._mic_probe_warning = ""
        gp.set_probe_controls_enabled(False)
        gp.show_probe_meters(mixed=(src == INPUT_SOURCE_MIXED))
        instruction = {
            INPUT_SOURCE_MICROPHONE: "请对麦克风说话",
            INPUT_SOURCE_SYSTEM: "请播放一段电脑声音",
            INPUT_SOURCE_MIXED: "请说话并播放一段电脑声音",
        }.get(src, "请对麦克风说话")
        self._set_mic_test_status(f"正在测试…{instruction}")
        self._mic_test_recorder.volume_changed.connect(self._on_mic_probe_volume)
        self._mic_test_recorder.error.connect(self._on_mic_probe_error)
        self._mic_test_recorder.warning.connect(self._on_mic_probe_warning)
        self._mic_test_recorder.start()
        if self._mic_probe_active:
            devices = self._mic_test_recorder.capture_device_labels
            if devices:
                gp.audio_device_summary.setText("本次测试设备：\n" + "\n".join(devices))
            self._mic_probe_timer.start(2000)

    @staticmethod
    def _meter_percent(value: float) -> int:
        return round(min(1.0, max(0.0, float(value)) ** 0.5 * 2) * 100)

    @staticmethod
    def _track_rms(track: object) -> float:
        if not isinstance(track, np.ndarray) or track.size == 0:
            return 0.0
        return float(np.sqrt(np.mean(np.square(track, dtype=np.float64))))

    def _on_mic_probe_volume(self, volume: float) -> None:
        if not self._mic_probe_active:
            return
        vol = float(volume)
        self._mic_probe_max = max(self._mic_probe_max, vol)
        gp = self.general_page
        mixed = self._selected_input_source() == INPUT_SOURCE_MIXED
        tracks = getattr(self._mic_test_recorder, "_block_tracks", None) if mixed else None
        if mixed and isinstance(tracks, dict) and ("microphone" in tracks or "system" in tracks):
            mic_rms = self._track_rms(tracks.get("microphone"))
            sys_rms = self._track_rms(tracks.get("system"))
            self._mic_probe_mic_max = max(self._mic_probe_mic_max, mic_rms)
            self._mic_probe_sys_max = max(self._mic_probe_sys_max, sys_rms)
            self._mic_probe_max = max(self._mic_probe_max, mic_rms, sys_rms)
            gp.mic_level_bar.setValue(self._meter_percent(mic_rms))
            gp.system_level_bar.setValue(self._meter_percent(sys_rms))
            return
        pct = self._meter_percent(vol)
        gp.mic_level_bar.setValue(pct)
        if mixed:
            gp.system_level_bar.setValue(pct)

    def _on_mic_probe_error(self, msg: str) -> None:
        if not self._mic_probe_active:
            return
        self._mic_probe_active = False
        self._mic_probe_timer.stop()
        self._disconnect_mic_probe_signals()
        if self._mic_test_recorder.is_recording:
            self._mic_test_recorder.cancel()
        self.general_page.set_probe_controls_enabled(True)
        self.general_page.hide_probe_meters()
        self._set_mic_test_status(f"测试失败：{msg}。可展开「手动选择音频设备」后重试。")

    def _on_mic_probe_warning(self, msg: str) -> None:
        if not self._mic_probe_active:
            return
        self._mic_probe_warning = msg
        self._set_mic_test_status(msg)

    def _finish_mic_probe(self) -> None:
        if not self._mic_probe_active:
            return
        self._mic_probe_active = False
        self._mic_probe_timer.stop()
        self._disconnect_mic_probe_signals()
        if self._mic_test_recorder.is_recording:
            self._mic_test_recorder.stop()
        self.general_page.set_probe_controls_enabled(True)
        self.general_page.hide_probe_meters()
        peak = self._mic_probe_max
        warn = self._mic_probe_warning or self._mic_test_recorder.last_start_warning
        if peak >= 0.0015:
            base = "已检测到声音。"
            if peak < 0.005:
                base += "输入音量偏低，可靠近麦克风或提高来源音量。"
            elif peak > 0.8:
                base += "输入音量偏高，建议降低来源音量后重测。"
            if self._selected_input_source() == INPUT_SOURCE_MIXED:
                has_split = self._mic_probe_mic_max > 0.0 or self._mic_probe_sys_max > 0.0
                mic_ok = self._mic_probe_mic_max >= 0.0015
                sys_ok = self._mic_probe_sys_max >= 0.0015
                if has_split:
                    if mic_ok and sys_ok:
                        base += "麦克风与电脑声均已分别检测到声音。"
                    elif mic_ok:
                        base += "已检测到麦克风，未检测到电脑声（请分别说话并播放电脑声音确认两路）。"
                    elif sys_ok:
                        base += "已检测到电脑声，未检测到麦克风（请分别说话并播放电脑声音确认两路）。"
                    else:
                        base += "混合输入请分别说话、播放声音，确认两路都能采集。"
                else:
                    base += "混合输入请分别说话、播放声音，确认两路都能采集。"
            self._set_mic_test_status(f"{base} {warn}".strip() if warn else base)
        else:
            self._set_mic_test_status(
                "未检测到明显声音。请先说话或播放声音，再测试；也可恢复自动选择或手动选择设备。"
            )

    def _cancel_mic_probe_if_active(self) -> None:
        rec = self.__dict__.get("_mic_test_recorder_instance")
        if not self._mic_probe_active and not (rec is not None and rec.is_recording):
            return
        self._mic_probe_active = False
        self._mic_probe_timer.stop()
        self._disconnect_mic_probe_signals()
        if rec is not None and rec.is_recording:
            rec.cancel()
        self.general_page.set_probe_controls_enabled(True)
        self.general_page.hide_probe_meters()

    # ── Load / Save & Instant Apply ────────────────────────

    def _load_settings_fields(self, *, refresh_devices: bool, heavy: bool) -> None:
        self._llm_url_error = ""
        self._history_limits_dirty = False
        if not self._is_capture_or_processing_active():
            self._deferred_trigger_mode_hint = False
            self._deferred_output_mode_hint = False
        self.general_page.load_config(self._config)
        self._refresh_audio_device_summary()
        self._refresh_hotkey_hint()
        self._sync_saved_audio_devices(refresh_devices=refresh_devices)

        self.model_page.load_config(self._config)
        cards_changed = not self.model_page.cards_match_config(self._config)
        if cards_changed and (heavy or not self._heavy_pages_deferred):
            self._rebuild_model_cards()
        self.about_page.load_config(self._config)
        if heavy or (cards_changed and not self._heavy_pages_deferred):
            self._refresh_about_info()

        self.polish_page.load_config(self._config)
        self._load_meeting_settings()

    def _load_settings(self, *, refresh_devices: bool = True, heavy: bool = True) -> None:
        self._loading = True
        try:
            self._load_settings_fields(refresh_devices=refresh_devices, heavy=heavy)
        finally:
            self._loading = False
        self._refresh_output_controls()
        self._refresh_audio_device_summary()
        self._refresh_meeting_defaults()
        self._update_llm_configuration_status()
        self.usage_hint_changed.emit()

    def _load_meeting_settings(self) -> None:
        self.general_page.load_recognition_and_meeting(self._config)
        self._meeting_glossary_dirty = False
        self._glossary_skip_note = ""
        self.polish_page.load_minutes_config(self._config)
        self._refresh_recognition_feedback()

    def set_pending_segment_counter(self, counter) -> None:
        self._pending_segment_count = counter

    def set_hotkey_diagnostics_provider(self, provider) -> None:
        self._hotkey_diagnostics_provider = provider

    def _confirm_discard_pending(self, *, preserves_active: bool = False) -> bool:
        if self._pending_segment_count is None:
            return True
        pending = int(self._pending_segment_count())
        if pending <= 0:
            return True
        if self._active_utterances_preserved(force_preserve=preserves_active):
            return True
        return self._confirm(
            "待识别语音",
            f"仍有 {pending} 段语音等待识别，应用此更改将丢弃这些片段。\n是否继续？",
            accept="丢弃并应用",
            destructive=True,
        )

    def _confirm(
        self,
        title: str,
        text: str,
        *,
        accept: str,
        cancel: str = "取消",
        destructive: bool = False,
    ) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(
            QMessageBox.Icon.Warning if destructive else QMessageBox.Icon.Question
        )
        role = (
            QMessageBox.ButtonRole.DestructiveRole
            if destructive
            else QMessageBox.ButtonRole.AcceptRole
        )
        yes = box.addButton(accept, role)
        no = box.addButton(cancel, QMessageBox.ButtonRole.RejectRole)
        from sayink.ui.prompts import retire_modal_dialog

        box.setDefaultButton(no)
        box.setEscapeButton(no)
        try:
            box.exec()
            return box.clickedButton() == yes
        finally:
            retire_modal_dialog(box)

    def _revert_input_source_radios(self) -> None:
        self._loading = True
        try:
            self.general_page.apply_input_source_radios(
                self._config.get("audio.input_source", INPUT_SOURCE_MICROPHONE)
            )
            self._refresh_audio_device_summary()
        finally:
            self._loading = False

    def _revert_trigger_mode_radios(self) -> None:
        self._loading = True
        try:
            self.general_page.apply_trigger_mode_radios(
                self._config.get("audio.trigger_mode", TRIGGER_MODE_HOTKEY)
            )
        finally:
            self._loading = False

    def _persist_runtime_settings(self) -> None:
        gp = self.general_page
        source = gp.selected_input_source()
        if source != self._config.get("audio.input_source", INPUT_SOURCE_MICROPHONE):
            self._config.follow_input_source_for_output(source)
        self._config.set("audio.input_source", source)
        self._config.set("audio.trigger_mode", gp.selected_trigger_mode())
        self._config.set("audio.mic_device_index", _device_index(gp.mic_device_combo.currentData()))
        sys_idx = _device_index(gp.system_device_combo.currentData())
        if sys_idx != _device_index(self._config.get("audio.system_device_index", -1)):
            sys_idx = sanitize_system_device_index(sys_idx)
        self._config.set("audio.system_device_index", sys_idx)
        if sys_idx < 0:
            set_combo_by_data(gp.system_device_combo, -1)
        self._config.save_immediate()
        self.settings_changed.emit()
        self._refresh_hotkey_hint()
        self._refresh_about_runtime_rows()

    def _refresh_hotkey_hint(self) -> None:
        self.general_page.refresh_hotkey_hint(
            self._config,
            deferred_notice=self._deferred_trigger_mode_hint,
        )
        self._refresh_output_controls()
        self._refresh_meeting_defaults()

    def _refresh_output_controls(self) -> None:
        self.general_page.refresh_output_controls(
            self._config,
            deferred_notice=self._deferred_output_mode_hint,
        )

    def _refresh_meeting_defaults(self) -> None:
        self.general_page.refresh_meeting_defaults(self._config)

    def _on_llm_proxy_changed(self, _index: int = 0) -> None:
        if not self._loading:
            self._config.set("llm.proxy_mode", self.general_page.llm_proxy_combo.currentData())
            self._llm_test_stamp = None
            self.polish_page.sync_proxy_summary(self._config)
            if self._llm_url_error:
                self._flush_llm_fields()
            else:
                self._update_llm_configuration_status()
            self._set_llm_status(
                self.polish_page.minutes_test_status,
                "代理模式已更改，请重新测试连接。",
                "idle",
            )

    def _on_llm_proxy_suffix_changed(self, _text: str = "") -> None:
        if not self._loading:
            self._config.set("llm.proxy_bypass_suffixes", self.general_page.llm_proxy_suffix_edit.text())
            self._llm_test_stamp = None
            self.polish_page.sync_proxy_summary(self._config)
            if self._llm_url_error:
                self._flush_llm_fields()
            else:
                self._update_llm_configuration_status()

    def _on_theme_mode_changed(self, _index: int = 0) -> None:
        if self._loading:
            return
        mode = normalize_theme_mode(self.general_page.theme_combo.currentData())
        self._config.set("appearance.theme_mode", mode)
        self._config.save_immediate()
        self.theme_changed.emit(mode)

    def _on_listen_bar_placement_changed(self, _index: int = 0) -> None:
        if self._loading:
            return
        from sayink.ui.island_chrome import normalize_listen_bar_placement

        placement = normalize_listen_bar_placement(self.general_page.listen_bar_combo.currentData())
        self._config.set("appearance.listen_bar_placement", placement)
        self.listen_bar_prefs_changed.emit()

    def _on_listen_bar_autohide_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._config.set("appearance.listen_bar_autohide", bool(checked))
        self.listen_bar_prefs_changed.emit()

    def set_listen_bar_placement(self, placement: str) -> None:
        from sayink.ui.island_chrome import normalize_listen_bar_placement

        combo = self.general_page.listen_bar_combo
        idx = combo.findData(normalize_listen_bar_placement(placement))
        if idx < 0 or combo.currentIndex() == idx:
            return
        was_loading = self._loading
        self._loading = True
        try:
            combo.setCurrentIndex(idx)
        finally:
            self._loading = was_loading

    def _on_auto_start_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._config.set("auto_start", checked)
        self.auto_start_changed.emit(checked)

    def set_auto_start(self, enabled: bool) -> None:
        row = self.general_page.auto_start_row
        if row.isChecked() == enabled:
            return
        was_loading = self._loading
        self._loading = True
        try:
            row.setChecked(enabled)
        finally:
            self._loading = was_loading

    def _on_sound_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._config.set("sound_enabled", checked)
        self.sound_enabled_changed.emit(checked)

    def _on_download_source_changed(self, _arg: object = None) -> None:
        if self._loading:
            return
        value = self.model_page.download_source_combo.currentData() or "auto"
        self._config.set("stt.download_source", value)

    def _on_esc_stop_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._config.set("audio.esc_stops_continuous", bool(checked))
        self._refresh_hotkey_hint()
        self.usage_hint_changed.emit()

    def _on_restore_clipboard_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        self._config.set("output.restore_clipboard", checked)
        self.restore_clipboard_changed.emit(checked)

    def _on_output_mode_changed(self, _index: int = 0) -> None:
        if self._loading:
            return
        gp = self.general_page
        choice = gp.output_mode_combo.currentData()
        will_be_history_only = (choice == OUTPUT_MODE_HISTORY) or (
            choice == "auto" and gp.selected_input_source() != INPUT_SOURCE_MICROPHONE
        )
        if will_be_history_only and not bool(self._config.get("history.enabled", True)):
            if not self._confirm(
                "转写历史已关闭",
                "当前已关闭「保存转写历史」，设为「仅保存到历史」会导致识别结果无法保存。\n"
                "是否同时开启转写历史？",
                accept="开启历史并保存",
                cancel="取消",
            ):
                prev_choice = (
                    "auto"
                    if self._config.output_follows_input_source()
                    else self._config.output_mode()
                )
                self._loading = True
                try:
                    set_combo_by_data(gp.output_mode_combo, prev_choice)
                finally:
                    self._loading = False
                return
            self._config.set("history.enabled", True)
            self._loading = True
            try:
                gp.history_enabled_row.setChecked(True)
                gp.refresh_history_controls()
            finally:
                self._loading = False

        def change() -> None:
            self._deferred_output_mode_hint = self._is_capture_or_processing_active()
            if choice == "auto":
                self._config.set("output.follow_input_source", True)
                self._config.follow_input_source_for_output(gp.selected_input_source())
            else:
                self._config.set_output_mode(choice, auto=False)
            self._config.save_immediate()
            self._refresh_hotkey_hint()
            self._refresh_about_runtime_rows()
            self.usage_hint_changed.emit()

        without_scroll_jump(gp.output_mode_combo, change)

    def _on_history_enabled_toggled(self, checked: bool) -> None:
        gp = self.general_page
        if not self._loading and not checked and self._config.history_only_output():
            if not self._confirm(
                "结果去向为仅保存到历史",
                "当前结果去向为「仅保存到历史」，关闭转写历史会导致识别结果既不保存也不输入其他应用。\n"
                "是否同时将结果去向改为「输入当前光标」？",
                accept="改为输入光标并关闭历史",
                cancel="保留转写历史",
            ):
                self._loading = True
                try:
                    gp.history_enabled_row.setChecked(True)
                    gp.refresh_history_controls()
                finally:
                    self._loading = False
                return
            self._config.set_output_mode(OUTPUT_MODE_PASTE, auto=False)

        def change() -> None:
            gp.refresh_history_controls()
            if self._loading:
                return
            self._config.set("history.enabled", checked)
            self._config.save_immediate()
            self._refresh_hotkey_hint()
            self._refresh_about_runtime_rows()
            self.usage_hint_changed.emit()

        without_scroll_jump(gp.history_enabled_row, change)

    def set_history_store(self, store: object) -> None:
        self._history_store = store

    def _count_affected_history_sessions(self, retention_days: int, max_entries: int) -> int:
        store = self._history_store
        if store is None:
            return 0
        list_sessions = getattr(store, "list_sessions", None)
        if not callable(list_sessions):
            return 0
        try:
            sessions = list_sessions(limit=100_000, offset=0)
        except Exception:
            return 0
        if not sessions:
            return 0
        cutoff_ms = int(time.time() * 1000 - retention_days * 86_400_000) if retention_days > 0 else 0
        kept = []
        affected = 0
        for s in sessions:
            created = int(getattr(s, "created_at", 0) or 0)
            if retention_days > 0 and created < cutoff_ms:
                affected += 1
            else:
                kept.append(s)
        if max_entries > 0 and len(kept) > max_entries:
            affected += len(kept) - max_entries
        return affected

    def _on_history_limits_changed(self, _value: int = 0) -> None:
        if self._loading:
            return
        gp = self.general_page
        new_days = gp.history_retention_days_spin.value()
        new_max = gp.history_max_entries_spin.value()
        cur_days = _int_or(self._config.get("history.retention_days", 90), 90)
        cur_max = _int_or(self._config.get("history.max_entries", 5000), 5000)
        if new_days < cur_days or new_max < cur_max:
            affected = self._count_affected_history_sessions(new_days, new_max)
            if affected > 0:
                self._history_limits_dirty = True
                gp.history_cleanup_hint.setText(
                    f"待确认：调小保留上限将清理约 {affected} 场已有转写历史"
                    "（离开输入框或切换页面时确认生效；会议记录不受影响）。"
                )
                if (
                    not gp.history_retention_days_spin.hasFocus()
                    and not gp.history_max_entries_spin.hasFocus()
                ):
                    self._commit_pending_history_limits()
                return
        self._history_limits_dirty = False
        gp.refresh_history_controls()
        self._config.set("history.retention_days", new_days)
        self._config.set("history.max_entries", new_max)

    def _commit_pending_history_limits(self) -> None:
        if self._loading or not self._history_limits_dirty:
            return
        self._history_limits_dirty = False
        gp = self.general_page
        new_days = gp.history_retention_days_spin.value()
        new_max = gp.history_max_entries_spin.value()
        cur_days = _int_or(self._config.get("history.retention_days", 90), 90)
        cur_max = _int_or(self._config.get("history.max_entries", 5000), 5000)
        if new_days < cur_days or new_max < cur_max:
            affected = self._count_affected_history_sessions(new_days, new_max)
            if affected > 0 and not self._confirm(
                "调整历史保留规则",
                f"将保留上限调整为「{new_days} 天 / {new_max} 场」后，约 {affected} 场已有转写历史"
                "会在下次清理时被永久移除（会议记录不受影响）。\n确定应用新规则吗？",
                accept="应用新规则",
                destructive=True,
            ):
                was_loading = self._loading
                self._loading = True
                try:
                    gp.history_retention_days_spin.setValue(cur_days)
                    gp.history_max_entries_spin.setValue(cur_max)
                finally:
                    self._loading = was_loading
                gp.refresh_history_controls()
                return
        gp.refresh_history_controls()
        self._config.set("history.retention_days", new_days)
        self._config.set("history.max_entries", new_max)

    def _on_meeting_setting_changed(self, *_args) -> None:
        if self._loading:
            return
        gp = self.general_page
        self._config.set("meeting.input_source", str(gp.meeting_source_combo.currentData() or "mixed"))
        self._config.set("meeting.model_id", str(gp.meeting_model_combo.currentData() or ""))
        self._config.set("meeting.show_start_card", bool(gp.meeting_start_card_row.isChecked()))
        save_changed = bool(gp.meeting_save_audio_row.isChecked()) != bool(
            self._config.get("meeting.save_audio", True)
        )
        self._config.set("meeting.save_audio", bool(gp.meeting_save_audio_row.isChecked()))
        if save_changed:
            self.audio_options_changed.emit()
        self._refresh_meeting_defaults()

    def _on_meeting_audio_retention_changed(self, *_args) -> None:
        if self._loading:
            return
        from sayink.audio_recovery import (
            normalize_meeting_audio_retention_days,
            purge_expired_saved_recordings,
            saved_meeting_recordings_stats,
        )

        gp = self.general_page
        new_days = normalize_meeting_audio_retention_days(gp.meeting_audio_retention_combo.currentData())
        cur_days = normalize_meeting_audio_retention_days(self._config.get("meeting.audio_retention_days", 0))
        if new_days == cur_days:
            return
        cfg_dir = getattr(self._config, "config_dir", None)
        rec_root = Path(cfg_dir) / "audio-recovery" if isinstance(cfg_dir, (str, os.PathLike)) else None
        shortening = new_days > 0 and (cur_days == 0 or new_days < cur_days)
        if shortening and rec_root is not None:
            affected, _bytes = saved_meeting_recordings_stats(rec_root, older_than_days=new_days)
            if affected > 0 and not self._confirm(
                "调整会议录音保留期限",
                f"将保留期限设为「{new_days} 天」后，{affected} 场超过 {new_days} 天的已保存会议录音"
                "将立即从本机清理（文字稿、笔记与纪要不受影响，导入的外部文件不会删除）。\n确定应用新规则吗？",
                accept="应用并清理旧录音",
                destructive=True,
            ):
                was_loading = self._loading
                self._loading = True
                try:
                    set_combo_by_data(gp.meeting_audio_retention_combo, cur_days)
                finally:
                    self._loading = was_loading
                return
        self._config.set("meeting.audio_retention_days", new_days)
        removed = 0
        if new_days > 0 and rec_root is not None:
            removed = purge_expired_saved_recordings(rec_root, retention_days=new_days)
        self.audio_options_changed.emit()
        self._refresh_meeting_defaults()
        if removed > 0:
            gp.meeting_audio_cleanup_hint.setText(f"已清理 {removed} 场超期会议录音缓存，文字稿与纪要已保留。")
            gp.meeting_audio_cleanup_hint.show()
            self.meeting_audio_cleared.emit()

    def _on_clear_meeting_audio_requested(self) -> None:
        from sayink.audio_recovery import clear_saved_meeting_recordings, saved_meeting_recordings_stats

        gp = self.general_page
        cfg_dir = getattr(self._config, "config_dir", None)
        rec_root = Path(cfg_dir) / "audio-recovery" if isinstance(cfg_dir, (str, os.PathLike)) else None
        count, total_bytes = (
            saved_meeting_recordings_stats(rec_root) if rec_root is not None else (0, 0)
        )
        if count <= 0:
            gp.meeting_audio_cleanup_hint.setText("当前没有可清理的已保存会议录音。")
            gp.meeting_audio_cleanup_hint.show()
            return
        size_mb = max(0.1, total_bytes / (1024 * 1024))
        if not self._confirm(
            "清理已保存的会议录音",
            f"确定清理 {count} 场已结束会议的本机录音缓存（约 {size_mb:.1f} MB）？\n"
            "全部会议文字稿、笔记、标记与纪要都会保留，未完成的异常中断录音与外部导入文件不会删除。此操作无法撤销。",
            accept="清理录音",
            destructive=True,
        ):
            return
        removed, freed = 0, 0
        if self._history_store is not None:
            try:
                from sayink.meeting_store import MeetingStore

                removed, freed = MeetingStore(self._history_store).clear_all_saved_meeting_audio(
                    recovery_root=rec_root
                )
            except Exception:
                removed, freed = 0, 0
        elif rec_root is not None:
            removed, freed = clear_saved_meeting_recordings(rec_root)
        after_count, _after_bytes = (
            saved_meeting_recordings_stats(rec_root) if rec_root is not None else (0, 0)
        )
        freed_mb = max(0.1, freed / (1024 * 1024)) if removed > 0 else 0.0
        if after_count > 0:
            gp.meeting_audio_cleanup_hint.setText(
                f"已清理 {removed} 场会议录音，仍有 {after_count} 场未能删除，请重试。"
                if removed > 0
                else "录音删除失败，请重试。"
            )
        elif removed > 0:
            gp.meeting_audio_cleanup_hint.setText(
                f"已清理 {removed} 场会议录音（释放约 {freed_mb:.1f} MB），文字稿与纪要已保留。"
            )
        else:
            gp.meeting_audio_cleanup_hint.setText("当前没有可清理的已保存会议录音。")
        gp.meeting_audio_cleanup_hint.show()
        self.meeting_audio_cleared.emit()

    def _on_recognition_setting_changed(self, *_args) -> None:
        if self._loading:
            return
        gp = self.general_page
        language = str(gp.meeting_language_combo.currentData() or "auto")
        changed = language != self._config.get("stt.language", "auto")
        self._config.set("stt.language", language)
        if changed:
            self.recognition_changed.emit()
        self._refresh_recognition_feedback()

    def _on_meeting_glossary_changed(self) -> None:
        if not self._loading:
            self._meeting_glossary_dirty = True

    def _flush_meeting_glossary(self) -> None:
        if self._loading or not self._meeting_glossary_dirty:
            return
        self._meeting_glossary_dirty = False
        terms, skip_note = self.general_page.parse_glossary_editor()
        prev_skip = self._glossary_skip_note
        self._glossary_skip_note = skip_note
        if terms != (self._config.get("stt.glossary", []) or []):
            self._config.set("stt.glossary", terms)
            save_immediate = getattr(self._config, "save_immediate", None)
            if callable(save_immediate):
                save_immediate()
            self.recognition_changed.emit()
            self._refresh_recognition_feedback()
        elif self._glossary_skip_note != prev_skip:
            self._refresh_recognition_feedback()

    def _clear_meeting_glossary(self) -> None:
        if not self.general_page.meeting_glossary_edit.toPlainText().strip():
            return
        if not self._confirm(
            "清空自定义词汇",
            "将清空全部已填写的自定义词汇与误写映射，清空后无法直接恢复。\n确定清空吗？",
            accept="清空词汇",
            destructive=True,
        ):
            return
        self.general_page.meeting_glossary_edit.clear()
        self._meeting_glossary_dirty = True
        self._flush_meeting_glossary()

    def _flush_minutes_fields(self, *_args) -> None:
        if self._loading:
            return
        pp = self.polish_page
        self._config.set("meeting.model_name", pp.minutes_model_edit.text().strip())
        self._config.set("meeting.template_id", str(pp.minutes_template_combo.currentData() or "general"))
        self._config.set("meeting.output_language", str(pp.minutes_language_combo.currentData() or "auto"))
        max_out = int(pp.minutes_max_output_spin.value())
        ctx_win = max(int(pp.minutes_context_spin.value()), max_out + 4096)
        if ctx_win != pp.minutes_context_spin.value():
            blocker = QSignalBlocker(pp.minutes_context_spin)
            pp.minutes_context_spin.setValue(min(pp.minutes_context_spin.maximum(), ctx_win))
            del blocker
        self._config.set("meeting.max_output_tokens", max_out)
        self._config.set("meeting.context_window_tokens", int(pp.minutes_context_spin.value()))
        self._config.set("meeting.disable_thinking", bool(pp.minutes_disable_thinking_row.isChecked()))

    def _on_minutes_auto_toggled(self, enabled: bool) -> None:
        if self._loading:
            return
        if enabled and not self._confirm_minutes_remote_host(enabling=True):
            self.polish_page.minutes_auto_row.setChecked(False)
            return
        self._config.set("meeting.auto_generate", enabled)

    def _on_minutes_send_notes_toggled(self, enabled: bool) -> None:
        if self._loading:
            return
        if enabled and self._config.get("meeting.auto_generate", False):
            if not self._confirm_minutes_remote_host(include_notes=True):
                self.polish_page.minutes_send_notes_row.setChecked(False)
                return
        self._config.set("meeting.send_user_notes", bool(enabled))
        self._config.set("meeting.notes_choice_made", True)

    def _confirm_minutes_remote_host(
        self, *, enabling: bool = False, include_notes: bool | None = None,
    ) -> bool:
        from sayink.meeting_session import (
            REMOTE_SCOPE_MINUTES,
            REMOTE_SCOPE_MINUTES_NOTES,
            confirm_remote_host,
            confirmed_remote_scope_for_origin,
            minutes_remote_origin,
        )

        host = minutes_remote_origin(self._config)
        if not host:
            return True
        if include_notes is None:
            include_notes = bool(self._config.get("meeting.send_user_notes", True))
        scope = confirmed_remote_scope_for_origin(self._config, host)
        if scope == REMOTE_SCOPE_MINUTES_NOTES or (scope == REMOTE_SCOPE_MINUTES and not include_notes):
            return True
        notes_text = "将同时发送「我的笔记」。" if include_notes else "本次授权不包含「我的笔记」。"
        if not self._confirm(
            "会后自动生成纪要",
            f"每场会议结束后，完整文字稿、会议标题、参会人、议程、标记、"
            f"自定义词汇与说话人称呼会自动发送到 {host} 生成纪要（不发送音频）。"
            f"{notes_text}\n本机会记住该地址和发送范围。",
            accept="确认并开启" if enabling else "确认发送范围",
        ):
            return False
        confirm_remote_host(
            self._config, host, scope=REMOTE_SCOPE_MINUTES_NOTES if include_notes else REMOTE_SCOPE_MINUTES,
        )
        return True

    def _apply_hotkey_setting(self, hotkey: str) -> None:
        if self._loading:
            return
        if not hotkey:
            old = self._config.get("hotkey")
            self._config.set("hotkey", "")
            if old != "":
                self.hotkey_updated.emit("")
            self._refresh_about_runtime_rows()
            self._refresh_hotkey_hint()
            return
        parts = hotkey.lower().split("+")
        has_modifier = any(p.strip() in ("ctrl", "alt", "shift", "win", "cmd") for p in parts)
        problem = ""
        if not has_modifier:
            problem = "快捷键必须包含至少一个修饰键（Ctrl/Alt/Shift/Win）。"
        elif is_reserved_hotkey(hotkey):
            problem = (
                f"{format_hotkey(hotkey)} 是系统或常用软件的快捷键，"
                "占用后它在其他软件里会失效。请换一个组合，例如 Alt + X。"
            )
        else:
            taken = {
                str(self._config.get("audio.paste_last_hotkey", "") or "").strip().lower(),
                str(self._config.get("audio.rewrite_hotkey", "") or "").strip().lower(),
            }
            if hotkey.lower() in taken:
                problem = f"{format_hotkey(hotkey)} 已被重贴上一句或选中改写占用，请换一个组合。"
        if problem:
            saved_hotkey = self._config.get("hotkey", DEFAULT_HOTKEY)
            self._loading = True
            try:
                self.general_page.hotkey_edit.set_value(saved_hotkey)
                self.general_page.sync_hotkey_reset_state(saved_hotkey)
            finally:
                self._loading = False
            self.general_page.show_hotkey_feedback(problem, error=True)
            return
        old = self._config.get("hotkey")
        self._config.set("hotkey", hotkey)
        if hotkey != old:
            self.hotkey_updated.emit(hotkey)
        self._refresh_about_runtime_rows()
        self._refresh_hotkey_hint()

    def _apply_optional_hotkey(self, config_key: str, raw_hotkey: str, edit_widget) -> None:
        if self._loading:
            return
        cleaned = (raw_hotkey or "").strip().lower()
        if not cleaned:
            old = str(self._config.get(config_key, "") or "")
            self._config.set(config_key, "")
            self._config.save_immediate()
            if old:
                self.extra_hotkeys_updated.emit()
            self.general_page.show_hotkey_feedback("", error=False)
            return
        parts = [p.strip() for p in cleaned.split("+") if p.strip()]
        modifiers = {"ctrl", "alt", "shift", "win", "cmd"}
        non_mods = [p for p in parts if p not in modifiers]
        has_mod = any(p in modifiers for p in parts)
        other_key = (
            "audio.rewrite_hotkey"
            if config_key == "audio.paste_last_hotkey"
            else "audio.paste_last_hotkey"
        )
        primary = str(self._config.get("hotkey", DEFAULT_HOTKEY) or "").strip().lower()
        sibling = str(self._config.get(other_key, "") or "").strip().lower()
        problem = ""
        if not has_mod or len(parts) < 2:
            problem = "扩展快捷键须包含修饰键 + 主键（例如 Alt + V 或 Alt + R）。"
        elif is_reserved_hotkey(cleaned):
            problem = f"{format_hotkey(cleaned)} 是系统常用快捷键，请换一个组合。"
        elif cleaned in {primary, sibling}:
            problem = f"{format_hotkey(cleaned)} 已被其他功能绑定，请换一个组合。"
        elif (
            config_key == "audio.paste_last_hotkey"
            and len(parts) == 2
            and "shift" in parts
            and len(non_mods) == 1
            and len(non_mods[0]) == 1
        ):
            problem = "重贴上一句不要只用 Shift + 字母，松键会把这个字母打进输入框。请改用 Alt 或 Ctrl。"
        if problem:
            prev = str(self._config.get(config_key, "") or "")
            self._loading = True
            try:
                edit_widget.set_value(prev)
            finally:
                self._loading = False
            self.general_page.show_hotkey_feedback(problem, error=True)
            return
        self._config.set(config_key, cleaned)
        self._config.save_immediate()
        self.general_page.show_hotkey_feedback("", error=False)
        self.extra_hotkeys_updated.emit()

    def _flush_app_presets(self) -> None:
        if self._loading:
            return
        pp = self.polish_page
        rules, note = pp.parse_app_presets()
        self._config.set("llm.app_presets", rules)
        if note:
            pp.app_presets_status.show()
            self._set_llm_status(pp.app_presets_status, note, "error")
        elif rules:
            pp.app_presets_status.show()
            self._set_llm_status(pp.app_presets_status, f"已绑定 {len(rules)} 个应用预设规则。", "ok")
        else:
            pp.app_presets_status.hide()

    def _restore_default_hotkey(self) -> None:
        if not self._confirm(
            "恢复录音快捷键",
            "录音快捷键将恢复为 Alt+X。转写模式、Esc、音频来源和结果去向保持不变。",
            accept="恢复",
        ):
            return
        self.general_page.hotkey_edit.set_value(DEFAULT_HOTKEY)
        self._apply_hotkey_setting(DEFAULT_HOTKEY)

    def _restore_default_meeting_start_card(self) -> None:
        if not self._confirm(
            "恢复会议信息卡",
            "「开始前显示会议信息卡」将恢复为开启。会议音源、会议模型和纪要模板保持不变。",
            accept="恢复",
        ):
            return
        self._loading = True
        try:
            self.general_page.meeting_start_card_row.setChecked(True)
        finally:
            self._loading = False
        self._on_meeting_setting_changed()

    def _restore_default_auto_minutes(self) -> None:
        if not self._confirm(
            "恢复自动纪要",
            "「会议结束后自动生成纪要」将恢复为关闭。"
            "接口、密钥、纪要模板和已确认的远程地址保持不变。",
            accept="恢复",
        ):
            return
        if self.polish_page.minutes_auto_row.isChecked():
            self.polish_page.minutes_auto_row.setChecked(False)
        else:
            self._config.set("meeting.auto_generate", False)

    def _on_input_source_radio_toggled(self, checked: bool) -> None:
        if not checked or self._loading:
            return
        gp = self.general_page
        anchor = gp.src_mic_rb.parentWidget()
        if anchor is not None:
            without_scroll_jump(anchor, self._sync_source_device_widgets)
        else:
            self._sync_source_device_widgets()
        if not self._confirm_discard_pending():
            self._revert_input_source_radios()
            return
        if (
            not bool(self._config.get("history.enabled", True))
            and self._config.output_follows_input_source()
            and gp.selected_input_source() != INPUT_SOURCE_MICROPHONE
        ):
            if not self._confirm(
                "转写历史已关闭",
                "电脑声音与混合音源默认「仅保存到历史」，但当前已关闭转写历史。\n"
                "是否同时开启转写历史？",
                accept="开启历史并切换",
                cancel="取消",
            ):
                self._revert_input_source_radios()
                return
            self._config.set("history.enabled", True)
            self._loading = True
            try:
                gp.history_enabled_row.setChecked(True)
                gp.refresh_history_controls()
            finally:
                self._loading = False
        if anchor is not None:
            without_scroll_jump(anchor, self._persist_runtime_settings)
        else:
            self._persist_runtime_settings()

    def _on_trigger_mode_radio_toggled(self, checked: bool) -> None:
        if not checked or self._loading:
            return
        was_active = self._is_capture_or_processing_active()
        confirmed = self._confirm_discard_pending()
        if not confirmed:
            self._revert_trigger_mode_radios()
            return
        gp = self.general_page
        new_mode = gp.selected_trigger_mode()
        dest_mode, dest_follows = Config._destination_for(self._config, new_mode)
        dest_history_only = (
            gp.selected_input_source() != INPUT_SOURCE_MICROPHONE
            if dest_follows
            else dest_mode == OUTPUT_MODE_HISTORY
        )
        if dest_history_only and not bool(self._config.get("history.enabled", True)):
            if not self._confirm(
                "转写历史已关闭",
                "该转写模式的结果去向为「仅保存到历史」，但当前已关闭转写历史。\n"
                "是否同时开启转写历史？",
                accept="开启历史并切换",
                cancel="取消",
            ):
                self._revert_trigger_mode_radios()
                return
            self._config.set("history.enabled", True)
            self._loading = True
            try:
                gp.history_enabled_row.setChecked(True)
                gp.refresh_history_controls()
            finally:
                self._loading = False
        self._deferred_trigger_mode_hint = was_active
        anchor = gp.trigger_hotkey_rb.parentWidget()
        if anchor is not None:
            without_scroll_jump(anchor, self._persist_runtime_settings)
        else:
            self._persist_runtime_settings()

    def _on_audio_device_changed(self, _index: int = 0) -> None:
        if self._loading:
            return
        gp = self.general_page
        if not self._confirm_discard_pending():
            self._loading = True
            try:
                set_combo_by_data(gp.mic_device_combo, int(self._config.get("audio.mic_device_index", -1)))
                set_combo_by_data(gp.system_device_combo, int(self._config.get("audio.system_device_index", -1)))
            finally:
                self._loading = False
            return
        self._persist_runtime_settings()

    def _llm_connection_identity(self, model: str) -> tuple[str, str, str]:
        from sayink.text_polisher import (
            api_url_error,
            normalize_api_key,
            normalize_model_name,
            redact_url_userinfo,
        )

        pp = self.polish_page
        url = pp.llm_url_edit.text().strip()
        suffixes = str(self._config.get("llm.proxy_bypass_suffixes", "") or "")
        if url and api_url_error(url, proxy_bypass_suffixes=suffixes) is None:
            url, _removed = redact_url_userinfo(url)
        return url, normalize_api_key(pp.llm_key_edit.text()), normalize_model_name(model)

    def _show_completed_llm_status(self) -> None:
        from sayink.text_polisher import public_cleartext_note

        pp = self.polish_page
        current = self._llm_connection_identity(pp.llm_model_edit.text())
        note = public_cleartext_note(current[0])
        stamp = self._llm_test_stamp
        if stamp is not None and stamp[:3] == current:
            ok, message = stamp[3], stamp[4]
            if ok and note and note not in message:
                message = f"{message}{note}"
            self._set_llm_status(pp.llm_test_status, message, "ok" if ok else "error")
            return
        text = "配置已填写，尚未测试连接。"
        if note:
            text += note
        self._set_llm_status(pp.llm_test_status, text, "idle")

    def _replace_llm_edit(self, edit: QLineEdit, text: str) -> None:
        if edit.text() == text:
            return
        blocker = QSignalBlocker(edit)
        edit.setText(text)
        del blocker

    def flush_llm_fields(self) -> None:
        """Public: commit the AI-service URL / key / model edits to config now."""
        self._flush_llm_fields()

    def _flush_llm_fields(self) -> None:
        if self._loading:
            return
        from sayink.text_polisher import (
            URL_USERINFO_ERROR,
            api_url_error,
            normalize_api_key,
            normalize_model_name,
            prompt_config_key,
            redact_url_userinfo,
        )

        pp = self.polish_page
        llm_enabled = pp.llm_enable_row.isChecked()
        self._config.set("llm.enabled", llm_enabled)
        llm_url = pp.llm_url_edit.text().strip()
        suffixes = str(self._config.get("llm.proxy_bypass_suffixes", "") or "")
        problem = api_url_error(llm_url, proxy_bypass_suffixes=suffixes) if llm_url else None
        if problem:
            self._llm_url_error = problem
        else:
            userinfo_err = ""
            if llm_url:
                llm_url, removed = redact_url_userinfo(llm_url)
                if removed:
                    userinfo_err = URL_USERINFO_ERROR
                self._replace_llm_edit(pp.llm_url_edit, llm_url)
            self._llm_url_error = userinfo_err
            self._config.set("llm.api_url", llm_url)
        key = normalize_api_key(pp.llm_key_edit.text())
        model = normalize_model_name(pp.llm_model_edit.text())
        self._replace_llm_edit(pp.llm_key_edit, key)
        self._replace_llm_edit(pp.llm_model_edit, model)
        self._config.set("llm.api_key", key)
        self._config.set("llm.model_name", model)
        mode = pp.selected_mode()
        self._config.set(prompt_config_key(mode), pp.llm_prompt_edit.toPlainText().strip())
        pp.llm_prompt_mode = mode
        self._config.set("llm.mode", "polish")
        self._update_llm_configuration_status()

    # ── LLM Connection Test ────────────────────────────────

    def _release_button_without_shifting_focus(self, btn: QPushButton) -> None:
        if QApplication.focusWidget() is btn:
            btn.clearFocus()
        btn.setEnabled(False)
        moved = QApplication.focusWidget()
        if moved is not None and moved is not btn:
            moved.clearFocus()

    def _test_llm(self) -> None:
        pp = self.polish_page
        self._llm_test_worker = self._start_llm_test(
            pp.llm_model_edit.text().strip(),
            pp.llm_test_btn,
            pp.llm_test_status,
        )

    def _test_minutes_model(self) -> None:
        pp = self.polish_page
        model = pp.minutes_model_edit.text().strip() or pp.llm_model_edit.text().strip()
        pp.minutes_test_status.show()
        self._minutes_test_worker = self._start_llm_test(
            model,
            pp.minutes_test_btn,
            pp.minutes_test_status,
            ok_text=f"连接正常，纪要将使用 {model}。",
        )

    def _start_llm_test(
        self,
        model: str,
        btn: QPushButton,
        status: QLabel,
        *,
        ok_text: str = "连接正常，可以使用。",
    ):
        from sayink.text_polisher import api_url_error, polish_settings_complete

        raw_url = self.polish_page.llm_url_edit.text().strip()
        suffixes = str(self._config.get("llm.proxy_bypass_suffixes", "") or "")
        if raw_url:
            url_err = api_url_error(raw_url, proxy_bypass_suffixes=suffixes)
            if url_err:
                if status is self.polish_page.llm_test_status:
                    self._llm_url_error = url_err
                self._set_llm_status(status, url_err, "error")
                return None

        url, key, model = self._llm_connection_identity(model)
        if not polish_settings_complete(url, key, model):
            self._set_llm_status(status, "请填写完整的接口信息。", "error")
            return None
        self._llm_url_error = ""

        class _W(QThread):
            def __init__(self, u, k, m, proxy_mode, suffixes, parent=None):
                super().__init__(parent)
                self.u, self.k, self.m = u, k, m
                self.proxy_mode = proxy_mode
                self.suffixes = suffixes
                self.ok, self.msg = False, ""

            def run(self):
                from sayink.text_polisher import TextPolisher

                try:
                    self.ok, self.msg = TextPolisher.test_connection(
                        self.u,
                        self.k,
                        self.m,
                        proxy_mode=self.proxy_mode,
                        proxy_bypass_suffixes=self.suffixes,
                    )
                except Exception as exc:
                    log.warning("AI 接口连接测试异常: %s", exc)
                    self.ok, self.msg = False, f"连接测试失败：{exc}"

        import weakref
        from PyQt6 import sip

        worker = _W(
            url,
            key,
            model,
            self._config.get("llm.proxy_mode", "system"),
            str(self._config.get("llm.proxy_bypass_suffixes", "") or ""),
            None,
        )
        self._test_workers.append(worker)
        _track_settings_worker(worker)
        self_ref = weakref.ref(self)

        def _deliver_test(w=worker) -> None:
            win = self_ref()
            if win is None or sip.isdeleted(win):
                return
            win._on_test_done(w, btn, status, ok_text)

        worker.finished.connect(_deliver_test)
        self._release_button_without_shifting_focus(btn)
        btn.setText("测试中…")
        self._set_llm_status(status, "正在测试连接…", "busy")
        worker.start()
        return worker

    def _on_test_done(self, w, btn: QPushButton, status: QLabel, ok_text: str) -> None:
        from PyQt6 import sip

        try:
            self._test_workers.remove(w)
        except ValueError:
            pass
        try:
            if sip.isdeleted(self) or sip.isdeleted(btn) or sip.isdeleted(status):
                return
            btn.setEnabled(True)
            btn.setText("测试连接")
            suffixes_now = str(self._config.get("llm.proxy_bypass_suffixes", "") or "")
            if w.proxy_mode != self._config.get("llm.proxy_mode", "system") or w.suffixes != suffixes_now:
                if status is self.polish_page.llm_test_status:
                    self._update_llm_configuration_status()
                else:
                    self._set_llm_status(status, "代理模式已更改，请重新测试连接。", "idle")
                return
            if status is self.polish_page.llm_test_status:
                self._llm_test_stamp = (w.u, w.k, w.m, w.ok, ok_text if w.ok else w.msg)
                self._update_llm_configuration_status()
                return
            if w.ok:
                self._set_llm_status(status, ok_text, "ok")
            else:
                self._set_llm_status(status, w.msg, "error")
        finally:
            if hasattr(w, "deleteLater"):
                w.deleteLater()

    def focus_llm_connection(self) -> None:
        self.show_page(2)
        self.polish_page.focus_connection()

    # ── Cleanup & Lifecycle ────────────────────────────────

    def ensure_heavy_pages_loaded(self) -> None:
        """Populate deferred engine cards and about runtime rows if not yet built."""
        if not self.model_page.cards_match_config(self._config):
            self._rebuild_model_cards()
        if self._heavy_pages_deferred:
            self._heavy_pages_deferred = False
            self._refresh_about_info()

    def reload_settings(self, *, refresh_devices: bool = True, heavy: bool = True) -> None:
        if heavy:
            self._heavy_pages_deferred = False
        self._load_settings(refresh_devices=refresh_devices, heavy=heavy)

    def cancel_hotkey_capture(self) -> None:
        self.general_page.hotkey_edit.cancel_capture_if_active()

    @property
    def running_workers(self):
        workers = [
            *self._download_threads,
            *self._move_workers,
            *self._test_workers,
            *self.findChildren(QThread),
        ]
        return tuple(worker for worker in dict.fromkeys(workers) if worker.isRunning())

    def cancel_all_downloads(self) -> None:
        workers = [*self._dl_workers.values(), *self._download_threads]
        for worker in dict.fromkeys(workers):
            if hasattr(worker, "cancel"):
                worker.cancel()

    def on_window_hidden(self) -> None:
        self._cancel_mic_probe_if_active()
        self.cancel_hotkey_capture()
        self._flush_meeting_glossary()
        self._commit_pending_history_limits()
        self._flush_llm_fields()
        self._flush_minutes_fields()
        self.polish_page.hide_revealed_key()

    def closeEvent(self, event) -> None:
        self.on_window_hidden()
        self.cancel_all_downloads()
        super().closeEvent(event)

    def focusNextPrevChild(self, next: bool) -> bool:
        if self._pages.currentIndex() == 0:
            self.general_page.prepare_tab_navigation(next)
        return super().focusNextPrevChild(next)
