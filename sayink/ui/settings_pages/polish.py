"""AI service settings subpage: shared LLM connection, dictation polish, and meeting minutes."""

from __future__ import annotations

from PyQt6.QtCore import QSignalBlocker, QSize, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QFontMetrics, QIcon, QPainter
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from sayink.config import Config
from sayink.text_polisher import (
    APP_STYLE_PRESETS,
    LLM_MODE_CORRECT,
    LLM_MODE_POLISH,
    API_ADDRESS_HINT,
    api_key_required,
    custom_prompt_or_empty,
    format_app_presets_editor,
    normalize_llm_mode,
    parse_app_presets_editor,
    parse_proxy_bypass_suffixes,
    prompt_config_key,
)
from sayink.ui import design_tokens as tok
from sayink.ui import settings_styles
from sayink.ui.minutes_templates import MinutesTemplatesDialog, populate_template_combo
from sayink.ui.settings_components import (
    ElidedComboBox,
    SettingsPage,
    ToggleOptionRow,
    _qcolor,
    chain_tab_order,
    device_selection_link,
    footnote,
    group_divider,
    inline_action_row,
    labeled_row,
    page_header,
    paint_device_selection_link,
    polish_preview_content,
    settings_group,
    settings_section,
    stacked_field_row,
)
from sayink.ui.settings_pages.general import (
    _ghost_button,
    set_combo_by_data,
    set_section_visible,
    without_scroll_jump,
)

LLM_ACTION_LABELS = ("显示", "隐藏", "测试连接", "测试中…", "恢复默认", "管理模板")

LLM_MODE_HINT = (
    "润色：去掉口语赘词、补标点、理顺语序。"
    "纠错：只改同音错别字和「自定义词汇」里的术语写法，其余一字不动，改动过大时回退原文"
)


def llm_action_button_width() -> int:
    font = QFont(tok.UI_FONT_FAMILY)
    font.setPixelSize(tok.TYPE_BODY_SM)
    widest = max(QFontMetrics(font).horizontalAdvance(label) for label in LLM_ACTION_LABELS)
    return widest + tok.CONTROL_BTN_SM_PAD_H * 2 + 8


def _lock_single_line_width(label: QLabel) -> None:
    """Keep a short status as wide as its own text.

    ``footnote()`` turns wrapping on. In a horizontal row that hint collapses
    at 200% scaling, so 「系统」 breaks while empty space sits to the right.
    """
    font = QFont(tok.UI_FONT_FAMILY)
    font.setPixelSize(tok.TYPE_FOOTNOTE)
    label.setMinimumWidth(QFontMetrics(font).horizontalAdvance(label.text()) + tok.SPACE_XS)
    label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)


def _status_label() -> QLabel:
    label = QLabel("")
    label.setWordWrap(True)
    label.setStyleSheet(
        f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px;"
        f" background: transparent; padding: 0 16px 12px 16px;"
    )
    return label


