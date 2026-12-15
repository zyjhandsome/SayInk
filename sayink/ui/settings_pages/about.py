"""About settings subpage: application updates, configuration summary, and local paths."""

from __future__ import annotations

from datetime import datetime

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtGui import QIcon, QPainter
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from sayink.config import Config, DEFAULT_HOTKEY, VERSION, format_hotkey
from sayink.ui import design_tokens as tok
from sayink.ui import settings_styles
from sayink.ui.dictation_hints import dictation_hints
from sayink.ui.settings_components import (
    SettingsPage,
    ToggleOptionRow,
    _qcolor,
    chain_tab_order,
    group_divider,
    page_header,
    settings_group,
    settings_section,
)
from sayink.ui.settings_pages.general import set_section_visible, without_scroll_jump


class AboutSummaryRow(QWidget):
    """A readable, selectable value beside its label, with an explicit action."""

    def __init__(self, key: str, value: str = "", *, action: str = "", callback=None):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 6, 16, 6)
        lay.setSpacing(12)
        self.key_label = QLabel(key)
        self.key_label.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.key_label, 0, Qt.AlignmentFlag.AlignTop)
        self.value_label = QLabel(value)
        self.value_label.setTextFormat(Qt.TextFormat.PlainText)
        self.value_label.setWordWrap(True)
        self.value_label.setMinimumWidth(0)
        self.value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.value_label.setAccessibleName(key)
        lay.addWidget(self.value_label, 1, Qt.AlignmentFlag.AlignVCenter)
        self.action_button: QPushButton | None = None
        if action:
            self.action_button = QPushButton(action)
            self.action_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.action_button.setAccessibleName(f"{action}：{key}")
            self.action_button.setMinimumHeight(28)
            if callback is not None:
                self.action_button.clicked.connect(callback)
            lay.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.reapply_styles()

    def reapply_styles(self) -> None:
        self.key_label.setStyleSheet(
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_BODY_SM}px;"
            " font-weight: 400; background: transparent;"
        )
        self.key_label.ensurePolished()
        self.key_label.setFixedWidth(max(96, self.key_label.fontMetrics().horizontalAdvance("语音识别模型") + 8))
        value_color = tok.RED if self.property("outputWarning") else tok.TEXT_SEC
        self.value_label.setStyleSheet(
            f"color: {value_color}; font-size: {tok.TYPE_BODY_SM}px;"
            " font-weight: 400; background: transparent;"
        )
        if self.action_button is not None:
            self.action_button.setStyleSheet(
                f"QPushButton {{ color: {tok.ACCENT_TEXT}; background: transparent;"
                f" border: 2px solid transparent; border-radius: {tok.RADIUS_SM}px;"
                f" font-size: {tok.TYPE_FOOTNOTE}px; min-height: 20px; padding: 2px 6px; }}"
                f"QPushButton:hover {{ background: {tok.ROW_HOVER}; }}"
                f"QPushButton:pressed {{ background: {tok.NAV_SELECTED_BG}; }}"
                f"QPushButton:focus {{ border-color: {tok.ACCENT_FOCUS}; }}"
            )


