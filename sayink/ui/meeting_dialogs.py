"""Dialogs and themed dialog styling helpers for MeetingPage."""

from __future__ import annotations

from contextlib import contextmanager

from PyQt6.QtCore import QDateTime, QEvent, Qt
from PyQt6.QtGui import QCloseEvent, QTextCursor
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from sayink.ui.prompts import style_message_box


@contextmanager
def _quiet_tooltips(widget: QWidget):
    """Hide tips before a dialog, and don't let them pop again while it is open."""
    from PyQt6.QtWidgets import QToolTip

    QToolTip.hideText()
    forced = widget.testAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
    if forced:
        widget.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, False)
    try:
        yield
    finally:
        if forced:
            widget.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        QToolTip.hideText()


def _style_dialog_box(box: QMessageBox, *, danger_btn: QPushButton | None = None) -> None:
    primary = danger_btn
    if primary is None:
        for btn in box.buttons():
            if box.buttonRole(btn) == QMessageBox.ButtonRole.AcceptRole:
                primary = btn
                break
    style_message_box(box, primary=primary, destructive=danger_btn is not None)


def build_meeting_datetime_edit_css() -> str:
    """Build 40px rounded themed QSS for QDateTimeEdit and its calendar popup."""
    from sayink.ui import design_tokens as tok
    from sayink.ui import settings_styles as ss

    shared_builder = getattr(ss, "build_date_time_edit_css", None)
    if callable(shared_builder):
        base_css = str(shared_builder())
    else:
        down = ss._spin_arrow_urls()[1]
        base_css = f"""
        QDateTimeEdit {{
            background: {tok.INPUT_BG};
            color: {tok.TEXT};
            border: 1px solid {tok.CONTROL_BORDER};
            border-radius: {tok.RADIUS_MD}px;
            padding: 6px 28px 6px 12px;
            font-size: {tok.TYPE_BODY_SM}px;
            min-height: {tok.CONTROL_FIELD_HEIGHT - 14}px;
            max-height: {tok.CONTROL_FIELD_HEIGHT - 14}px;
            selection-background-color: {tok.PRIMARY_CONTAINER};
            selection-color: {tok.PRIMARY_ON};
        }}
        QDateTimeEdit:hover {{
            border-color: {tok.CONTROL_BORDER_HOVER};
        }}
        QDateTimeEdit:focus, QDateTimeEdit:on {{
            border: 2px solid {tok.ACCENT_FOCUS};
            padding: 5px 27px 5px 11px;
        }}
        QDateTimeEdit:disabled {{
            color: {tok.TEXT_DIM};
            background: {tok.BAR_OFF};
            border-color: {tok.HAIRLINE};
        }}
        QDateTimeEdit::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: center right;
            width: 28px;
            border: none;
            background: transparent;
        }}
        QDateTimeEdit::down-arrow {{
            image: url("{down}");
            width: 10px;
            height: 6px;
        }}
        """
    calendar_css = f"""
        QCalendarWidget QWidget {{
            background: {tok.SURFACE_PEARL};
            color: {tok.TEXT};
            alternate-background-color: {tok.SURFACE};
        }}
        QCalendarWidget QAbstractItemView:enabled {{
            background: {tok.SURFACE};
            color: {tok.TEXT};
            selection-background-color: {tok.ACCENT};
            selection-color: #FFFFFF;
            outline: none;
        }}
        QCalendarWidget QToolButton {{
            background: transparent;
            color: {tok.TEXT};
            border: none;
            border-radius: {tok.RADIUS_SM}px;
            padding: 4px 8px;
            font-weight: 700;
        }}
        QCalendarWidget QToolButton:hover {{
            background: {tok.ROW_HOVER};
        }}
    """
    return base_css + calendar_css