class PolishSettingsPage(SettingsPage):
    """Strongly-typed AI Service / Polish settings subpage owning connection, polish, and minutes controls."""

    llm_enable_toggled = pyqtSignal(bool)
    llm_mode_changed = pyqtSignal(int)
    llm_fields_edited = pyqtSignal()
    llm_url_editing_finished = pyqtSignal()
    app_presets_edited = pyqtSignal()
    prompt_reset_requested = pyqtSignal()
    llm_test_requested = pyqtSignal()
    minutes_fields_edited = pyqtSignal()
    minutes_test_requested = pyqtSignal()
    minutes_auto_toggled = pyqtSignal(bool)
    minutes_send_notes_toggled = pyqtSignal(bool)
    minutes_auto_reset_requested = pyqtSignal()
    manage_templates_requested = pyqtSignal()
    proxy_settings_requested = pyqtSignal()
    secret_retry_migration_requested = pyqtSignal()
    secret_clear_legacy_requested = pyqtSignal()

    # Explicitly typed widget/control fields (eliminating 23 dynamic win._* injections)
    llm_url_edit: QLineEdit
    llm_key_edit: QLineEdit
    llm_key_toggle: QPushButton
    llm_model_edit: QLineEdit
    llm_test_btn: QPushButton
    llm_test_status: QLabel
    secret_recovery_row: QWidget
    secret_retry_btn: QPushButton
    secret_clear_file_btn: QPushButton
    proxy_summary_label: QLabel
    proxy_jump_btn: QPushButton
    llm_connection_section: QWidget
    llm_enable_row: ToggleOptionRow
    llm_preview_divider: QWidget
    llm_preview_card: QWidget
    llm_prompt_container: QWidget
    llm_mode_combo: ElidedComboBox
    prompt_reset_btn: QPushButton
    llm_prompt_edit: QTextEdit
    app_preset_app_edit: QLineEdit
    app_preset_combo: ElidedComboBox
    app_preset_add_btn: QPushButton
    app_presets_edit: QTextEdit
    app_presets_status: QLabel
    app_presets_timer: QTimer
    llm_prompt_timer: QTimer
    llm_prompt_mode: str
    minutes_model_edit: QLineEdit
    minutes_test_btn: QPushButton
    minutes_test_status: QLabel
    minutes_template_combo: ElidedComboBox
    minutes_manage_btn: QPushButton
    minutes_language_combo: ElidedComboBox
    minutes_auto_row: ToggleOptionRow
    minutes_send_notes_row: ToggleOptionRow
    minutes_advanced_toggle: QPushButton
    minutes_advanced_wrap: QWidget
    minutes_max_output_spin: QSpinBox
    minutes_context_spin: QSpinBox
    minutes_disable_thinking_row: ToggleOptionRow
    minutes_auto_reset_btn: QPushButton
    polish_tab_chain: list[QWidget]

    def __init__(
        self,
        config: Config | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.llm_prompt_mode = LLM_MODE_POLISH

        self.add(page_header(
            "AI 服务",
            "接入一个大模型接口，用于转写润色和会议纪要。两项功能共用下方的接口配置，可分别开启。",
        ))
        self.add(self._build_connection_section())
        self.add(footnote(
            "支持 OpenAI、DeepSeek、通义千问、Ollama 等 OpenAI 兼容接口。\n"
            + API_ADDRESS_HINT
            + "\n明文 HTTP 会传输密钥和转写内容。"
        ))
        self.add(self._build_polish_section())
        self.add(self._build_minutes_section(config))

        self.llm_url_edit.editingFinished.connect(self.llm_fields_edited.emit)
        self.llm_url_edit.editingFinished.connect(self.llm_url_editing_finished.emit)
        self.llm_key_edit.editingFinished.connect(self.llm_fields_edited.emit)
        self.llm_model_edit.editingFinished.connect(self.llm_fields_edited.emit)
        self.llm_prompt_timer = QTimer(self)
        self.llm_prompt_timer.setSingleShot(True)
        self.llm_prompt_timer.timeout.connect(self.llm_fields_edited.emit)
        self.llm_prompt_edit.textChanged.connect(
            lambda: self.llm_prompt_timer.start(600)
        )
        self.llm_prompt_edit.setTabChangesFocus(True)
        self.app_presets_timer = QTimer(self)
        self.app_presets_timer.setSingleShot(True)
        self.app_presets_timer.timeout.connect(self.app_presets_edited.emit)
        self.app_presets_edit.textChanged.connect(
            lambda: self.app_presets_timer.start(500)
        )
        self.app_presets_edit.setTabChangesFocus(True)
        self.sync_proxy_summary(config)
        self.polish_tab_chain = [
            self.llm_url_edit,
            self.llm_key_edit,
            self.llm_key_toggle,
            self.llm_model_edit,
            self.llm_test_btn,
            self.proxy_jump_btn,
            self.llm_enable_row,
            self.llm_mode_combo,
            self.prompt_reset_btn,
            self.llm_prompt_edit,
            self.minutes_model_edit,
            self.minutes_test_btn,
            self.minutes_template_combo,
            self.minutes_manage_btn,
            self.minutes_language_combo,
            self.minutes_auto_row,
            self.minutes_auto_reset_btn,
        ]
        chain_tab_order(self.polish_tab_chain)

    def _build_connection_section(self) -> QWidget:
        conn_group = settings_group()
        conn_lay = QVBoxLayout(conn_group)
        conn_lay.setContentsMargins(0, 0, 0, 0)
        conn_lay.setSpacing(0)
        self.llm_url_edit = QLineEdit()
        self.llm_url_edit.setAccessibleName("接口地址")
        self.llm_url_edit.setPlaceholderText("例如：https://api.deepseek.com/v1")
        self.llm_url_edit.setMinimumHeight(36)
        conn_lay.addWidget(stacked_field_row("接口地址", self.llm_url_edit))

        key_wrap = QWidget()
        key_row = QHBoxLayout(key_wrap)
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.setSpacing(8)
        self.llm_key_edit = QLineEdit()
        self.llm_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.llm_key_edit.setAccessibleName("API 密钥")
        self.llm_key_edit.setPlaceholderText("例如：sk-…（本机或局域网服务可留空）")
        self.llm_key_edit.setMinimumHeight(36)
        self.llm_key_toggle = QPushButton("显示")
        self.style_action_button(self.llm_key_toggle)
        self.llm_key_toggle.setCheckable(True)
        self.llm_key_toggle.toggled.connect(self.toggle_key_visibility)
        self.paint_key_toggle()
        key_row.addWidget(self.llm_key_edit, 1)
        key_row.addWidget(self.llm_key_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        conn_lay.addWidget(group_divider())
        conn_lay.addWidget(stacked_field_row("API 密钥", key_wrap))

        model_wrap = QWidget()
        model_row = QHBoxLayout(model_wrap)
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(8)
        self.llm_model_edit = QLineEdit()
        self.llm_model_edit.setAccessibleName("模型名称")
        self.llm_model_edit.setPlaceholderText("例如：deepseek-flash")
        self.llm_model_edit.setMinimumHeight(36)
        self.llm_test_btn = QPushButton("测试连接")
        self.style_action_button(self.llm_test_btn)
        self.llm_test_btn.setProperty("viBtn", "accentSm")
        self.llm_test_btn.setStyleSheet(settings_styles.BTN_ACCENT_SM)
        self.llm_test_btn.clicked.connect(self.llm_test_requested.emit)
        model_row.addWidget(self.llm_model_edit, 1)
        model_row.addWidget(self.llm_test_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        conn_lay.addWidget(group_divider())
        conn_lay.addWidget(stacked_field_row("模型名称", model_wrap))
        self.llm_test_status = _status_label()
        conn_lay.addWidget(self.llm_test_status)

        self.secret_recovery_row = QWidget()
        sec_lay = QHBoxLayout(self.secret_recovery_row)
        sec_lay.setContentsMargins(16, 0, 16, 10)
        sec_lay.setSpacing(8)
        self.secret_retry_btn = _ghost_button(
            "重试存入凭据管理器",
            self.secret_retry_migration_requested.emit,
            tooltip="重新尝试将当前 API 密钥写入 Windows 凭据管理器，并在成功后清理配置文件中的旧明文",
        )
        self.secret_clear_file_btn = _ghost_button(
            "清理配置文件明文",
            self.secret_clear_legacy_requested.emit,
            tooltip="从 config.json 中移除遗留的明文 API 密钥（本次运行内存中的密钥保持有效）",
        )
        sec_lay.addWidget(self.secret_retry_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        sec_lay.addWidget(self.secret_clear_file_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        sec_lay.addStretch(1)
        self.secret_recovery_row.hide()
        conn_lay.addWidget(self.secret_recovery_row)

        proxy_row = QWidget()
        proxy_lay = QHBoxLayout(proxy_row)
        proxy_lay.setContentsMargins(16, 0, 16, 12)
        proxy_lay.setSpacing(8)
        self.proxy_summary_label = footnote("当前网络代理：使用系统 / 环境代理")
        self.proxy_summary_label.setWordWrap(False)
        _lock_single_line_width(self.proxy_summary_label)
        self.proxy_jump_btn = device_selection_link("网络代理设置")
        self.proxy_jump_btn.setCheckable(False)
        self.proxy_jump_btn.setAccessibleName("前往网络代理设置")
        self.proxy_jump_btn.setToolTip("若内网接口或本机代理导致连接超时，可前往通用页切换直连或配置直连后缀")
        self.proxy_jump_btn.clicked.connect(self.proxy_settings_requested.emit)
        proxy_lay.addWidget(self.proxy_summary_label, 0, Qt.AlignmentFlag.AlignVCenter)
        proxy_lay.addWidget(self.proxy_jump_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        proxy_lay.addStretch(1)
        conn_lay.addWidget(proxy_row)

        self.llm_connection_section = settings_section("接口配置", conn_group)
        return self.llm_connection_section

    def _build_polish_section(self) -> QWidget:
        wrap = QWidget()
        lay = QVBoxLayout(wrap)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        polish_card = settings_group()
        polish_card_lay = QVBoxLayout(polish_card)
        polish_card_lay.setContentsMargins(0, 0, 0, 0)
        polish_card_lay.setSpacing(0)
        self.llm_enable_row = ToggleOptionRow(
            "启用文字润色",
            "关闭时直接输出原文；开启后，会将口述文本、自定义词汇及同窗口近期上下文发送至上方配置的服务（绑定「直出原文」的应用除外）",
        )
        self.llm_enable_row.toggled.connect(self._handle_enable_toggled)
        polish_card_lay.addWidget(self.llm_enable_row)
        self.llm_preview_divider = group_divider()
        polish_card_lay.addWidget(self.llm_preview_divider)
        self.llm_preview_card = polish_preview_content()
        polish_card_lay.addWidget(self.llm_preview_card)
        lay.addWidget(settings_section("文字润色", polish_card))

        self.llm_prompt_container = QWidget()
        p_lay = QVBoxLayout(self.llm_prompt_container)
        p_lay.setContentsMargins(0, 0, 0, 0)
        p_lay.setSpacing(10)
        mode_group = settings_group()
        mode_lay = QVBoxLayout(mode_group)
        mode_lay.setContentsMargins(0, 0, 0, 0)
        mode_lay.setSpacing(0)
        self.llm_mode_combo = ElidedComboBox()
        self.llm_mode_combo.setAccessibleName("处理方式")
        self.llm_mode_combo.addItem("润色", LLM_MODE_POLISH)
        self.llm_mode_combo.addItem("纠错", LLM_MODE_CORRECT)
        self.llm_mode_combo.currentIndexChanged.connect(self._handle_mode_changed)
        mode_lay.addWidget(labeled_row("处理方式", self.llm_mode_combo, LLM_MODE_HINT))
        p_lay.addWidget(settings_section("", mode_group))
        prompt_group = settings_group()
        prompt_lay = QVBoxLayout(prompt_group)
        prompt_lay.setContentsMargins(16, 12, 16, 12)
        prompt_lay.setSpacing(8)
        prompt_head = QHBoxLayout()
        prompt_head.setContentsMargins(0, 0, 0, 0)
        prompt_head.setSpacing(8)
        prompt_head.addStretch(1)
        self.prompt_reset_btn = QPushButton("恢复默认")
        self.style_action_button(self.prompt_reset_btn)
        self.prompt_reset_btn.clicked.connect(self.prompt_reset_requested.emit)
        prompt_head.addWidget(self.prompt_reset_btn)
        prompt_lay.addLayout(prompt_head)
        self.llm_prompt_edit = QTextEdit()
        self.llm_prompt_edit.setAccessibleName("润色提示词")
        self.llm_prompt_edit.setFixedHeight(128)
        self.paint_prompt_edit()
        self.llm_prompt_edit.setPlaceholderText("留空则使用所选处理方式的内置提示词")
        prompt_lay.addWidget(self.llm_prompt_edit)
        p_lay.addWidget(settings_section("提示词", prompt_group))
        p_lay.addWidget(self._build_app_presets_section())
        lay.addWidget(self.llm_prompt_container)
        return wrap

    def _build_app_presets_section(self) -> QWidget:
        group = settings_group()
        g_lay = QVBoxLayout(group)
        g_lay.setContentsMargins(16, 12, 16, 12)
        g_lay.setSpacing(8)

        quick_row = QHBoxLayout()
        quick_row.setContentsMargins(0, 0, 0, 0)
        quick_row.setSpacing(8)
        self.app_preset_app_edit = QLineEdit()
        self.app_preset_app_edit.setAccessibleName("目标应用进程名")
        self.app_preset_app_edit.setPlaceholderText("进程名，如 WeChat.exe、Code.exe")
        self.app_preset_app_edit.setMinimumHeight(34)
        self.app_preset_combo = ElidedComboBox()
        self.app_preset_combo.setAccessibleName("润色预设风格")
        for preset_id, (label, _inst) in APP_STYLE_PRESETS.items():
            self.app_preset_combo.addItem(label, preset_id)
        self.app_preset_add_btn = QPushButton("添加规则")
        self.style_action_button(self.app_preset_add_btn)
        self.app_preset_add_btn.clicked.connect(self._append_quick_app_preset)
        quick_row.addWidget(self.app_preset_app_edit, 2)
        quick_row.addWidget(self.app_preset_combo, 1)
        quick_row.addWidget(self.app_preset_add_btn, 0)
        g_lay.addLayout(quick_row)

        self.app_presets_edit = QTextEdit()
        self.app_presets_edit.setAccessibleName("按应用润色规则")
        self.app_presets_edit.setFixedHeight(88)
        self.app_presets_edit.setPlaceholderText(
            "每行一条「进程名=预设」，例如：\nWeChat.exe=聊天口语\nCode.exe=代码终端\nwt.exe=直出原文"
        )
        g_lay.addWidget(self.app_presets_edit)
        g_lay.addWidget(
            footnote(
                "仅对你主动绑定的软件生效，未绑定的软件保持默认处理方式，绝不自动乱猜；"
                "命中规则时转写条会明示当前生效的预设名称。"
            )
        )
        self.app_presets_status = _status_label()
        self.app_presets_status.hide()
        g_lay.addWidget(self.app_presets_status)
        self.paint_app_presets_edit()
        return settings_section("按应用切换预设（可选）", group)

    def _append_quick_app_preset(self) -> None:
        app_name = self.app_preset_app_edit.text().strip()
        if not app_name:
            return
        label = self.app_preset_combo.currentText().strip()
        existing = self.app_presets_edit.toPlainText().strip()
        line = f"{app_name}={label}"
        self.app_presets_edit.setPlainText(f"{existing}\n{line}".strip() if existing else line)
        self.app_preset_app_edit.clear()
        self.app_presets_timer.stop()
        self.app_presets_edited.emit()

    def paint_app_presets_edit(self) -> None:
        self.app_presets_edit.setStyleSheet(f"""
            QTextEdit {{
                background: {tok.INPUT_BG}; color: {tok.TEXT};
                border: 1px solid {tok.HAIRLINE}; border-radius: {tok.RADIUS_MD}px;
                padding: 8px 12px; font-size: {tok.TYPE_BODY_SM}px; font-family: {tok.FONT};
            }}
            QTextEdit:focus {{
                border: 2px solid {tok.ACCENT_FOCUS};
                padding: 7px 11px;
            }}
        """)

    def parse_app_presets(self) -> tuple[list[dict[str, str]], str]:
        return parse_app_presets_editor(self.app_presets_edit.toPlainText())

    def _build_minutes_section(self, config: Config | None) -> QWidget:
        group = settings_group()
        lay = QVBoxLayout(group)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        model_wrap = QWidget()
        model_row = QHBoxLayout(model_wrap)
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(8)
        self.minutes_model_edit = QLineEdit()
        self.minutes_model_edit.setAccessibleName("纪要模型名称")
        self.minutes_model_edit.setPlaceholderText("留空则与上方模型相同；长会议建议用更大的模型")
        self.minutes_model_edit.setMinimumHeight(36)
        self.minutes_model_edit.editingFinished.connect(self.minutes_fields_edited.emit)
        self.minutes_test_btn = QPushButton("测试连接")
        self.minutes_test_btn.setAccessibleName("测试纪要模型")
        self.minutes_test_btn.setToolTip("模型名称留空时，用上方的接口模型测试。文字润色关闭也可以测。")
        self.style_action_button(self.minutes_test_btn)
        self.minutes_test_btn.clicked.connect(self.minutes_test_requested.emit)
        model_row.addWidget(self.minutes_model_edit, 1)
        model_row.addWidget(self.minutes_test_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(stacked_field_row(
            "纪要模型名称",
            model_wrap,
            "接口地址与密钥用上方「接口配置」；生成纪要不需要开启「文字润色」",
        ))
        self.minutes_test_status = _status_label()
        self.minutes_test_status.hide()
        lay.addWidget(self.minutes_test_status)
        lay.addWidget(group_divider())
        self.minutes_template_combo = ElidedComboBox()
        self.minutes_template_combo.setAccessibleName("默认会议模板")
        if config is not None:
            populate_template_combo(self.minutes_template_combo, config)
        self.minutes_template_combo.currentIndexChanged.connect(
            lambda _idx=0: self.minutes_fields_edited.emit()
        )
        self.minutes_manage_btn = QPushButton("管理模板")
        self.style_action_button(self.minutes_manage_btn)
        self.minutes_manage_btn.clicked.connect(self.manage_templates_requested.emit)
        template_wrap = QWidget()
        template_row = QHBoxLayout(template_wrap)
        template_row.setContentsMargins(0, 0, 0, 0)
        template_row.setSpacing(8)
        template_row.addWidget(self.minutes_template_combo, 1)
        template_row.addWidget(self.minutes_manage_btn)
        lay.addWidget(stacked_field_row("默认模板", template_wrap, "生成时可在会议页临时更换；管理模板可新建或复制后修改"))
        lay.addWidget(group_divider())
        self.minutes_language_combo = ElidedComboBox()
        self.minutes_language_combo.setAccessibleName("纪要输出语言")
        self.minutes_language_combo.setToolTip("适用于会议纪要；原文精整始终保留原文语言和中外文混用。")
        for key, label in (("auto", "与会议语言相同"), ("zh", "中文"), ("en", "English"), ("ja", "日本語")):
            self.minutes_language_combo.addItem(label, key)
        self.minutes_language_combo.currentIndexChanged.connect(
            lambda _idx=0: self.minutes_fields_edited.emit()
        )
        lay.addWidget(labeled_row("纪要语言", self.minutes_language_combo))
        lay.addWidget(group_divider())
        self.minutes_auto_row = ToggleOptionRow(
            "会议结束后自动生成纪要",
            "用默认模板在后台生成，连续多场按顺序排队；会将完整文字稿、会议标题、参会人、议程、标记、自定义词汇与说话人称呼发送到上方配置的服务（不发送音频）。发送「我的笔记」需开启下方开关并确认该服务的发送范围。",
        )
        self.minutes_auto_row.toggled.connect(self.minutes_auto_toggled.emit)
        lay.addWidget(self.minutes_auto_row)
        self.minutes_send_notes_row = ToggleOptionRow(
            "向远端模型发送「我的笔记」",
            "关闭后，排队中的远端任务也不会上传笔记。开启后需按服务确认，仅影响新任务。本机模型不受影响。",
        )
        self.minutes_send_notes_row.toggled.connect(self.minutes_send_notes_toggled.emit)
        lay.addWidget(self.minutes_send_notes_row)
        lay.addWidget(group_divider())
        self.minutes_advanced_toggle = QPushButton("高级预算与思考设置")
        self.minutes_advanced_toggle.setObjectName("minutesAdvancedToggle")
        self.minutes_advanced_toggle.setCheckable(True)
        self.minutes_advanced_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.minutes_advanced_toggle.setMinimumHeight(44)
        self.minutes_advanced_wrap = QWidget()
        self.minutes_advanced_wrap.setObjectName("minutesAdvanced")
        adv_lay = QVBoxLayout(self.minutes_advanced_wrap)
        adv_lay.setContentsMargins(0, 0, 0, 0)
        adv_lay.setSpacing(0)
        self.minutes_max_output_spin = QSpinBox()
        self.minutes_max_output_spin.setAccessibleName("单次输出上限")
        self.minutes_max_output_spin.setRange(1024, 32768)
        self.minutes_max_output_spin.setSingleStep(1024)
        self.minutes_max_output_spin.setSuffix(" tokens")
        self.minutes_max_output_spin.setValue(4096)
        self.minutes_max_output_spin.setToolTip("默认 4096；遇到长段截断或使用推理模型时可调大。")
        self.minutes_max_output_spin.valueChanged.connect(lambda _v=0: self.minutes_fields_edited.emit())
        adv_lay.addWidget(group_divider())
        adv_lay.addWidget(labeled_row("单次输出上限", self.minutes_max_output_spin))
        self.minutes_context_spin = QSpinBox()
        self.minutes_context_spin.setAccessibleName("上下文窗口")
        self.minutes_context_spin.setRange(8192, 262144)
        self.minutes_context_spin.setSingleStep(4096)
        self.minutes_context_spin.setSuffix(" tokens")
        self.minutes_context_spin.setValue(32768)
        self.minutes_context_spin.setToolTip("默认 32768；需大于「单次输出上限」，程序会按此控制每次发送的分段长度。")
        self.minutes_context_spin.valueChanged.connect(lambda _v=0: self.minutes_fields_edited.emit())
        adv_lay.addWidget(group_divider())
        adv_lay.addWidget(labeled_row("上下文窗口", self.minutes_context_spin))
        adv_lay.addWidget(group_divider())
        self.minutes_disable_thinking_row = ToggleOptionRow(
            "尝试关闭模型思考模式",
            "开启后，纪要和原文精整从首次请求就尝试关闭思考。未开启时，原文精整若因思考耗尽输出额度，也会尝试关闭。接口不支持时自动回退。",
        )
        self.minutes_disable_thinking_row.toggled.connect(lambda _checked=False: self.minutes_fields_edited.emit())
        adv_lay.addWidget(self.minutes_disable_thinking_row)
        self.minutes_advanced_toggle.toggled.connect(self.set_minutes_advanced_expanded)
        self.set_minutes_advanced_expanded(False)
        lay.addWidget(self.minutes_advanced_toggle)
        lay.addWidget(self.minutes_advanced_wrap)
        self.minutes_auto_reset_btn = _ghost_button(
            "自动纪要恢复默认",
            self.minutes_auto_reset_requested.emit,
            tooltip="仅关闭会后自动生成纪要，不改变接口、密钥、纪要模板和已确认的远程地址",
        )
        lay.addWidget(inline_action_row(self.minutes_auto_reset_btn))
        return settings_section("会议纪要", group)

    # ── Page-owned UI & state helpers ──────────────────────

    def _handle_enable_toggled(self, enabled: bool) -> None:
        self.set_prompt_section_visible(enabled)
        self.llm_enable_toggled.emit(enabled)

    def _handle_mode_changed(self, index: int) -> None:
        self.sync_mode_preview()
        self.llm_mode_changed.emit(index)

    def style_action_button(self, btn: QPushButton) -> None:
        """Shared metrics so polish actions share one right-edge column."""
        btn.setProperty("viBtn", "ghostSm")
        btn.setAutoDefault(False)
        btn.setDefault(False)
        btn.setFixedWidth(llm_action_button_width())
        btn.setMinimumHeight(32)
        btn.setStyleSheet(settings_styles.BTN_GHOST_SM)

    def toggle_key_visibility(self, visible: bool) -> None:
        self.llm_key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )
        self.llm_key_toggle.setText("隐藏" if visible else "显示")
        self.llm_key_toggle.setProperty("viBtn", "accentSm" if visible else "ghostSm")
        self.paint_key_toggle()

    def paint_key_toggle(self) -> None:
        visible = self.llm_key_toggle.isChecked()
        self.llm_key_toggle.setToolTip("当前正在显示密钥，点击隐藏" if visible else "点击显示密钥")
        self.llm_key_toggle.setAccessibleName("隐藏 API 密钥" if visible else "显示 API 密钥")
        self.llm_key_toggle.setStyleSheet(
            settings_styles.BTN_ACCENT_SM if visible else settings_styles.BTN_GHOST_SM
        )

    def paint_prompt_edit(self) -> None:
        self.llm_prompt_edit.setStyleSheet(f"""
            QTextEdit {{
                background: {tok.INPUT_BG}; color: {tok.TEXT};
                border: 1px solid {tok.HAIRLINE}; border-radius: {tok.RADIUS_MD}px;
                padding: 10px 12px; font-size: {tok.TYPE_BODY_SM}px; font-family: {tok.FONT};
            }}
            QTextEdit:focus {{
                border: 2px solid {tok.ACCENT_FOCUS};
                padding: 9px 11px;
            }}
        """)

    def paint_status_label(self, label: QLabel) -> None:
        tone = label.property("viTone") or "idle"
        if tone == "ok":
            color, bg, weight, pad = tok.GREEN_TEXT, tok.GREEN_BG, 700, "8px 16px"
        elif tone == "error":
            color, bg, weight, pad = tok.RED_TEXT, tok.RED_BG, 700, "8px 16px"
        elif tone == "busy":
            color, bg, weight, pad = tok.TEXT, tok.SURFACE_PEARL, 700, "8px 16px"
        else:
            color, bg, weight, pad = tok.TEXT_SEC, "transparent", 400, "0 16px 12px 16px"
        label.setStyleSheet(
            f"color: {color}; background: {bg}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" font-weight: {weight}; border-radius: 6px; padding: {pad};"
        )

    def sync_secret_recovery_actions(self, *, show_retry: bool, show_clear_file: bool) -> None:
        self.secret_retry_btn.setVisible(bool(show_retry))
        self.secret_clear_file_btn.setVisible(bool(show_clear_file))
        self.secret_recovery_row.setVisible(bool(show_retry or show_clear_file))

    def sync_proxy_summary(self, config: Config | None) -> None:
        mode = str(config.get("llm.proxy_mode", "system") or "system") if config is not None else "system"
        if mode in ("direct", "none"):
            self.proxy_summary_label.setText("当前网络代理：直连（不使用代理）")
        else:
            self.proxy_summary_label.setText("当前网络代理：使用系统 / 环境代理")
        _lock_single_line_width(self.proxy_summary_label)

    def set_status(
        self,
        label: QLabel,
        text: str,
        tone: str,
        *,
        proxy_suffix_raw: str = "",
    ) -> None:
        if label is self.llm_test_status and proxy_suffix_raw:
            _valid, ignored = parse_proxy_bypass_suffixes(proxy_suffix_raw)
            if ignored:
                note = "这些直连后缀不会生效：" + "、".join(ignored)
                if note not in text:
                    text = f"{text} {note}".strip()
        label.setProperty("viTone", tone)
        label.setText(text)
        self.paint_status_label(label)

    def apply_theme(self) -> None:
        self.paint_prompt_edit()
        self.paint_app_presets_edit()
        self.paint_status_label(self.llm_test_status)
        self.paint_status_label(self.minutes_test_status)
        self.paint_status_label(self.app_presets_status)
        self.paint_key_toggle()
        self.paint_minutes_advanced_toggle()
        paint_device_selection_link(self.proxy_jump_btn)
        _lock_single_line_width(self.proxy_summary_label)

    def set_minutes_advanced_expanded(self, expanded: bool) -> None:
        def change() -> None:
            # Programmatic opens must also flip the toggle, or its arrow keeps pointing right.
            if self.minutes_advanced_toggle.isCheckable() and self.minutes_advanced_toggle.isChecked() != expanded:
                blocked = self.minutes_advanced_toggle.blockSignals(True)
                try:
                    self.minutes_advanced_toggle.setChecked(expanded)
                finally:
                    self.minutes_advanced_toggle.blockSignals(blocked)
            set_section_visible(self.minutes_advanced_wrap, expanded)
            self.minutes_advanced_toggle.setAccessibleName(
                "收起高级预算与思考设置" if expanded else "展开高级预算与思考设置"
            )
            self.paint_minutes_advanced_toggle()

        without_scroll_jump(self.minutes_advanced_toggle, change)

    def paint_minutes_advanced_toggle(self) -> None:
        btn = self.minutes_advanced_toggle
        btn.setStyleSheet(
            f"QPushButton#minutesAdvancedToggle {{ color: {tok.TEXT_SEC}; background: transparent;"
            f" border: 2px solid transparent; border-radius: {tok.RADIUS_MD}px;"
            f" font-size: {tok.TYPE_BODY_SM}px; text-align: left; padding: 10px 12px; }}"
            f"QPushButton#minutesAdvancedToggle:hover {{ background: {tok.ROW_HOVER}; color: {tok.TEXT}; }}"
            f"QPushButton#minutesAdvancedToggle:pressed {{ background: {tok.NAV_SELECTED_BG}; }}"
            f"QPushButton#minutesAdvancedToggle:focus {{ border-color: {tok.ACCENT_FOCUS}; }}"
        )
        arrow = QStyle.StandardPixmap.SP_ArrowDown if btn.isChecked() else QStyle.StandardPixmap.SP_ArrowRight
        pixmap = btn.style().standardIcon(arrow).pixmap(QSize(16, 16), btn.devicePixelRatioF())
        painter = QPainter(pixmap)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(pixmap.rect(), _qcolor(tok.TEXT_SEC))
        painter.end()
        btn.setIcon(QIcon(pixmap))
        btn.setIconSize(QSize(16, 16))

    def hide_revealed_key(self) -> None:
        if self.llm_key_toggle.isChecked():
            self.llm_key_toggle.setChecked(False)

    def set_prompt_section_visible(self, enabled: bool) -> None:
        without_scroll_jump(
            self.llm_enable_row,
            lambda: set_section_visible(self.llm_prompt_container, enabled),
        )

    def selected_mode(self) -> str:
        return normalize_llm_mode(self.llm_mode_combo.currentData())

    def sync_mode_preview(self) -> str:
        mode = self.selected_mode()
        show_mode = getattr(self.llm_preview_card, "show_mode", None)
        if callable(show_mode):
            show_mode(mode)
        return mode

    def load_prompt_for_mode(self, config: Config, mode: str) -> None:
        self.llm_prompt_mode = mode
        blocker = QSignalBlocker(self.llm_prompt_edit)
        self.llm_prompt_edit.setPlainText(
            custom_prompt_or_empty(config.get(prompt_config_key(mode), ""))
        )
        del blocker

    def missing_fields(self) -> list[str]:
        url = self.llm_url_edit.text().strip()
        missing = []
        if not url:
            missing.append("接口地址")
        if not self.llm_key_edit.text().strip() and api_key_required(url):
            missing.append("API 密钥")
        if not self.llm_model_edit.text().strip():
            missing.append("模型名称")
        return missing

    def refresh_templates(self, config: Config, selected_id: str | None = None) -> None:
        if selected_id is None:
            populate_template_combo(self.minutes_template_combo, config)
        else:
            populate_template_combo(self.minutes_template_combo, config, selected_id)

    def open_templates_dialog(self, config: Config, parent: QWidget | None = None) -> bool:
        from sayink.ui.prompts import retire_modal_dialog

        dialog = MinutesTemplatesDialog(
            config,
            self.minutes_template_combo.currentData(),
            parent or self.window(),
        )
        try:
            if dialog.exec() == dialog.DialogCode.Accepted:
                populate_template_combo(self.minutes_template_combo, config, dialog.selected_template_id)
                return True
            return False
        finally:
            retire_modal_dialog(dialog)

    def load_config(self, config: Config) -> None:
        llm_on = bool(config.get("llm.enabled", False))
        self.llm_enable_row.setChecked(llm_on)
        set_section_visible(self.llm_prompt_container, llm_on)
        self.llm_url_edit.setText(config.get("llm.api_url", ""))
        self.llm_key_edit.setText(config.get("llm.api_key", ""))
        self.llm_model_edit.setText(config.get("llm.model_name", ""))
        set_combo_by_data(self.llm_mode_combo, config.get("llm.mode", "polish"))
        mode = self.sync_mode_preview()
        self.load_prompt_for_mode(config, mode)
        blocker = QSignalBlocker(self.app_presets_edit)
        self.app_presets_edit.setPlainText(
            format_app_presets_editor(config.get("llm.app_presets", []))
        )
        del blocker
        self.sync_proxy_summary(config)

    def load_minutes_config(self, config: Config) -> None:
        self.minutes_model_edit.setText(str(config.get("meeting.model_name", "") or ""))
        populate_template_combo(self.minutes_template_combo, config)
        set_combo_by_data(self.minutes_language_combo, config.get("meeting.output_language", "auto"))
        self.minutes_auto_row.setChecked(bool(config.get("meeting.auto_generate", False)))
        self.minutes_send_notes_row.setChecked(bool(config.get("meeting.send_user_notes", True)))
        try:
            max_out = int(config.get("meeting.max_output_tokens", 4096) or 4096)
        except (TypeError, ValueError):
            max_out = 4096
        try:
            ctx_win = int(config.get("meeting.context_window_tokens", 32768) or 32768)
        except (TypeError, ValueError):
            ctx_win = 32768
        for spin, value in (
            (self.minutes_max_output_spin, max_out),
            (self.minutes_context_spin, ctx_win),
        ):
            blocker = QSignalBlocker(spin)
            spin.setValue(max(spin.minimum(), min(spin.maximum(), value)))
            del blocker
        toggle_blocker = QSignalBlocker(self.minutes_disable_thinking_row)
        self.minutes_disable_thinking_row.setChecked(bool(config.get("meeting.disable_thinking", False)))
        del toggle_blocker

    def focus_connection(self) -> None:
        self.ensureWidgetVisible(self.llm_connection_section)
        for edit in (self.llm_url_edit, self.llm_key_edit, self.llm_model_edit):
            if not edit.text().strip():
                edit.setFocus()
                return
        self.llm_url_edit.setFocus()


def build_polish_page(
    _owner: object = None,
    *,
    config: Config | None = None,
    parent: QWidget | None = None,
) -> PolishSettingsPage:
    """Construct a typed ``PolishSettingsPage`` without mutating external window state."""
    resolved_cfg = _owner if isinstance(_owner, Config) else config
    return PolishSettingsPage(config=resolved_cfg, parent=parent)