class AboutSettingsPage(SettingsPage):
    """Strongly-typed About settings subpage owning update status, runtime summary, and file locations."""

    update_check_requested = pyqtSignal()
    update_install_requested = pyqtSignal()
    auto_update_toggled = pyqtSignal(bool)
    setting_navigation_requested = pyqtSignal(str, str)
    diagnostics_export_requested = pyqtSignal()
    backup_export_requested = pyqtSignal()
    backup_restore_requested = pyqtSignal()

    # Explicitly typed widget/control fields (eliminating 16 dynamic win._* injections)
    about_info_group: QFrame
    about_info_lay: QVBoxLayout
    about_version_label: QLabel
    about_update_status: QLabel
    about_update_checked_at: QLabel
    about_update_btn: QPushButton
    about_auto_update_row: ToggleOptionRow
    about_runtime_wrap: QFrame
    about_runtime_lay: QVBoxLayout
    about_summary_rows: dict[str, AboutSummaryRow]
    about_backup_title: QLabel
    about_backup_desc: QLabel
    about_backup_status: QLabel
    about_backup_export_btn: QPushButton
    about_backup_restore_btn: QPushButton
    about_diagnostics_title: QLabel
    about_diagnostics_desc: QLabel
    about_diagnostics_status: QLabel
    about_diagnostics_btn: QPushButton
    about_paths_toggle: QPushButton
    about_paths_wrap: QWidget
    about_paths_lay: QVBoxLayout

    def __init__(
        self,
        config: Config | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.add(page_header("关于", "SayInk · 让语音成为文字"))
        self.about_info_group = settings_group()
        self.about_info_lay = QVBoxLayout(self.about_info_group)
        self.about_info_lay.setContentsMargins(0, 0, 0, 0)
        self.about_info_lay.setSpacing(0)

        self.about_version_label = QLabel(f"当前版本 {VERSION}")

        update_row = QWidget()
        update_lay = QHBoxLayout(update_row)
        update_lay.setContentsMargins(16, 12, 16, 12)
        update_lay.setSpacing(12)
        status_lay = QVBoxLayout()
        status_lay.setSpacing(4)
        status_lay.addWidget(self.about_version_label)
        self.about_update_status = QLabel(
            "本次启动尚未检查。自动检查至少隔 24 小时，不自动下载。",
            update_row,
        )
        self.about_update_status.setObjectName("aboutUpdateStatus")
        self.about_update_status.setWordWrap(True)
        self.about_update_status.setTextFormat(Qt.TextFormat.PlainText)
        self.about_update_checked_at = QLabel(update_row)
        self.about_update_checked_at.setWordWrap(True)
        status_lay.addWidget(self.about_update_status)
        status_lay.addWidget(self.about_update_checked_at)
        update_lay.addLayout(status_lay, 1)
        self.about_update_btn = QPushButton("检查更新", update_row)
        self.about_update_btn.setObjectName("aboutUpdateButton")
        self.about_update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.about_update_btn.clicked.connect(self._handle_update_button)
        update_lay.addWidget(self.about_update_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.about_info_lay.addWidget(update_row)
        self.refresh_update_check_time(config)
        self.about_info_lay.addWidget(group_divider())
        self.about_auto_update_row = ToggleOptionRow(
            "自动检查更新", "启动时检查，距上次检查至少 24 小时；不自动下载。",
        )
        self.about_auto_update_row.toggled.connect(self.auto_update_toggled.emit)
        self.about_info_lay.addWidget(self.about_auto_update_row)
        self.add(settings_section("应用与更新", self.about_info_group))

        self.about_runtime_wrap = settings_group()
        self.about_runtime_lay = QVBoxLayout(self.about_runtime_wrap)
        self.about_runtime_lay.setContentsMargins(0, 0, 0, 0)
        self.about_runtime_lay.setSpacing(0)
        self.about_summary_rows = {}
        entries = (
            ("语音识别模型", "管理模型", "engine", ""),
            ("录音快捷键", "修改快捷键", "general", "hotkey"),
            ("音频来源", "调整", "general", "source"),
            ("录制方式", "调整", "general", "mode"),
            ("输出去向", "调整", "general", "output"),
            ("文字润色", "配置润色", "polish", "polish"),
        )
        for index, (key, action, target, focus) in enumerate(entries):
            if index:
                self.about_runtime_lay.addWidget(group_divider())
            row = AboutSummaryRow(
                key,
                action=action,
                callback=(
                    (lambda _checked=False, p=target, f=focus: self.setting_navigation_requested.emit(p, f))
                    if action else None
                ),
            )
            self.about_summary_rows[key] = row
            self.about_runtime_lay.addWidget(row)
        self.add(settings_section("当前配置", self.about_runtime_wrap))

        backup_group = settings_group()
        backup_row = QWidget(backup_group)
        backup_lay = QHBoxLayout(backup_row)
        backup_lay.setContentsMargins(16, 12, 16, 12)
        backup_lay.setSpacing(12)
        backup_text = QVBoxLayout()
        backup_text.setSpacing(4)
        self.about_backup_title = QLabel("本机数据备份与恢复", backup_row)
        self.about_backup_title.setTextFormat(Qt.TextFormat.PlainText)
        self.about_backup_desc = QLabel(
            "备份常规配置、词汇、模板、转写历史与会议成果，含个人笔记。请妥善保管。恢复时保留本机 AI 接口与授权。",
            backup_row,
        )
        self.about_backup_desc.setWordWrap(True)
        self.about_backup_desc.setTextFormat(Qt.TextFormat.PlainText)
        self.about_backup_status = QLabel(backup_row)
        self.about_backup_status.setObjectName("aboutBackupStatus")
        self.about_backup_status.setWordWrap(True)
        self.about_backup_status.setTextFormat(Qt.TextFormat.PlainText)
        self.about_backup_status.hide()
        backup_text.addWidget(self.about_backup_title)
        backup_text.addWidget(self.about_backup_desc)
        backup_text.addWidget(self.about_backup_status)
        backup_lay.addLayout(backup_text, 1)
        backup_btns = QHBoxLayout()
        backup_btns.setContentsMargins(0, 0, 0, 0)
        backup_btns.setSpacing(8)
        self.about_backup_export_btn = QPushButton("导出备份", backup_row)
        self.about_backup_export_btn.setObjectName("aboutBackupExportButton")
        self.about_backup_export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.about_backup_export_btn.clicked.connect(self.backup_export_requested.emit)
        self.about_backup_restore_btn = QPushButton("从备份恢复…", backup_row)
        self.about_backup_restore_btn.setObjectName("aboutBackupRestoreButton")
        self.about_backup_restore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.about_backup_restore_btn.clicked.connect(self.backup_restore_requested.emit)
        backup_btns.addWidget(self.about_backup_export_btn)
        backup_btns.addWidget(self.about_backup_restore_btn)
        backup_lay.addLayout(backup_btns, 0)
        backup_group_lay = QVBoxLayout(backup_group)
        backup_group_lay.setContentsMargins(0, 0, 0, 0)
        backup_group_lay.setSpacing(0)
        backup_group_lay.addWidget(backup_row)
        self.add(settings_section("数据管理", backup_group))

        diag_group = settings_group()
        diag_row = QWidget(diag_group)
        diag_lay = QHBoxLayout(diag_row)
        diag_lay.setContentsMargins(16, 12, 16, 12)
        diag_lay.setSpacing(12)
        diag_text = QVBoxLayout()
        diag_text.setSpacing(4)
        self.about_diagnostics_title = QLabel("导出脱敏诊断包", diag_row)
        self.about_diagnostics_title.setTextFormat(Qt.TextFormat.PlainText)
        self.about_diagnostics_desc = QLabel(
            "打包版本、非敏感配置摘要与脱敏日志（不含密钥与会议正文），便于排查问题。",
            diag_row,
        )
        self.about_diagnostics_desc.setWordWrap(True)
        self.about_diagnostics_desc.setTextFormat(Qt.TextFormat.PlainText)
        self.about_diagnostics_status = QLabel(diag_row)
        self.about_diagnostics_status.setObjectName("aboutDiagnosticsStatus")
        self.about_diagnostics_status.setWordWrap(True)
        self.about_diagnostics_status.setTextFormat(Qt.TextFormat.PlainText)
        self.about_diagnostics_status.hide()
        diag_text.addWidget(self.about_diagnostics_title)
        diag_text.addWidget(self.about_diagnostics_desc)
        diag_text.addWidget(self.about_diagnostics_status)
        diag_lay.addLayout(diag_text, 1)
        self.about_diagnostics_btn = QPushButton("导出诊断包", diag_row)
        self.about_diagnostics_btn.setObjectName("aboutDiagnosticsButton")
        self.about_diagnostics_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.about_diagnostics_btn.clicked.connect(self.diagnostics_export_requested.emit)
        diag_lay.addWidget(self.about_diagnostics_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        diag_group_lay = QVBoxLayout(diag_group)
        diag_group_lay.setContentsMargins(0, 0, 0, 0)
        diag_group_lay.setSpacing(0)
        diag_group_lay.addWidget(diag_row)
        self.add(settings_section("问题排查", diag_group))

        paths_group = settings_group()
        paths_lay = QVBoxLayout(paths_group)
        paths_lay.setContentsMargins(0, 0, 0, 0)
        paths_lay.setSpacing(0)
        self.about_paths_toggle = QPushButton("文件位置")
        self.about_paths_toggle.setObjectName("aboutPathsToggle")
        self.about_paths_toggle.setCheckable(True)
        self.about_paths_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.about_paths_toggle.setMinimumHeight(44)
        self.about_paths_wrap = QWidget()
        self.about_paths_wrap.setObjectName("aboutPaths")
        self.about_paths_lay = QVBoxLayout(self.about_paths_wrap)
        self.about_paths_lay.setContentsMargins(0, 0, 0, 0)
        self.about_paths_lay.setSpacing(0)
        self.about_path_rows: dict[str, AboutSummaryRow] = {}
        for key in ("已下载", "模型目录", "配置文件", "日志目录"):
            self.about_paths_lay.addWidget(group_divider())
            row = AboutSummaryRow(key, "")
            self.about_path_rows[key] = row
            self.about_paths_lay.addWidget(row)

        self.about_paths_toggle.toggled.connect(self.set_paths_expanded)
        self.set_paths_expanded(False)
        paths_lay.addWidget(self.about_paths_toggle)
        paths_lay.addWidget(self.about_paths_wrap)
        self.add(paths_group)

        self.paint_update_row()
        self.set_compact()
        self.set_spacing(16)
        chain_tab_order([
            self.about_update_btn,
            self.about_auto_update_row,
            *(
                row.action_button
                for row in self.about_summary_rows.values()
                if row.action_button is not None
            ),
            self.about_backup_export_btn,
            self.about_backup_restore_btn,
            self.about_diagnostics_btn,
            self.about_paths_toggle,
        ])

    def _handle_update_button(self) -> None:
        if self.about_update_btn.text() == "下载并安装":
            self.update_install_requested.emit()
            return
        self.update_check_requested.emit()

    def set_paths_expanded(self, expanded: bool) -> None:
        def change() -> None:
            set_section_visible(self.about_paths_wrap, expanded)
            self.about_paths_toggle.setAccessibleName("收起文件位置" if expanded else "展开文件位置")
            self.paint_paths_toggle()

        without_scroll_jump(self.about_paths_toggle, change)

    def refresh_update_check_time(self, config: Config | None) -> None:
        stamp = config.get("update.last_check_at", 0) if config is not None else 0
        try:
            when = datetime.fromtimestamp(float(stamp)) if float(stamp or 0) > 0 else None
        except (TypeError, ValueError, OverflowError, OSError):
            when = None
        self.about_update_checked_at.setText(
            f"上次检查：{when:%Y-%m-%d %H:%M}" if when else "尚无检查记录"
        )
        self.about_update_status.setToolTip(
            "启动时若距上次成功检查已满 24 小时才会自动检查，本次启动未检查不代表没有检查记录。"
        )
        self.about_update_checked_at.setVisible(when is not None)

    def paint_paths_toggle(self) -> None:
        btn = self.about_paths_toggle
        btn.setStyleSheet(
            f"QPushButton#aboutPathsToggle {{ color: {tok.TEXT_SEC}; background: transparent;"
            f" border: 2px solid transparent; border-radius: {tok.RADIUS_MD}px;"
            f" font-size: {tok.TYPE_BODY_SM}px; text-align: left; padding: 10px 12px; }}"
            f"QPushButton#aboutPathsToggle:hover {{ background: {tok.ROW_HOVER}; color: {tok.TEXT}; }}"
            f"QPushButton#aboutPathsToggle:pressed {{ background: {tok.NAV_SELECTED_BG}; }}"
            f"QPushButton#aboutPathsToggle:focus {{ border-color: {tok.ACCENT_FOCUS}; }}"
        )
        arrow = QStyle.StandardPixmap.SP_ArrowDown if btn.isChecked() else QStyle.StandardPixmap.SP_ArrowRight
        pixmap = btn.style().standardIcon(arrow).pixmap(QSize(16, 16), btn.devicePixelRatioF())
        painter = QPainter(pixmap)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(pixmap.rect(), _qcolor(tok.TEXT_SEC))
        painter.end()
        btn.setIcon(QIcon(pixmap))
        btn.setIconSize(QSize(16, 16))

    def paint_update_row(self) -> None:
        self.about_version_label.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 400;"
            " background: transparent; border: none; padding: 0;"
        )
        self.about_update_status.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_BODY_SM}px; background: transparent;"
        )
        self.about_update_checked_at.setStyleSheet(
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )
        btn = self.about_update_btn
        btn.setStyleSheet(settings_styles.BTN_GHOST_SM)
        btn.ensurePolished()
        btn.setFixedWidth(max(btn.fontMetrics().horizontalAdvance(t) for t in ("检查更新", "下载并安装")) + 36)
        self.about_backup_title.setStyleSheet(
            f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 700;"
            " background: transparent; border: none; padding: 0;"
        )
        self.about_backup_desc.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )
        bkp_color = tok.RED if self.about_backup_status.property("errorState") else tok.TEXT_DIM
        self.about_backup_status.setStyleSheet(
            f"color: {bkp_color}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )
        for bkp_btn, label_txt in (
            (self.about_backup_export_btn, "导出备份"),
            (self.about_backup_restore_btn, "从备份恢复…"),
        ):
            bkp_btn.setStyleSheet(settings_styles.BTN_GHOST_SM)
            bkp_btn.ensurePolished()
            bkp_btn.setFixedWidth(bkp_btn.fontMetrics().horizontalAdvance(label_txt) + 32)
        self.about_diagnostics_title.setStyleSheet(
            f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 700;"
            " background: transparent; border: none; padding: 0;"
        )
        self.about_diagnostics_desc.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )
        diag_color = tok.RED if self.about_diagnostics_status.property("errorState") else tok.TEXT_DIM
        self.about_diagnostics_status.setStyleSheet(
            f"color: {diag_color}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )
        diag_btn = self.about_diagnostics_btn
        diag_btn.setStyleSheet(settings_styles.BTN_GHOST_SM)
        diag_btn.ensurePolished()
        diag_btn.setFixedWidth(diag_btn.fontMetrics().horizontalAdvance("导出诊断包") + 36)
        self.paint_paths_toggle()

    def set_diagnostics_status(self, text: str, *, error: bool = False) -> None:
        self.about_diagnostics_status.setProperty("errorState", bool(error))
        self.about_diagnostics_status.setText(text)
        self.about_diagnostics_status.setVisible(bool(text))
        diag_color = tok.RED if error else tok.TEXT_DIM
        self.about_diagnostics_status.setStyleSheet(
            f"color: {diag_color}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )

    def set_backup_status(self, text: str, *, error: bool = False) -> None:
        self.about_backup_status.setProperty("errorState", bool(error))
        self.about_backup_status.setText(text)
        self.about_backup_status.setVisible(bool(text))
        bkp_color = tok.RED if error else tok.TEXT_DIM
        self.about_backup_status.setStyleSheet(
            f"color: {bkp_color}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        )

    def apply_theme(self) -> None:
        self.paint_update_row()

    def set_update_status(
        self,
        config: Config | None,
        text: str,
        *,
        action: str = "check",
    ) -> None:
        self.about_update_status.setText(text)
        self.refresh_update_check_time(config)
        if action == "install":
            self.about_update_btn.setText("下载并安装")
            self.about_update_btn.setEnabled(True)
        elif action == "busy":
            self.about_update_btn.setEnabled(False)
        else:
            self.about_update_btn.setText("检查更新")
            self.about_update_btn.setEnabled(True)

    def refresh_runtime_rows(self, config: Config) -> None:
        """Update source / mode / output on About without rescanning models."""
        hints = dictation_hints(config)
        raw_hotkey = str(config.get("hotkey", DEFAULT_HOTKEY) or "")
        hotkey_display = format_hotkey(raw_hotkey) if raw_hotkey else "未绑定"
        for key, value in (
            ("录音快捷键", hotkey_display),
            ("音频来源", hints.source),
            ("录制方式", hints.mode),
            ("输出去向", hints.output),
        ):
            row = self.about_summary_rows.get(key)
            if row is not None:
                row.value_label.setText(value)
        output_row = self.about_summary_rows.get("输出去向")
        if output_row is not None:
            output_row.setProperty("outputWarning", hints.output_warning)
            output_row.reapply_styles()

    def refresh_info(self, config: Config) -> None:
        from sayink.speech_recognizer import (
            AUX_MODEL_REGISTRY,
            MODEL_REGISTRY,
            get_model_info,
            is_model_downloaded,
        )
        from sayink.text_polisher import polish_settings_complete

        active_id = config.get("stt.model_id", "")
        ai = get_model_info(active_id)
        active_name = ai["name"] if ai else "未选择"

        seen_ids: set[str] = set()
        downloaded = []
        for m in (*MODEL_REGISTRY, *AUX_MODEL_REGISTRY):
            mid = m["id"]
            if mid not in seen_ids and is_model_downloaded(mid):
                seen_ids.add(mid)
                downloaded.append(m)
        total_mb = sum(m["size_mb"] for m in downloaded)

        llm_enabled = config.get("llm.enabled", False)
        llm_configured = polish_settings_complete(
            config.get("llm.api_url", ""),
            config.get("llm.api_key", ""),
            config.get("llm.model_name", ""),
        )
        hints = dictation_hints(config)
        raw_hotkey = str(config.get("hotkey", DEFAULT_HOTKEY) or "")
        hotkey_display = format_hotkey(raw_hotkey) if raw_hotkey else "未绑定"
        runtime_items = [
            ("语音识别模型", active_name),
            ("录音快捷键", hotkey_display),
            ("音频来源", hints.source),
            ("录制方式", hints.mode),
            ("输出去向", hints.output),
            (
                "文字润色",
                "已开启 · 待验证"
                if llm_enabled and llm_configured
                else "已开启 · 未配置"
                if llm_enabled
                else "已关闭",
            ),
        ]
        for key, val in runtime_items:
            self.about_summary_rows[key].value_label.setText(val)
        output_row = self.about_summary_rows["输出去向"]
        output_row.setProperty("outputWarning", hints.output_warning)
        output_row.reapply_styles()

        path_items = [
            ("已下载", f"{len(downloaded)} 个 · 约 {total_mb} MB"),
            ("模型目录", str(config.models_dir)),
            ("配置文件", str(config.config_dir / "config.json")),
            ("日志目录", str(config.config_dir / "logs")),
        ]
        for key, val in path_items:
            row = self.about_path_rows[key]
            row.value_label.setText(val)
            row.value_label.setToolTip(val)

    def load_config(self, config: Config) -> None:
        self.about_auto_update_row.setChecked(bool(config.get("update.auto_check", True)))
        self.refresh_update_check_time(config)


def build_about_page(
    _owner: object = None,
    *,
    config: Config | None = None,
    parent: QWidget | None = None,
) -> AboutSettingsPage:
    """Construct a typed ``AboutSettingsPage`` without mutating external window state."""
    resolved_cfg = _owner if isinstance(_owner, Config) else config
    return AboutSettingsPage(config=resolved_cfg, parent=parent)