class _MeetingTimeDialog(QDialog):
    """Themed dialog for shifting a completed/interrupted meeting's start timestamp."""

    def __init__(self, started_at_ms: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("修改会议时间")
        self.setObjectName("meetingTimeDialog")
        self.setMinimumWidth(400)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        hint = QLabel("列表按这个时间排序。修改后，每句话相对会议开始的时间不变。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.datetime_edit = QDateTimeEdit(QDateTime.fromMSecsSinceEpoch(int(started_at_ms)))
        self.datetime_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.datetime_edit.setCalendarPopup(True)
        self.datetime_edit.setMinimumDateTime(QDateTime.fromString("1970-01-02 00:00:00", "yyyy-MM-dd HH:mm:ss"))
        self.datetime_edit.setMaximumDateTime(QDateTime.fromString("2099-12-31 23:59:59", "yyyy-MM-dd HH:mm:ss"))
        self.datetime_edit.setAccessibleName("会议时间")
        from sayink.ui.app_styles import install_spinbox_wheel_guard

        install_spinbox_wheel_guard(self.datetime_edit)
        layout.addWidget(self.datetime_edit)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("保存")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self.accept)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.save_btn)
        layout.addLayout(buttons)
        self.reapply_theme()
        self.datetime_edit.setFocus()

    def reapply_theme(self) -> None:
        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss
        from sayink.ui.theme import sync_window_dark_titlebar

        self.setStyleSheet(
            ss.WINDOW_CSS
            + build_meeting_datetime_edit_css()
            + f"""
            QDialog#meetingTimeDialog {{ background: {tok.SURFACE}; color: {tok.TEXT}; }}
            QLabel {{ background: transparent; color: {tok.TEXT_SEC}; font-size: {tok.TYPE_BODY_SM}px; }}
            """
        )
        self.cancel_btn.setStyleSheet(ss.BTN_GHOST)
        self.save_btn.setStyleSheet(ss.BTN_PRIMARY)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sync_window_dark_titlebar(self, getattr(tok, "ACTIVE_THEME", "light") == "dark")

    @property
    def started_ms(self) -> int:
        return int(self.datetime_edit.dateTime().toMSecsSinceEpoch())


class _SegmentSpeakerDialog(QDialog):
    def __init__(self, segment, choices: list[tuple[int | None, str]], parent=None, *, save_speaker=None, confirm_speaker=None, live=False):
        super().__init__(parent)
        self._save_speaker = save_speaker
        self._confirm_speaker = confirm_speaker

        self.setWindowTitle("修改本段说话人")
        self.setObjectName("meetingSpeakerCorrection")
        self.setFixedWidth(420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)
        preview = QLabel((segment.corrected_text or segment.polished_text or segment.raw_text)[:220])
        preview.setTextFormat(Qt.TextFormat.PlainText)
        preview.setWordWrap(True)
        lay.addWidget(preview)
        self.speaker_combo = QComboBox()
        self.speaker_combo.setAccessibleName("这一段的发言人")
        self.speaker_combo.setPlaceholderText("请选择这一段的发言人")
        for speaker_id, label in choices:
            self.speaker_combo.addItem(label, speaker_id)
        self.speaker_combo.setCurrentIndex(self.speaker_combo.findData(segment.speaker_id))
        self.speaker_combo.currentIndexChanged.connect(self._sync_commit_label)
        lay.addWidget(self.speaker_combo)
        hint = QLabel(
            "更正这一段，人工更正会保留。清晰的声音会帮助判断后续发言；其他已有段落保持原归属。" if live else
            "仅更改这一段的归属。现有纪要中的发言人需要核对，或重新生成纪要。"
        )
        hint.setObjectName("meetingSpeakerHint")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.hide()
        lay.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("确认归属")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._save)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.save_btn)
        lay.addLayout(buttons)
        self._current_speaker_id = int(getattr(segment, "speaker_id", 0) or 0)
        self._sync_commit_label()
        self.reapply_theme()

    def reapply_theme(self) -> None:
        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss
        from sayink.ui.theme import sync_window_dark_titlebar

        self.setStyleSheet(
            ss.WINDOW_CSS
            + f"""
            QDialog#meetingSpeakerCorrection {{ background: {tok.SURFACE}; color: {tok.TEXT}; }}
            QLabel {{ background: transparent; color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; }}
            QLabel#meetingSpeakerHint {{ color: {tok.TEXT_SEC}; }}
            """
        )
        self.error.setStyleSheet(f"color: {tok.RED}; font-weight: 700; background: transparent;")
        self.cancel_btn.setStyleSheet(ss.BTN_GHOST)
        self.save_btn.setStyleSheet(ss.BTN_PRIMARY)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sync_window_dark_titlebar(self, getattr(tok, "ACTIVE_THEME", "light") == "dark")

    @property
    def speaker_id(self) -> int | None:
        value = self.speaker_combo.currentData()
        return int(value) if value is not None else None

    def _selection_name(self) -> str:
        text = self.speaker_combo.currentText().strip()
        if " · " in text:
            return text.split(" · ", 1)[0].strip()
        return text

    def _sync_commit_label(self) -> None:
        chosen = self.speaker_id
        if self.speaker_combo.currentIndex() < 0:
            label = "确认归属"
        elif chosen == 0:
            label = "恢复待确认"
        elif chosen is None:
            label = "新增说话人"
        elif chosen == self._current_speaker_id:
            label = f"确认归属为{self._selection_name()}"
        else:
            label = f"改为{self._selection_name()}"
        self.save_btn.setText(label)
        self.save_btn.setAccessibleName(label)

    def _save(self) -> None:
        if self.speaker_combo.currentIndex() < 0:
            self.error.setText("请先选择这一段的发言人。")
            self.error.show()
            return
        chosen = self.speaker_id if self.speaker_id is not None else -1
        if chosen == self._current_speaker_id and self._current_speaker_id > 0:
            if self._confirm_speaker is None:
                self.accept()
                return
            result = self._confirm_speaker(self._current_speaker_id)
            if result is not True:
                self.error.setText(str(result or "确认尚未保存，请重试。"))
                self.error.show()
                return
            self.accept()
            return
        if self._save_speaker is not None and not self._save_speaker(self.speaker_id):
            self.error.setText("更正尚未保存，选择已保留。请重试；会议已结束或正在整理时，请关闭后重新选择。")
            self.error.show()
            return
        self.accept()


class _SegmentSplitDialog(QDialog):
    """Themed dialog for splitting a transcript segment between two speakers."""

    def __init__(
        self,
        first_text: str,
        second_text: str,
        choices: list[tuple[int | None, str]] | tuple[tuple[int | None, str], ...],
        initial_speaker: int | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("拆分并指定发言人")
        self.setObjectName("meetingSegmentSplit")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)
        self.hint_label = QLabel("根据字数估算分界时间。无法确认时可保留待确认。")
        self.hint_label.setObjectName("meetingSplitHint")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        self.combos: list[QComboBox] = []
        self.previews: list[QPlainTextEdit] = []
        for i, text in enumerate((first_text, second_text)):
            title = "前半段" if not i else "后半段"
            section_label = QLabel(title)
            section_label.setObjectName("meetingSplitSectionLabel")
            layout.addWidget(section_label)
            preview = QPlainTextEdit(text.strip())
            preview.setReadOnly(True)
            preview.setAccessibleName(title)
            preview.setMaximumHeight(94)
            layout.addWidget(preview)
            self.previews.append(preview)
            combo = QComboBox()
            combo.setAccessibleName(title + "发言人")
            for sid, label in choices:
                combo.addItem("待确认" if sid == 0 else label, sid)
            combo.setCurrentIndex(combo.findData(initial_speaker if not i else 0))
            layout.addWidget(combo)
            self.combos.append(combo)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.submit_btn = QPushButton("确认拆分")
        self.submit_btn.setDefault(True)
        self.submit_btn.clicked.connect(self.accept)
        actions.addWidget(self.cancel_btn)
        actions.addWidget(self.submit_btn)
        layout.addLayout(actions)
        width = min(parent.width() if parent is not None else 480, 480)
        self.resize(max(380, width), 420)
        self.reapply_theme()

    def reapply_theme(self) -> None:
        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss
        from sayink.ui.theme import sync_window_dark_titlebar

        self.setStyleSheet(
            ss.WINDOW_CSS
            + f"""
            QDialog#meetingSegmentSplit {{ background: {tok.SURFACE}; color: {tok.TEXT}; }}
            QLabel {{ background: transparent; color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; }}
            QLabel#meetingSplitHint {{ color: {tok.TEXT_SEC}; }}
            QLabel#meetingSplitSectionLabel {{ color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; font-weight: 700; }}
            QPlainTextEdit {{
                background: {tok.SURFACE_PEARL};
                color: {tok.TEXT};
                border: 1px solid {tok.HAIRLINE};
                border-radius: {tok.RADIUS_MD}px;
                padding: 8px;
                font-size: {tok.READING_FONT_PX}px;
                selection-background-color: {tok.ACCENT_SOFT};
                selection-color: {tok.TEXT};
            }}
            """
        )
        self.cancel_btn.setStyleSheet(ss.BTN_GHOST)
        self.submit_btn.setStyleSheet(ss.BTN_PRIMARY)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.submit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sync_window_dark_titlebar(self, getattr(tok, "ACTIVE_THEME", "light") == "dark")


class _SegmentTextDialog(QDialog):
    """Keep a segment draft open until its write has been verified."""

    def __init__(
        self,
        segment,
        *,
        position: str,
        speaker: str,
        save_text,
        parent=None,
        details: str = "",
        read_only: bool = False,
        split_at=None,
        split_choices=(),
    ):
        super().__init__(parent)

        self._save_text = save_text
        self._original = (segment.polished_text or segment.raw_text).strip()
        self._initial = (segment.corrected_text or self._original).strip()
        self._read_only = read_only
        self.setWindowTitle("修改详情" if details else "编辑本段文字稿")
        self.setObjectName("meetingTextCorrection")
        self.setMinimumSize(320, 300)
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(
                min(600, max(320, available.width() - 48)),
                min(500, max(300, available.height() - 64)),
            )
        else:
            self.resize(600, 500)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(12)
        context = QLabel(f"[{position}]  {speaker}" if position else speaker)
        context.setTextFormat(Qt.TextFormat.PlainText)
        context.setWordWrap(True)
        lay.addWidget(context)
        if details:
            self.details_label = QLabel(details)
            self.details_label.setTextFormat(Qt.TextFormat.PlainText)
            self.details_label.setWordWrap(True)
            lay.addWidget(self.details_label)
        hint = QLabel(
            "当前只能查看。生成或收尾结束后可以再改这一段。" if read_only else
            "仅修改这一段。保存后用于纪要、原文精整、复制和导出，时间与发言人保持不变。"
        )
        hint.setObjectName("meetingTextHint")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.editor = QPlainTextEdit()
        self.editor.setAccessibleName("本段文字稿内容")
        self.editor.setPlainText(self._initial)
        self.editor.setReadOnly(read_only)
        lay.addWidget(self.editor, 1)
        self.original_view = QPlainTextEdit()
        self.original_view.setAccessibleName("修改前的原文")
        self.original_view.setReadOnly(True)
        self.original_view.setPlainText(self._original)
        self.original_view.setMaximumHeight(110)
        self.original_view.hide()
        lay.addWidget(self.original_view)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setAccessibleName("文字稿保存状态")
        self.error.hide()
        lay.addWidget(self.error)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.original_btn = QPushButton("查看原文")
        self.original_btn.setCheckable(True)
        self.original_btn.toggled.connect(self.original_view.setVisible)
        self.original_btn.toggled.connect(lambda shown: self.original_btn.setText("收起原文" if shown else "查看原文"))
        toolbar.addWidget(self.original_btn)
        self.restore_btn = QPushButton("恢复原文")
        self.restore_btn.setToolTip("将本段恢复为修改前的文字，点击「保存修改」后生效")
        self.restore_btn.clicked.connect(self._restore_original)
        toolbar.addWidget(self.restore_btn)
        self.did_split = False
        self._split_at = split_at
        if split_at is not None and not read_only:
            self._split_choices = split_choices
            self._initial_speaker = segment.speaker_id
            self.split_btn = QPushButton("在光标处拆分")
            self.split_btn.clicked.connect(self._choose_split)
            self.editor.cursorPositionChanged.connect(self._sync_split)
            self.editor.textChanged.connect(self._sync_split)
            self._sync_split()
            toolbar.addWidget(self.split_btn)
        toolbar.addStretch(1)
        lay.insertLayout(lay.indexOf(self.original_view), toolbar)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addStretch(1)
        self.cancel_btn = QPushButton("关闭" if read_only else "取消")
        self.cancel_btn.clicked.connect(self.reject)
        footer.addWidget(self.cancel_btn)
        self.save_btn = QPushButton("保存修改")
        self.save_btn.clicked.connect(self._save)
        self.save_btn.setDefault(True)
        footer.addWidget(self.save_btn)
        lay.addLayout(footer)
        self.reapply_theme()
        self.editor.textChanged.connect(self._sync_actions)
        self._sync_actions()
        self.restore_btn.setVisible(not read_only)
        self.save_btn.setVisible(not read_only)
        if details and segment.corrected_text:
            self.original_btn.setChecked(True)
        self.editor.setFocus()
        self.editor.installEventFilter(self)

    def reapply_theme(self) -> None:
        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss
        from sayink.ui.theme import sync_window_dark_titlebar

        self.setStyleSheet(
            ss.WINDOW_CSS
            + f"""
            QDialog#meetingTextCorrection {{ background: {tok.SURFACE}; color: {tok.TEXT}; }}
            QLabel {{ background: transparent; color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; }}
            QLabel#meetingTextHint {{ color: {tok.TEXT_SEC}; }}
            QPlainTextEdit {{ background: {tok.SURFACE_PEARL}; color: {tok.TEXT};
                border: 1px solid {tok.HAIRLINE}; border-radius: {tok.RADIUS_MD}px;
                padding: 8px; font-size: {tok.READING_FONT_PX}px;
                selection-background-color: {tok.ACCENT_SOFT}; selection-color: {tok.TEXT}; }}
            """
        )
        self.error.setStyleSheet(f"color: {tok.RED}; font-weight: 700; background: transparent;")
        self.original_btn.setStyleSheet(ss.BTN_GHOST_SM)
        self.restore_btn.setStyleSheet(ss.BTN_GHOST_SM)
        self.original_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        split_btn = getattr(self, "split_btn", None)
        if split_btn is not None:
            split_btn.setStyleSheet(ss.BTN_GHOST_SM)
            split_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.setStyleSheet(ss.BTN_GHOST)
        self.save_btn.setStyleSheet(ss.BTN_PRIMARY)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sync_window_dark_titlebar(self, getattr(tok, "ACTIVE_THEME", "light") == "dark")

    def eventFilter(self, obj, event) -> bool:
        if obj is self.editor and event.type() == QEvent.Type.KeyPress:
            if (
                event.modifiers() == Qt.KeyboardModifier.ControlModifier
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            ):
                self._save()
                return True
        return super().eventFilter(obj, event)

    def _cursor_cut(self) -> int:
        # QTextCursor positions are UTF-16 offsets. Count the selected Python
        # characters so an emoji before the cursor cannot move the boundary.
        cursor = self.editor.textCursor()
        if cursor.hasSelection():
            return 0
        cursor.setPosition(0, QTextCursor.MoveMode.KeepAnchor)
        return len(cursor.selectedText())

    def _sync_split(self) -> None:
        cut = self._cursor_cut()
        text = self.editor.toPlainText()
        valid = text == self._initial and bool(text[:cut].strip() and text[cut:].strip())
        self.split_btn.setEnabled(valid)
        self.split_btn.setToolTip("将光标放在两位发言人之间。已修改的文字需先保存。" if not valid
                                  else "为前后两段分别指定发言人")

    def _build_split_dialog(self, cut: int) -> _SegmentSplitDialog:
        return _SegmentSplitDialog(
            self._initial[:cut],
            self._initial[cut:],
            self._split_choices,
            self._initial_speaker,
            self,
        )

    def _choose_split(self) -> None:
        cut = self._cursor_cut()
        if not getattr(self, "split_btn", None) or not self.split_btn.isEnabled() or not cut:
            return
        dialog = self._build_split_dialog(cut)
        from sayink.ui.prompts import retire_modal_dialog

        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            first_choice = dialog.combos[0].currentData()
            second_choice = dialog.combos[1].currentData()
        finally:
            retire_modal_dialog(dialog)
        if self._split_at(cut, first_choice, second_choice):
            self.did_split = True
            self.accept()
        else:
            self.error.setText("未能确认拆分结果，请关闭后核对当前段落和发言人。")
            self.error.show()

    def _restore_original(self) -> None:
        """One undoable edit, so Ctrl+Z brings back what was just replaced."""
        cursor = self.editor.textCursor()
        cursor.beginEditBlock()
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.insertText(self._original)
        cursor.endEditBlock()
        self.editor.setTextCursor(cursor)

    @property
    def corrected_text(self) -> str | None:
        text = self.editor.toPlainText().strip()
        return None if text == self._original else text

    def _sync_actions(self) -> None:
        text = self.editor.toPlainText().strip()
        self.save_btn.setEnabled(not self._read_only and bool(text) and text != self._initial)
        self.restore_btn.setEnabled(text != self._original)

    def _save(self) -> None:
        if not self.save_btn.isEnabled():
            return
        if not self._save_text(self.corrected_text):
            self.error.setText("尚未保存。修改内容仍保留在这里，请重试或复制备份。")
            self.error.show()
            return
        self.accept()


class _MeetingMaterialsDialog(QDialog):
    """Edit post-meeting participants, agenda, notes, and marks outside the reading column."""

    def __init__(self, page: QWidget):
        super().__init__(page)
        from sayink.ui.meeting_views import _CompactTextBrowser
        from sayink.ui.meeting_workspace_chrome import _AgendaTextEdit

        self._page = page
        self.setObjectName("meetingMaterialsDialog")
        self.setWindowTitle("会议资料")
        self.setModal(True)
        self.setMinimumSize(360, 420)
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(
                min(520, max(360, available.width() - 48)),
                min(560, max(420, available.height() - 64)),
            )
        else:
            self.resize(520, 560)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)

        self.participants_label = QLabel("参会人")
        lay.addWidget(self.participants_label)
        self.participants_edit = QLineEdit()
        self.participants_edit.setPlaceholderText("参会人，用顿号或逗号分隔")
        self.participants_edit.setAccessibleName("参会人")
        lay.addWidget(self.participants_edit)

        self.agenda_label = QLabel("议程")
        lay.addWidget(self.agenda_label)
        self.agenda_edit = _AgendaTextEdit()
        self.agenda_edit.setAccessibleName("议程")
        self.agenda_edit.setPlaceholderText("补充会议议程或讨论议题（一行一条，生成纪要时会对照核验）")
        self.agenda_edit.setMinimumHeight(72)
        lay.addWidget(self.agenda_edit)

        self.notes_label = QLabel("我的笔记")
        lay.addWidget(self.notes_label)
        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setAccessibleName("我的笔记")
        self.notes_edit.setPlaceholderText("会中记下的内容；离开时自动保存。")
        self.notes_edit.setMinimumHeight(96)
        lay.addWidget(self.notes_edit, 1)

        self.marks_label = QLabel("标记")
        lay.addWidget(self.marks_label)
        self.marks_view = _CompactTextBrowser()
        self.marks_view.setAccessibleName("标记")
        self.marks_view.setOpenLinks(False)
        self.marks_view.setMinimumHeight(48)
        self.marks_view.setMaximumHeight(120)
        lay.addWidget(self.marks_view)

        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setAccessibleName("会议资料保存状态")
        self.error.hide()
        lay.addWidget(self.error)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.done_btn = QPushButton("完成")
        self.done_btn.setAccessibleName("完成会议资料编辑")
        self.done_btn.clicked.connect(self.close)
        footer.addWidget(self.done_btn)
        lay.addLayout(footer)
        self.reapply_theme()

    def reapply_theme(self) -> None:
        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss
        from sayink.ui.theme import sync_window_dark_titlebar

        self.setStyleSheet(
            ss.WINDOW_CSS
            + f"""
            QDialog#meetingMaterialsDialog {{ background: {tok.SURFACE}; color: {tok.TEXT}; }}
            QLabel {{ background: transparent; color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; }}
            QLineEdit, QPlainTextEdit, QTextBrowser {{
                background: {tok.SURFACE_PEARL}; color: {tok.TEXT};
                border: 1px solid {tok.HAIRLINE}; border-radius: {tok.RADIUS_MD}px;
                padding: 6px 8px; font-size: {tok.READING_FONT_PX}px;
                selection-background-color: {tok.ACCENT_SOFT}; selection-color: {tok.TEXT};
            }}
            """
        )
        self.error.setStyleSheet(f"color: {tok.RED}; font-weight: 700; background: transparent;")
        self.done_btn.setStyleSheet(ss.BTN_PRIMARY)
        self.done_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sync_window_dark_titlebar(self, getattr(tok, "ACTIVE_THEME", "light") == "dark")

    def show_save_error(self, message: str) -> None:
        self.error.setText(message)
        self.error.show()

    def reject(self) -> None:
        # Escape uses reject(), which would hide the dialog without closeEvent.
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        save = getattr(self._page, "_save_materials_editor", None)
        if callable(save) and not save():
            self.show_save_error("会议资料尚未保存，输入已保留。")
            event.ignore()
            return
        self.error.hide()
        event.accept()


__all__ = [
    "_MeetingMaterialsDialog",
    "_MeetingTimeDialog",
    "_SegmentSpeakerDialog",
    "_SegmentSplitDialog",
    "_SegmentTextDialog",
    "_quiet_tooltips",
    "_style_dialog_box",
    "build_meeting_datetime_edit_css",
]
