"""History browser window and Markdown export helpers."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import html
import logging
import re
from pathlib import Path

from PyQt6.QtCore import QEvent, QItemSelectionModel, QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFontMetrics, QKeySequence, QPainter, QPen, QPolygonF, QShortcut, QTextLayout, QTextOption
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from sayink.history_store import SegmentRecord, SessionSummary
from sayink.ui.settings_components import _qcolor
from sayink.ui.history_export import (
    _SUPPRESSED_POLISHED_MARKER,
    _day_label,
    _effective_text,
    _format_dt,
    _format_duration,
    _highlight_html,
    _labeled_text,
    _safe_dt,
    _segment_clock_ms,
    _segments_in_order,
    _session_body,
    _session_duration_ms,
    _session_title,
    _speaker_heading,
    build_batch_export_csv,
    build_batch_export_json,
    build_batch_export_markdown,
    build_single_session_csv,
    build_single_session_json,
    build_single_session_markdown,
    build_single_session_plain,
    history_shows_speakers,
    export_save_path,
    suggest_batch_export_filename,
    suggest_single_export_filename,
)
from sayink.atomic_io import atomic_write_text
from sayink.ui import settings_styles as _settings_styles
from sayink.ui import design_tokens as tok
from sayink.ui.clipboard import COPY_FAILED_TEXT as COPY_FAILED_TEXT, copy_text
from sayink.ui.flow_layout import (
    FlowLayout,
    WrappingToolBar,
    defer_while_live_resize,
    flush_live_resize,
)
from sayink.ui.native_dialog import native_file_dialog
from sayink.ui.prompts import alert_error
from sayink.ui.reading import fit_reading_width

logger = logging.getLogger(__name__)


def release_list_item_widgets(list_widget: QListWidget, host: QWidget) -> None:
    """Drop item widgets without promoting them to tiny top-level windows.

    ``clear()`` destroys each row widget. One that is still visible when its
    parent disappears is shown by Qt as its own window for a frame, and that
    window is only the application icon. Hide the rows first.

    Do not call ``removeItemWidget`` or reparent onto ``host``. Both clear the
    parent while Qt still considers the widget visible, which is the same
    one-frame window, and those windows stay alive long enough to take focus.
    """
    del host
    for index in range(list_widget.count()):
        item = list_widget.item(index)
        widget = list_widget.itemWidget(item)
        if widget is None:
            continue
        widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        widget.hide()
    list_widget.clear()


@contextmanager
def freeze_widget_updates(widget: QWidget):
    """Coalesce multi-step row/pane mutations into a single paint pass when visible."""
    freeze = widget.isVisible() and widget.updatesEnabled()
    if freeze:
        widget.setUpdatesEnabled(False)
    try:
        yield
    finally:
        if freeze:
            widget.setUpdatesEnabled(True)


class _ElidedLabel(QLabel):
    """A single-line preview that keeps the full text available to assistive tools."""
    def __init__(self, text: str, parent=None, *, show_full_tooltip: bool = True):
        super().__init__(parent)
        self._show_full_tooltip = show_full_tooltip
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        self._full_text = " ".join(text.split())
        if self._show_full_tooltip:
            self.setToolTip(text)
        elif self.toolTip():
            self.setToolTip("")
        self.setAccessibleName(text)
        self._elide()

    def _elide(self):
        width = max(0, self.contentsRect().width())
        shown = QFontMetrics(self.font()).elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, width)
        self.setText(shown)
        if not self._show_full_tooltip:
            tip = self._full_text if width > 0 and shown != self._full_text else ""
            if self.toolTip() != tip:
                self.setToolTip(tip)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() == event.size().width():
            return
        if not defer_while_live_resize(self, self._elide):
            self._elide()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "_full_text"):
            self._elide()


class _PreviewLabel(_ElidedLabel):
    """Two lines of useful context, elided using the actual available width."""

    def _elide(self):
        width = max(1, self.contentsRect().width())
        layout = QTextLayout(self._full_text, self.font())
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        first = layout.createLine()
        if first.isValid():
            first.setLineWidth(width)
            end = first.textLength()
        else:
            end = len(self._full_text)
        layout.endLayout()
        lines = [self._full_text[:end].rstrip()]
        if end < len(self._full_text):
            lines.append(QFontMetrics(self.font()).elidedText(
                self._full_text[end:].lstrip(), Qt.TextElideMode.ElideRight, width))
        self.setText("\n".join(lines))
        self.setFixedHeight(QFontMetrics(self.font()).lineSpacing() * 2)
        if not self._show_full_tooltip:
            tip = self._full_text if width > 0 and end < len(self._full_text) else ""
            if self.toolTip() != tip:
                self.setToolTip(tip)


def session_list_item_css() -> str:
    """Row states shared by every master list (历史, 会议): square full-width
    wash plus a left accent bar when selected, plain wash on hover."""
    from sayink.ui import design_tokens as tok

    return f"""
        QListWidget::item {{
            color: transparent;
            padding: 0;
            margin: 1px 0;
            border: none;
            outline: none;
        }}
        QListWidget::item:selected,
        QListWidget::item:selected:focus,
        QListWidget::item:selected:!active {{
            background: {tok.ACCENT_SOFT};
            color: transparent;
            border: none;
            border-left: {tok.NAV_SELECTED_BAR_PX}px solid {tok.ACCENT};
            outline: none;
        }}
        QListWidget::item:hover:!selected {{
            background: {tok.ROW_HOVER};
            border: none;
            outline: none;
        }}
    """


class _RowFocusRing(QWidget):
    """Keyboard focus outline drawn above the row's item widget."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

    def paintEvent(self, event):
        from sayink.ui import design_tokens as tok

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(_qcolor(tok.ACCENT_FOCUS), 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), tok.RADIUS_SM, tok.RADIUS_SM)


class _SessionList(QListWidget):
    """Session list whose focus ring marks the current row, keyboard only.

    A mouse click already shows where the user is; a ring around the whole
    list would then outshine the selected row.
    """

    batch_mode = False
    _KEYBOARD_REASONS = (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                         Qt.FocusReason.ShortcutFocusReason)
    _NAV_KEYS = (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End,
                 Qt.Key.Key_PageUp, Qt.Key.Key_PageDown, Qt.Key.Key_Space)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._keyboard_focus = False
        self._focus_ring = _RowFocusRing(self.viewport())
        self.currentItemChanged.connect(lambda *_: self._place_focus_ring())
        self.verticalScrollBar().valueChanged.connect(lambda *_: self._place_focus_ring())

    @property
    def focus_ring_visible(self) -> bool:
        return not self._focus_ring.isHidden()

    def _place_focus_ring(self) -> None:
        item = self.currentItem()
        rect = self.visualItemRect(item) if item is not None else None
        if not (self._keyboard_focus and self.hasFocus() and rect is not None and rect.isValid()):
            self._focus_ring.hide()
            return
        self._focus_ring.setGeometry(rect)
        self._focus_ring.show()
        self._focus_ring.raise_()
        self._focus_ring.update()

    def focusInEvent(self, event):
        if event.reason() in self._KEYBOARD_REASONS:
            self._keyboard_focus = True
        elif event.reason() == Qt.FocusReason.MouseFocusReason:
            self._keyboard_focus = False
        super().focusInEvent(event)
        self._place_focus_ring()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._place_focus_ring()

    def mousePressEvent(self, event):
        self._keyboard_focus = False
        super().mousePressEvent(event)
        self._place_focus_ring()

    def keyPressEvent(self, event):
        if event.key() in self._NAV_KEYS:
            self._keyboard_focus = True
        super().keyPressEvent(event)
        self._place_focus_ring()

    def updateGeometries(self):
        super().updateGeometries()
        self._place_focus_ring()

    def setCurrentRow(self, row: int) -> None:
        """A programmatic move matches a click: it does not keep the previous row.

        Extended selection otherwise leaves the old row selected, and the
        meeting page treats two selected rows as a batch.
        """
        if not self.batch_mode:
            self.blockSignals(True)
            self.clearSelection()
            self.blockSignals(False)
        super().setCurrentRow(row)

    def selectionCommand(self, index, event=None):
        mouse_or_key = event is not None and event.type() in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.KeyPress
        )
        if self.batch_mode and mouse_or_key and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                return QItemSelectionModel.SelectionFlag.Toggle
            if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                return QItemSelectionModel.SelectionFlag.NoUpdate
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Space:
                return QItemSelectionModel.SelectionFlag.Toggle
        return super().selectionCommand(index, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() == event.size().width():
            return
        # Qt can retain the pre-show width of setItemWidget children after a
        # splitter resize. Reflow before eliding their text to the new width.
        # During an edge drag, doing that on every pixel repaints the list.
        if not defer_while_live_resize(self, self.doItemsLayout):
            self.doItemsLayout()


class _SessionCheckBox(QCheckBox):
    """Native checkbox behavior with an indicator visible in either theme."""

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        from sayink.ui import design_tokens as tok

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF((self.width() - 16) / 2, (self.height() - 16) / 2, 16, 16)
        painter.setPen(QPen(_qcolor(tok.ACCENT if self.isChecked() else tok.TEXT_DIM), 1))
        painter.setBrush(_qcolor(tok.ACCENT if self.isChecked() else tok.SURFACE_PEARL))
        painter.drawRoundedRect(box, 3, 3)
        if self.isChecked():
            painter.setPen(QPen(_qcolor("#FFFFFF"), 2, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPolyline(QPolygonF([
                QPointF(box.left() + 4, box.top() + 8),
                QPointF(box.left() + 7, box.top() + 11),
                QPointF(box.left() + 12, box.top() + 5),
            ]))
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(_qcolor(tok.ACCENT_FOCUS), 2))
            painter.drawRoundedRect(box.adjusted(-3, -3, 3, 3), 5, 5)


class _DetailTextEdit(QTextEdit):
    copy_session_requested = pyqtSignal()

    def set_bottom_clearance(self, px: int) -> None:
        self.setViewportMargins(0, 0, 0, max(0, int(px)))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.oldSize().width() == event.size().width():
            return
        if not defer_while_live_resize(self, self._fit_reading_width):
            self._fit_reading_width()

    def setHtml(self, text: str) -> None:
        super().setHtml(text)
        self._fit_reading_width()

    def setPlainText(self, text: str) -> None:
        super().setPlainText(text)
        self._fit_reading_width()

    def _fit_reading_width(self) -> None:
        # Editors use their full width. Document-frame changes during editing
        # would add formatting commands to the user's undo history.
        if self.isReadOnly():
            fit_reading_width(self)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy) and not self.textCursor().hasSelection():
            self.copy_session_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


_SOURCE_CHIP = {
    "mic": "麦克风",
    "microphone": "麦克风",
    "system": "电脑声音",
    "mixed": "混合",
    "file": "文件转写",
}

_TRIGGER_CHIP = {
    "continuous": "持续转写",
    "hotkey": "单次转写",
    "file_import": "导入文件",
}


def _source_chip_text(source: str | None) -> str:
    key = (source or "").strip()
    return _SOURCE_CHIP.get(key, key or "未知")


def _friendly_app_name(name: str) -> str:
    return re.sub(r"\.exe$", "", name or "", flags=re.IGNORECASE)


def _source_description(source: str) -> str:
    return "麦克风 + 电脑声音" if source == "mixed" else _source_chip_text(source)


def _search_excerpt(text: str, query: str) -> str:
    text = " ".join(text.split())
    index = text.casefold().find(query.casefold()) if query else -1
    start = max(0, index - 12)
    return ("…" if start else "") + text[start:]


def _trigger_chip_text(mode: str | None) -> str:
    key = (mode or "").strip()
    return _TRIGGER_CHIP.get(key, key)


def _segment_has_polished(segment: SegmentRecord) -> bool:
    polished = (segment.polished_text or "").strip()
    return bool(polished) and polished != (segment.raw_text or "").strip()


def _session_has_polished(segments: list[SegmentRecord]) -> bool:
    return any(_segment_has_polished(s) for s in segments)


def _chip_qss() -> str:
    from sayink.ui import design_tokens as tok

    return (
        f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_CAPTION}px;"
        " background: transparent; padding: 2px 0;"
    )


class _Toast(QFrame):
    """Non-layout overlay for transient feedback (copy done / undo delete / glossary learn)."""

    visibility_changed = pyqtSignal(bool)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("historyToast")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 8, 8)
        lay.setSpacing(12)
        self.label = QLabel("")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        lay.addWidget(self.label, 1)
        self.learn_button = QPushButton("加入词典")
        self.learn_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.learn_button.hide()
        lay.addWidget(self.learn_button)
        self.button = QPushButton("撤销")
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        lay.addWidget(self.button)
        self.hide()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.visibility_changed.emit(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.visibility_changed.emit(False)

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        max_w = max(240, parent.width() - 48)
        btn_w = (self.button.sizeHint().width() + 12) if not self.button.isHidden() else 0
        learn_w = (
            (self.learn_button.sizeHint().width() + 12) if not self.learn_button.isHidden() else 0
        )
        text = self.label.text()
        natural_w = self.label.fontMetrics().horizontalAdvance(text) + btn_w + learn_w + 32
        w = min(max(natural_w, 240), max_w)
        lay = self.layout()
        wrapped_h = lay.totalHeightForWidth(w) if lay is not None and lay.hasHeightForWidth() else -1
        base_h = wrapped_h if wrapped_h > 0 else self.sizeHint().height()
        h = min(max(base_h, 36), max(64, parent.height() - 36))
        self.label.setToolTip(text if natural_w > max_w else "")
        self.setFixedSize(w, h)
        self.move((parent.width() - w) // 2, parent.height() - h - 18)
        self.raise_()
        if self.isVisible():
            self.visibility_changed.emit(True)


_HISTORY_EXPORT_EXTENSIONS = {
    "md": ".md",
    "txt": ".txt",
    "csv": ".csv",
    "json": ".json",
}
_KNOWN_HISTORY_SUFFIXES = {".md", ".txt", ".csv", ".json", ".srt"}


def _with_history_export_suffix(path: str, kind: str) -> str:
    """Append or swap export extension without truncating dotted session names."""
    suffix = _HISTORY_EXPORT_EXTENSIONS[kind]
    raw = str(path)
    if raw.lower().endswith(suffix):
        return raw
    current_ext = Path(raw).suffix
    if current_ext.lower() in _KNOWN_HISTORY_SUFFIXES:
        return raw[: len(raw) - len(current_ext)] + suffix
    return f"{raw}{suffix}"


class _ClearHistoryDialog(QDialog):
    """In-app confirm card. The stock question box uses English Yes/No and a system icon."""

    def __init__(self, parent=None, *, session_count: int | None = None):
        super().__init__(parent)
        self.setWindowTitle("清空全部历史")
        self.setModal(True)
        self.setFixedWidth(360)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("clearHistoryCard")
        outer.addWidget(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(8)

        title = QLabel("清空全部历史")
        title.setObjectName("clearHistoryTitle")
        scope = f"全部 {session_count} 条转写历史" if session_count is not None else "全部转写历史"
        body = QLabel(f"将永久删除{scope}，包括搜索结果之外和尚未加载的记录。\n\n会议记录不受影响。此操作不可撤销。")
        body.setWordWrap(True)
        body.setObjectName("clearHistoryBody")
        lay.addWidget(title)
        lay.addWidget(body)
        lay.addSpacing(8)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        confirm = QPushButton("清空")
        cancel.setStyleSheet(ss.BTN_GHOST_SM)
        confirm.setStyleSheet(ss.BTN_DANGER_SM)
        cancel.clicked.connect(self.reject)
        confirm.clicked.connect(self.accept)
        cancel.setAutoDefault(True)
        cancel.setDefault(True)
        confirm.setAutoDefault(False)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        lay.addLayout(buttons)

        self.setStyleSheet(f"""
            QDialog {{ background: transparent; }}
            QFrame#clearHistoryCard {{
                background: {tok.SURFACE};
                border: 1px solid {tok.CONTROL_BORDER};
                border-radius: {tok.RADIUS_LG}px;
            }}
            QLabel#clearHistoryTitle {{
                color: {tok.TEXT};
                font-size: {tok.TYPE_TITLE_SM}px;
                font-weight: 700;
                background: transparent;
            }}
            QLabel#clearHistoryBody {{
                color: {tok.TEXT_SEC};
                font-size: {tok.TYPE_BODY_SM}px;
                background: transparent;
            }}
        """)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        parent = self.parentWidget()
        if parent is None or not parent.isVisible():
            return
        center = parent.mapToGlobal(parent.rect().center())
        frame = self.frameGeometry()
        self.move(center.x() - frame.width() // 2, center.y() - frame.height() // 2)


def confirm_polish_while_disabled(parent) -> bool:
    """History polish can run while the master switch is off, but only after a warning."""
    from sayink.ui.prompts import style_message_box

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("文字润色已关闭")
    box.setText("文字润色是关闭的。继续会把这条原文发到已配置的 AI 服务，原文仍留在本机。")
    box.setStandardButtons(QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Ok)
    ok = box.button(QMessageBox.StandardButton.Ok)
    cancel = box.button(QMessageBox.StandardButton.Cancel)
    if ok is not None:
        ok.setText("仍然发送")
    if cancel is not None:
        cancel.setText("取消")
    style_message_box(box, primary=ok)
    from sayink.ui.prompts import retire_modal_dialog

    try:
        return box.exec() == QMessageBox.StandardButton.Ok
    finally:
        retire_modal_dialog(box)


class HistoryWindow(QWidget):
    history_preferences_requested = pyqtSignal()
    meeting_created = pyqtSignal(str)
    ai_settings_requested = pyqtSignal()
    glossary_updated = pyqtSignal()

    ROW_HEIGHT = 80
    GROUP_HEADER_HEIGHT = 30
    # Treat a scrollbar this close to the end as "watching the latest turn".
    _DETAIL_TAIL_SLACK = 24

    def __init__(self, store, parent=None, *, config=None, polisher=None):
        super().__init__(parent)
        self._store = store
        self._config = config
        self._polisher = polisher
        if self._polisher is not None:
            self._polisher.polish_complete.connect(self._on_polish_complete)
            self._polisher.polish_error.connect(self._on_polish_error)
        self._polishing_session_id: str | None = None
        self._polishing_chunks: list[object] = []
        self._polishing_chunk_index: int = 0
        self._polishing_replies: list[str] = []
        self._polishing_request: dict[str, str] = {}
        self._editing_session = False
        self._editing_session_id: str | None = None
        self._editing_original_text = ""
        self._editing_raw_mode = False
        self._sessions_by_id: dict[str, SessionSummary] = {}
        self._pending_delete: list[SessionSummary] = []
        self._pending_merge: list[SessionSummary] = []
        self._merge_committed_by_delete = False
        self._open_session_id: str | None = None
        self._search_query = ""
        self._history_enabled = True
        self._session_limit = 50
        self._has_more = False
        self._view_polished = True
        self._user_view_polished = True
        self._search_auto_switched = False
        self._selection_mode = False
        self._list_summary_text = ""
        self._detail_search_context: tuple[str, str] | None = None
        self._loaded_search_query = ""
        self._transient_active = False
        self._detail_session_id: str | None = None
        self._detail_follow_tail = True
        self._detail_pending_anchor: int | None = None
        self._detail_scroll_lock = False
        self._detail_scroll_settle = False
        self._detail_scroll_gen = 0
        self._pending_glossary_suggestion: tuple[str, str] | None = None
        self._setup_window()
        self._setup_ui()
        self.refresh()
        self.reapply_theme()

    @property
    def running_workers(self) -> list:
        """Active background polish workers (for clean shutdown / cancel checks)."""
        polisher = self._polisher
        if polisher is None:
            return []
        exposed = getattr(polisher, "running_workers", None)
        if exposed is not None:
            return list(exposed() if callable(exposed) else exposed)
        workers = getattr(polisher, "_workers", ())
        return [w for w in workers if callable(getattr(w, "isRunning", None)) and w.isRunning()]

    # ── chrome / theme ────────────────────────────────────────────

    def _setup_window(self) -> None:
        self.setWindowTitle("历史")
        self.setStyleSheet(_settings_styles.WINDOW_CSS)

    def reapply_theme(self) -> None:
        from sayink.ui import settings_styles as ss

        self.setStyleSheet(ss.WINDOW_CSS)
        has_details = hasattr(self, "_details")
        self._paint_history_styles(sync_selection=not has_details)
        # Detail HTML embeds token colors; re-render for the active axis.
        if has_details:
            self._on_selection_changed()

    def _paint_history_styles(self, *, sync_selection: bool = True) -> None:
        """Apply styles from the active token axis (also used by reapply)."""
        from sayink.ui import design_tokens as tok
        from sayink.ui import settings_styles as ss

        if hasattr(self, "_left_pane"):
            self._left_pane.setStyleSheet(
                "QWidget#historyLeftPane { background: transparent; border: none; }"
            )
        if hasattr(self, "_title_label"):
            from sayink.ui.settings_components import PAGE_TITLE

            self._title_label.setStyleSheet(PAGE_TITLE)
        if hasattr(self, "_right_pane"):
            self._right_pane.setStyleSheet("background: transparent;")
        if hasattr(self, "_search_edit"):
            self._search_edit.setStyleSheet(ss.build_search_field_css())
        if hasattr(self, "_session_list"):
            self._session_list.setStyleSheet(f"""
                QListWidget {{
                    background: transparent;
                    color: transparent;
                    border: 2px solid transparent;
                    padding: 0;
                    outline: none;
                }}
                {session_list_item_css()}
                QScrollBar:vertical {{
                    background: transparent;
                    width: 6px;
                    margin: 0;
                }}
                QScrollBar::handle:vertical {{
                    background: {tok.HAIRLINE};
                    border-radius: 3px;
                    min-height: 30px;
                }}
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
                QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                    height: 0;
                    border: none;
                    background: none;
                }}
                QScrollBar:horizontal {{
                    height: 0;
                    background: none;
                    border: none;
                }}
            """)
            self._restyle_rows(sync_selection=sync_selection)
        if hasattr(self, "_detail_title"):
            self._detail_title.setStyleSheet(
                f"font-size: {tok.TYPE_TITLE}px; font-weight: 700; color: {tok.TEXT};"
                f" background: transparent;"
            )
            self._detail_stats.setStyleSheet(
                f"font-size: {tok.TYPE_FOOTNOTE}px; color: {tok.TEXT_DIM}; background: transparent;"
                f" padding-bottom: 2px;"
            )
        if hasattr(self, "_toast"):
            self._toast.setStyleSheet(f"""
                QFrame#historyToast {{
                    background: {tok.SURFACE_PEARL};
                    border: 1px solid {tok.CONTROL_BORDER};
                    border-radius: {tok.RADIUS_MD}px;
                }}
            """)
            self._feedback_label.setStyleSheet(
                f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; background: transparent;"
            )
            self._undo_btn.setStyleSheet(ss.BTN_ACCENT_SM)
            self._learn_glossary_btn.setStyleSheet(ss.BTN_ACCENT_SM)
        if hasattr(self, "_details"):
            if getattr(self, "_editing_session", False):
                self._details.setStyleSheet(f"""
                    QTextEdit {{
                        background: {tok.SURFACE_PEARL};
                        color: {tok.TEXT};
                        border: 1px solid {tok.CONTROL_BORDER};
                        border-radius: {tok.RADIUS_MD}px;
                        padding: 8px;
                        font-size: {tok.READING_FONT_PX}px;
                        selection-background-color: {tok.ACCENT_SOFT};
                        selection-color: {tok.TEXT};
                    }}
                    QTextEdit:focus {{
                        border: 2px solid {tok.ACCENT};
                    }}
                """)
            else:
                self._details.setStyleSheet(f"""
                    QTextEdit {{
                        background: transparent;
                        color: {tok.TEXT};
                        border: none;
                        padding: 4px 0;
                        font-size: {tok.READING_FONT_PX}px;
                        selection-background-color: {tok.ACCENT_SOFT};
                        selection-color: {tok.TEXT};
                    }}
                """)
        if hasattr(self, "_list_summary"):
            self._list_summary.setStyleSheet(
                f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;")
        if hasattr(self, "_splitter"):
            # A filled, vertically inset handle reads as a second scrollbar thumb
            # sitting beside the list's real bar.
            self._splitter.setStyleSheet(
                f"QSplitter::handle {{ background: transparent; }}"
                f"QSplitter::handle:hover {{ background: {tok.ACCENT_FOCUS}; }}")
        if hasattr(self, "_export_btn"):
            self._export_btn.setStyleSheet(ss.BTN_GHOST_SM)
        if hasattr(self, "_polish_btn"):
            for btn in (
                self._copy_raw_btn,
                self._polish_btn,
                self._cancel_polish_btn,
                self._edit_btn,
                self._cancel_edit_btn,
                self._merge_btn,
                self._to_meeting_btn,
            ):
                btn.setStyleSheet(ss.BTN_GHOST_SM)
        if hasattr(self, "_more_btn"):
            self._more_btn.setStyleSheet(ss.BTN_GHOST_SM)
            self._history_preferences_btn.setStyleSheet(ss.BTN_ACCENT_SM)
        if hasattr(self, "_selection_mode_btn"):
            no_indicator = "QPushButton::menu-indicator { image: none; width: 0px; }"
            for button in (self._selection_mode_btn, self._select_all_btn, self._metadata_btn):
                button.setStyleSheet(ss.BTN_GHOST_SM)
            if hasattr(self, "_back_to_list_btn"):
                self._back_to_list_btn.setStyleSheet(ss.BTN_GHOST_SM)
            for menu_btn in (self._manage_btn, self._detail_more_btn):
                menu_btn.setStyleSheet(ss.BTN_GHOST_SM + no_indicator)
            from sayink.ui.tray_icon import _menu_font, _menu_stylesheet

            for menu in (self._manage_menu, self._detail_menu):
                menu.setFont(_menu_font())
                menu.setStyleSheet(_menu_stylesheet())
            self._detail_context.setStyleSheet(
                f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
            )
        if hasattr(self, "_detail_chip_labels"):
            self._detail_chip_bar.setStyleSheet("QWidget#historyMetadata { background: transparent; }")
            chip_css = _chip_qss()
            for lab in self._detail_chip_labels:
                lab.setStyleSheet(chip_css)
        if hasattr(self, "_view_bar"):
            self._paint_view_toggle()
        if hasattr(self, "_delete_btn"):
            self._delete_btn.setStyleSheet(ss.BTN_DANGER_SM)
        if hasattr(self, "_copy_btn"):
            self._apply_copy_action_styles(self._current_selection_has_polished())

    def _paint_view_toggle(self) -> None:
        from sayink.ui import design_tokens as tok

        css = (
            f"QPushButton {{ background: transparent; color: {tok.TEXT_SEC}; border: 2px solid transparent;"
            f" border-radius: {tok.RADIUS_SM}px; padding: 2px 10px; min-height: 26px;"
            f" font-size: {tok.TYPE_FOOTNOTE}px; font-weight: 400; }}"
            f"QPushButton:hover {{ color: {tok.TEXT}; }}"
            f"QPushButton:checked {{ background: {tok.SURFACE}; color: {tok.TEXT}; font-weight: 700; }}"
            f"QPushButton:disabled {{ color: {tok.TEXT_DIM}; }}"
            f"QPushButton:checked:disabled {{ background: {tok.SURFACE}; color: {tok.TEXT_DIM}; font-weight: 700; }}"
            f"QPushButton:focus {{ border-color: {tok.ACCENT_FOCUS}; }}"
        )
        for btn in (self._view_polished_btn, self._view_raw_btn):
            btn.setStyleSheet(css)
        self._view_bar.setStyleSheet(
            f"QWidget#historyViewBar {{ background: {tok.SURFACE_PEARL};"
            f" border: 1px solid {tok.HAIRLINE}; border-radius: {tok.RADIUS_MD}px; }}"
        )

    def _restyle_rows(self, *, sync_selection: bool = True) -> None:
        from sayink.ui import design_tokens as tok

        preview_css = f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; background: transparent;"
        meta_css = f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_CAPTION}px; background: transparent;"
        day_css = (
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_CAPTION}px; font-weight: 700;"
            f" letter-spacing: 0; background: transparent;"
        )
        time_css = (
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; font-weight: 400;"
            f" font-family: {tok.FONT_MONO}; background: transparent;"
        )
        for i in range(self._session_list.count()):
            row = self._session_list.itemWidget(self._session_list.item(i))
            if row is None:
                continue
            checkbox = row.findChild(QCheckBox)
            if checkbox is not None:
                checkbox.update()
            for lab in row.findChildren(QLabel):
                name = lab.objectName()
                if name == "streamPreview":
                    lab.setStyleSheet(preview_css)
                elif name == "streamDay":
                    lab.setStyleSheet(day_css)
                elif name == "streamTime":
                    lab.setStyleSheet(time_css)
                else:
                    lab.setStyleSheet(meta_css)
        if sync_selection:
            self._sync_row_selection()

    def _paint_stream_row(self, row: QWidget, *, selected: bool) -> None:
        from sayink.ui.session_stream_view import build_stream_row_wash_css

        css = build_stream_row_wash_css("historyStreamRow", selected=selected)
        if row.styleSheet() != css:
            row.setStyleSheet(css)

    def _sync_row_selection(self) -> None:
        if not hasattr(self, "_session_list"):
            return
        selected = set(self._selected_session_ids())
        for i in range(self._session_list.count()):
            item = self._session_list.item(i)
            row = self._session_list.itemWidget(item)
            if row is None or row.objectName() != "historyStreamRow":
                continue
            session_id = item.data(Qt.ItemDataRole.UserRole)
            self._paint_stream_row(row, selected=bool(session_id) and session_id in selected)
            checkbox = row.findChild(QCheckBox, "historySessionCheckbox")
            if checkbox is not None:
                checkbox.setVisible(self._selection_mode)
                checkbox.setChecked(item.isSelected())

    def _get_session_segments_effective(self, session_id: str) -> list[SegmentRecord]:
        if self._pending_merge:
            ordered_merge = sorted(self._pending_merge, key=lambda s: s.created_at)
            if ordered_merge and session_id == ordered_merge[0].session_id:
                combined: list[SegmentRecord] = []
                for s in ordered_merge:
                    combined.extend(self._store.get_session_segments(s.session_id))
                combined.sort(key=lambda seg: (seg.created_at, seg.seq))
                speaker_map: dict[tuple[str, int], int] = {}
                next_sid = 1
                merged_segments: list[SegmentRecord] = []
                for idx, seg in enumerate(combined):
                    old_sid = int(seg.speaker_id or 0)
                    if old_sid > 0:
                        key = (seg.session_id, old_sid)
                        if key not in speaker_map:
                            speaker_map[key] = next_sid
                            next_sid += 1
                        new_sid = speaker_map[key]
                    else:
                        new_sid = 0
                    merged_segments.append(
                        replace(
                            seg,
                            session_id=session_id,
                            seq=idx,
                            speaker_id=new_sid,
                        )
                    )
                return merged_segments
        return self._store.get_session_segments(session_id)

    def _current_selection_has_polished(self) -> bool:
        selected = self._selected_session_ids()
        if len(selected) != 1:
            return False
        return _session_has_polished(self._get_session_segments_effective(selected[0]))

    def _apply_copy_action_styles(self, has_polished: bool) -> None:
        from sayink.ui import settings_styles as ss

        if self._selection_mode:
            self._copy_btn.setText(f"复制 {len(self._selected_session_ids())} 条")
        elif has_polished:
            self._copy_btn.setText("复制润色" if self._view_polished else "复制原文")
        else:
            self._copy_btn.setText("复制")
        self._copy_btn.setStyleSheet(ss.BTN_ACCENT_SM)
        self._sync_copy_tooltips(has_polished)

    def _copy_follows_raw_view(self, has_polished: bool) -> bool:
        return not has_polished or not self._view_polished

    def _sync_copy_tooltips(self, has_polished: bool) -> None:
        """Describe the current copy action and its keyboard shortcut."""
        shortcut = " · Ctrl+C"
        if self._selection_mode:
            self._copy_btn.setToolTip(
                "按时间合并复制所选会话的最终文本（有润色时用润色版）" + shortcut
            )
            return
        raw_view = self._copy_follows_raw_view(has_polished)
        self._copy_btn.setToolTip(("复制识别原文" if raw_view else "复制润色后的全文") + shortcut)

    def _set_selection_mode(self, enabled: bool) -> None:
        with freeze_widget_updates(self):
            self._selection_mode = enabled
            self._selection_mode_btn.blockSignals(True)
            self._selection_mode_btn.setChecked(enabled)
            self._selection_mode_btn.blockSignals(False)
            self._selection_mode_btn.setText("完成" if enabled else "选择")
            # Keep native Ctrl / Shift range selection in both modes. In batch
            # mode, an unmodified row click (or Space) also toggles its checkbox.
            self._session_list.batch_mode = enabled
            if not enabled:
                selected = self._session_list.selectedItems()
                current = self._session_list.currentItem()
                keep = current if current in selected else next(iter(selected or self.session_items()), None)
                self._session_list.blockSignals(True)
                try:
                    self._session_list.clearSelection()
                    if keep is not None:
                        self._session_list.setCurrentItem(keep)
                        keep.setSelected(True)
                finally:
                    self._session_list.blockSignals(False)
            if not enabled and not self.session_count():
                self.refresh()
            else:
                self._on_selection_changed()

    def _toggle_session_selection(self, session_id: str, checked: bool) -> None:
        for item in self.session_items():
            if item.data(Qt.ItemDataRole.UserRole) == session_id:
                item.setSelected(checked)
                break

    def _toggle_select_all_loaded(self) -> None:
        items = self.session_items()
        if not items:
            return
        all_selected = len(self._selected_session_ids()) == len(items)
        self._session_list.blockSignals(True)
        try:
            for item in items:
                item.setSelected(not all_selected)
        finally:
            self._session_list.blockSignals(False)
        self._on_selection_changed()

    def _update_list_controls(self) -> None:
        count = len(self._selected_session_ids())
        total_loaded = self.session_count()
        self._list_summary.setText(f"已选 {count} 条" if self._selection_mode else self._list_summary_text)
        self._list_summary.setToolTip(self._list_summary_text)
        self._selection_mode_btn.setEnabled(total_loaded > 0 or self._selection_mode)
        self._select_all_btn.setVisible(self._selection_mode and total_loaded > 0)
        self._select_all_btn.setEnabled(total_loaded > 0)
        all_selected = total_loaded > 0 and count == total_loaded
        self._select_all_btn.setText("取消全选" if all_selected else "全选已加载")
        self._select_all_btn.setToolTip(
            "取消勾选当前已加载的全部会话" if all_selected else f"一键勾选当前列表已加载的 {total_loaded} 条会话"
        )
        self._manage_btn.setVisible(not self._selection_mode)
        self._manage_btn.setEnabled(self._clear_all_action.isEnabled())

    def _toggle_metadata(self, expanded: bool) -> None:
        self._metadata_btn.setText("收起信息" if expanded else "详细信息")
        self._metadata_btn.setAccessibleName("收起会话详细信息" if expanded else "展开会话详细信息")
        self._detail_chip_bar.setVisible(expanded and bool(self._detail_chip_labels))

    # ── layout ────────────────────────────────────────────────────

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(*tok.WORKSPACE_MARGINS)
        outer.setSpacing(14)

        top = QHBoxLayout()
        top.setSpacing(16)
        from sayink.ui.settings_components import page_title_label

        self._title_label = page_title_label("历史")
        top.addWidget(self._title_label, 1, Qt.AlignmentFlag.AlignVCenter)
        outer.addLayout(top)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(5)
        split = self._splitter

        # Search and selection management belong to the history list.
        stream = QWidget()
        self._stream_host = stream
        self._left_pane = stream
        stream.setObjectName("historyLeftPane")
        stream_lay = QVBoxLayout(stream)
        stream_lay.setContentsMargins(0, 0, 0, 0)
        stream_lay.setSpacing(8)
        stream.setMinimumWidth(tok.WORKSPACE_LIST_MIN_WIDTH)
        self._search_edit = QLineEdit(stream)
        self._search_edit.setPlaceholderText("搜索全部转写历史")
        self._search_edit.setAccessibleName("搜索全部转写历史")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setToolTip("搜索全部转写历史的原文与润色文本，不含会议记录 · Ctrl+F")
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_edit.textChanged.connect(lambda: self._search_timer.start())
        self._search_timer.timeout.connect(self._perform_search)
        stream_lay.addWidget(self._search_edit)
        self._summary_row = WrappingToolBar(spacing=8)
        self._list_summary = QLabel()
        self._list_summary.setContentsMargins(3, 0, 0, 0)
        self._summary_row.add(self._list_summary, role="flex")
        self._select_all_btn = QPushButton("全选已加载")
        self._select_all_btn.setObjectName("historySelectAllBtn")
        self._select_all_btn.setAccessibleName("全选已加载会话")
        self._select_all_btn.clicked.connect(self._toggle_select_all_loaded)
        self._select_all_btn.hide()
        self._summary_row.add(self._select_all_btn, role="right")
        self._selection_mode_btn = QPushButton("选择")
        self._selection_mode_btn.setCheckable(True)
        self._selection_mode_btn.setToolTip("勾选多条会话，一起复制、导出或删除；也可使用 Ctrl / Shift 多选")
        self._selection_mode_btn.setAccessibleName("批量选择会话")
        self._selection_mode_btn.toggled.connect(self._set_selection_mode)
        self._summary_row.add(self._selection_mode_btn, role="right")
        self._manage_btn = QPushButton("更多")
        self._manage_btn.setAccessibleName("历史列表管理")
        self._manage_menu = QMenu(self._manage_btn)
        self._clear_all_action = self._manage_menu.addAction("清空全部转写历史")
        self._clear_all_action.triggered.connect(self._clear_all_history)
        self._manage_btn.setMenu(self._manage_menu)
        self._summary_row.add(self._manage_btn, role="right")
        stream_lay.addWidget(self._summary_row)
        self._session_list = _SessionList()
        self._session_list.setObjectName("historyTimeStream")
        self._session_list.setAccessibleName("转写会话列表")
        self._session_list.setToolTip(
            "Ctrl / Shift 可多选；Delete 删除；Ctrl+C 复制当前查看的版本（多选时复制各项最终文本）"
        )
        self._session_list.setFrameShape(QFrame.Shape.NoFrame)
        self._session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._session_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._session_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._session_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._session_list.customContextMenuRequested.connect(self._open_session_row_menu)
        self._session_list.itemSelectionChanged.connect(self._on_selection_changed)
        self._session_list.itemClicked.connect(self._on_compact_item_clicked)
        stream_lay.addWidget(self._session_list, 1)
        self._list_footer = QHBoxLayout()
        self._list_footer.setContentsMargins(0, 0, 0, 0)
        self._list_footer.setSpacing(8)
        self._more_btn = QPushButton("加载更早的会话")
        self._more_btn.clicked.connect(self._load_more)
        self._more_btn.hide()
        self._list_footer.addWidget(self._more_btn, 0, Qt.AlignmentFlag.AlignLeft)
        stream_lay.addLayout(self._list_footer)
        split.addWidget(stream)

        # ── right: detail ──
        self._right_pane = QWidget()
        right_lay = QVBoxLayout(self._right_pane)
        self._right_pane_layout = right_lay
        right_lay.setContentsMargins(20, 0, 0, 0)
        right_lay.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._back_to_list_btn = QPushButton("← 返回列表")
        self._back_to_list_btn.setObjectName("historyBackToListBtn")
        self._back_to_list_btn.setAccessibleName("返回会话列表")
        self._back_to_list_btn.clicked.connect(self.show_compact_list)
        self._back_to_list_btn.hide()
        title_row.addWidget(self._back_to_list_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._detail_title = QLabel("会话详情")
        self._detail_title.setWordWrap(True)
        title_row.addWidget(self._detail_title, 1)
        self._detail_stats = QLabel("")
        self._detail_stats.setObjectName("historyDetailStats")
        title_row.addWidget(self._detail_stats, 0, Qt.AlignmentFlag.AlignBottom)
        right_lay.addLayout(title_row)

        context_row = WrappingToolBar(spacing=8)
        self._detail_context = _ElidedLabel("")
        context_row.add(self._detail_context, role="flex")
        self._metadata_btn = QPushButton("详细信息")
        self._metadata_btn.setCheckable(True)
        self._metadata_btn.setAccessibleName("展开会话详细信息")
        self._metadata_btn.toggled.connect(self._toggle_metadata)
        context_row.add(self._metadata_btn, role="right")
        right_lay.addWidget(context_row)

        self._detail_chip_bar = QWidget()
        self._detail_chip_bar.setObjectName("historyMetadata")
        self._detail_chips = FlowLayout(self._detail_chip_bar, spacing=6)
        self._detail_chips.setContentsMargins(0, 0, 0, 0)
        self._detail_chip_labels: list[QLabel] = []
        right_lay.addWidget(self._detail_chip_bar)

        self._view_bar = QWidget()
        self._view_bar.setObjectName("historyViewBar")
        view_lay = QHBoxLayout(self._view_bar)
        view_lay.setContentsMargins(3, 3, 3, 3)
        view_lay.setSpacing(2)
        self._view_group = QButtonGroup(self)
        self._view_group.setExclusive(True)
        self._view_polished_btn = QPushButton("润色")
        self._view_raw_btn = QPushButton("原文")
        for btn in (self._view_polished_btn, self._view_raw_btn):
            btn.setCheckable(True)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._view_group.addButton(btn)
            view_lay.addWidget(btn)
        self._view_bar.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._view_polished_btn.setChecked(True)
        self._view_polished_btn.toggled.connect(self._on_view_toggled)
        tools = WrappingToolBar(spacing=6)
        self._detail_tools = tools
        tools.add(self._view_bar)
        self._copy_btn = QPushButton("复制")
        self._copy_btn.clicked.connect(self._copy_selected_effective)
        tools.add(self._copy_btn)
        self._copy_raw_btn = QPushButton("复制原文")
        self._copy_raw_btn.setObjectName("historyCopyRawBtn")
        self._copy_raw_btn.setToolTip("一键复制未润色的原始识别文本")
        self._copy_raw_btn.clicked.connect(self._copy_selected_raw)
        self._copy_raw_btn.hide()
        tools.add(self._copy_raw_btn)
        self._polish_btn = QPushButton("润色")
        self._polish_btn.setToolTip(
            "按「AI 服务」的处理方式处理当前会话，原文保留。"
            "文字润色关闭时会先确认，确认后才把原文发到已配置的服务。"
        )
        self._polish_btn.clicked.connect(self._polish_selected_session)
        tools.add(self._polish_btn)
        self._cancel_polish_btn = QPushButton("取消")
        self._cancel_polish_btn.setObjectName("historyCancelPolishBtn")
        self._cancel_polish_btn.setToolTip("取消正在进行的 AI 润色或纠错")
        self._cancel_polish_btn.clicked.connect(lambda: self._cancel_polish(silent=False))
        self._cancel_polish_btn.hide()
        tools.add(self._cancel_polish_btn)
        self._edit_btn = QPushButton("编辑")
        self._edit_btn.setToolTip("直接编辑当前会话文本（修改保存为润色版，原文保持不变）")
        self._edit_btn.clicked.connect(self._on_edit_clicked)
        tools.add(self._edit_btn)
        self._cancel_edit_btn = QPushButton("取消")
        self._cancel_edit_btn.setToolTip("放弃未保存的修改")
        self._cancel_edit_btn.clicked.connect(self._cancel_inline_edit)
        self._cancel_edit_btn.hide()
        tools.add(self._cancel_edit_btn)
        self._merge_btn = QPushButton("合并")
        self._merge_btn.setToolTip("将选中的多条会话按时间合并为一条会话，8 秒内可撤销")
        self._merge_btn.clicked.connect(self._merge_selected_sessions)
        self._merge_btn.hide()
        tools.add(self._merge_btn)
        self._to_meeting_btn = QPushButton("转为会议")
        self._to_meeting_btn.setToolTip("复制选中会话的分段生成会议记录，并打开会议工作台整理纪要")
        self._to_meeting_btn.clicked.connect(self._promote_selected_to_meeting)
        self._to_meeting_btn.hide()
        tools.add(self._to_meeting_btn)
        self._export_btn = QPushButton("导出")
        self._export_btn.setToolTip("将选中的会话导出为 Markdown / 纯文本 / CSV / JSON 文件")
        self._export_btn.clicked.connect(self._export_selected)
        tools.add(self._export_btn, role="right")
        self._detail_more_btn = QPushButton("更多")
        self._detail_more_btn.setAccessibleName("当前会话的更多操作")
        self._detail_menu = QMenu(self._detail_more_btn)
        self._copy_raw_action = self._detail_menu.addAction("复制识别原文")
        self._copy_raw_action.triggered.connect(self._copy_selected_raw)
        self._to_meeting_action = self._detail_menu.addAction("转为会议并整理")
        self._to_meeting_action.triggered.connect(self._promote_selected_to_meeting)
        self._detail_menu.addSeparator()
        self._delete_action = self._detail_menu.addAction("删除这条会话")
        self._delete_action.triggered.connect(self._delete_selected_sessions)
        self._detail_more_btn.setMenu(self._detail_menu)
        tools.add(self._detail_more_btn, role="right")
        self._delete_btn = QPushButton("删除")
        self._delete_btn.setToolTip("删除勾选的会话，8 秒内可撤销 · Delete")
        self._delete_btn.clicked.connect(self._delete_selected_sessions)
        tools.add(self._delete_btn, role="right")
        for btn in (
            self._copy_btn,
            self._copy_raw_btn,
            self._polish_btn,
            self._cancel_polish_btn,
            self._edit_btn,
            self._cancel_edit_btn,
            self._merge_btn,
            self._to_meeting_btn,
            self._export_btn,
            self._detail_more_btn,
            self._delete_btn,
            self._select_all_btn,
        ):
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_lay.addWidget(tools)
        self._view_bar.hide()

        self._details = _DetailTextEdit()
        self._details.copy_session_requested.connect(self._copy_selected_effective)
        self._details.setReadOnly(True)
        self._details.setAccessibleName("会话转写全文")
        self._details.setPlaceholderText("选择一条转写查看分段内容")
        self._details.document().setDocumentMargin(0)
        detail_bar = self._details.verticalScrollBar()
        detail_bar.rangeChanged.connect(self._on_detail_scrollbar_range_changed)
        detail_bar.valueChanged.connect(self._on_detail_scrollbar_value_changed)
        self._detail_scroll_timer = QTimer(self)
        self._detail_scroll_timer.setSingleShot(True)
        self._detail_scroll_timer.timeout.connect(self._on_detail_scroll_timeout)
        right_lay.addWidget(self._details, 1)
        self._history_preferences_btn = QPushButton("设置历史记录")
        self._history_preferences_btn.clicked.connect(self.history_preferences_requested.emit)
        self._history_preferences_btn.hide()
        right_lay.addWidget(self._history_preferences_btn, 0, Qt.AlignmentFlag.AlignLeft)

        split.addWidget(self._right_pane)
        self._right_pane.setMinimumWidth(tok.WORKSPACE_DETAIL_MIN_WIDTH)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 2)
        split.setSizes(list(tok.WORKSPACE_SPLIT_SIZES))
        outer.addWidget(split, 1)

        # ── overlay toast (copy feedback + undo delete + glossary learn) ──
        self._toast = _Toast(self)
        self._toast.visibility_changed.connect(self._sync_detail_toast_margin)
        self._undo_bar = self._toast
        self._feedback_label = self._toast.label
        self._learn_glossary_btn = self._toast.learn_button
        self._learn_glossary_btn.clicked.connect(self.accept_glossary_suggestion)
        self._undo_btn = self._toast.button
        self._undo_btn.clicked.connect(self._undo_pending_action)
        self._feedback_timer = QTimer(self)
        self._feedback_timer.setSingleShot(True)
        self._feedback_timer.timeout.connect(self._end_transient_feedback)
        self._undo_timer = QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.setInterval(8000)
        self._undo_timer.timeout.connect(self._commit_pending_undo)

        # ── keyboard ──
        for sequence, slot in (
            (QKeySequence.StandardKey.Delete, self._delete_selected_sessions),
            (QKeySequence.StandardKey.Copy, self._copy_selected_effective),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self._session_list)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(slot)

        for button in self.findChildren(QPushButton):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._paint_history_styles()

    @property
    def is_compact_single_pane(self) -> bool:
        """True when narrow split-screen mode (<680px window / <580px workspace) shows one pane at a time."""
        return bool(getattr(self, "_compact_single_pane", False))

    def show_compact_list(self) -> None:
        """Return to the session list pane in compact narrow mode."""
        self._compact_showing_detail = False
        self._apply_compact_pane_visibility()

    def keyPressEvent(self, event) -> None:
        is_back_key = event.key() == Qt.Key.Key_Escape or (
            event.modifiers() == Qt.KeyboardModifier.AltModifier
            and event.key() == Qt.Key.Key_Left
        )
        if (
            is_back_key
            and self.is_compact_single_pane
            and bool(getattr(self, "_compact_showing_detail", False))
            and not self._selection_mode
        ):
            self.show_compact_list()
            self._session_list.setFocus()
            event.accept()
            return
        super().keyPressEvent(event)

    def show_compact_detail(self) -> None:
        """Open the selected session detail pane in compact narrow mode."""
        if not self.is_compact_single_pane:
            return
        self._compact_showing_detail = True
        self._apply_compact_pane_visibility()

    def _on_compact_item_clicked(self, item: QListWidgetItem) -> None:
        if (
            self.is_compact_single_pane
            and not self._selection_mode
            and bool(item.data(Qt.ItemDataRole.UserRole))
        ):
            self.show_compact_detail()

    def _apply_compact_pane_visibility(self) -> None:
        compact = self.is_compact_single_pane
        show_detail = bool(getattr(self, "_compact_showing_detail", False)) and not self._selection_mode
        if compact:
            self._left_pane.setVisible(not show_detail)
            self._right_pane.setVisible(show_detail)
            if hasattr(self, "_back_to_list_btn"):
                self._back_to_list_btn.setVisible(show_detail)
        else:
            self._left_pane.setVisible(True)
            self._right_pane.setVisible(True)
            if hasattr(self, "_back_to_list_btn"):
                self._back_to_list_btn.hide()

    def sync_viewport_width(self, host_width: int | None = None, *, at_breakpoint: bool = False) -> None:
        if not hasattr(self, "_left_pane") or not hasattr(self, "_right_pane"):
            return
        if host_width is not None and host_width > 0:
            self._pending_host_viewport_width = int(host_width)
        if not at_breakpoint and defer_while_live_resize(self, self.sync_viewport_width):
            return
        stashed = getattr(self, "_pending_host_viewport_width", None)
        self._pending_host_viewport_width = None
        eff_host = (
            int(host_width)
            if host_width is not None and host_width > 0
            else (int(stashed) if stashed is not None and stashed > 0 else None)
        )
        self._apply_viewport_width(eff_host)
        flush_live_resize(self)

    def _apply_viewport_width(self, host_width: int | None = None) -> None:
        top_win = self.window()
        in_host_shell = top_win is not self
        if host_width is not None and host_width > 0:
            win_w = int(host_width)
        elif in_host_shell and top_win.width() > 0:
            win_w = top_win.width()
        else:
            win_w = self.width()
        if win_w <= 0:
            return
        sidebar_w = (
            tok.COMPACT_SIDEBAR_WIDTH
            if win_w < tok.COMPACT_WINDOW_THRESHOLD
            else tok.SIDEBAR_WIDTH
        )
        if (host_width is not None or hasattr(top_win, "sidebar_width")) and in_host_shell:
            hist_w = max(220, win_w - sidebar_w - 2)
        else:
            hist_w = self.width() if self.width() > 0 else win_w

        outer = self.layout()
        full_margins = tok.WORKSPACE_MARGINS
        # Single-pane mode is a hosted split-screen behavior. A free-standing
        # history view keeps both panes so the open session stays reachable.
        compact_single = in_host_shell and (
            win_w < tok.COMPACT_WINDOW_THRESHOLD
            or hist_w < tok.COMPACT_WORKSPACE_THRESHOLD
        )
        if compact_single:
            if not self.is_compact_single_pane and self._editing_session:
                self._compact_showing_detail = True
            self._compact_single_pane = True
            if outer is not None and outer.contentsMargins().left() != 12:
                outer.setContentsMargins(12, 12, 12, 12)
            if hasattr(self, "_right_pane_layout") and self._right_pane_layout.contentsMargins().left() != 0:
                self._right_pane_layout.setContentsMargins(0, 0, 0, 0)
            if self._left_pane.minimumWidth() != 180:
                self._left_pane.setMinimumWidth(180)
            if self._right_pane.minimumWidth() != 180:
                self._right_pane.setMinimumWidth(180)
            self._apply_compact_pane_visibility()
            return

        if getattr(self, "_compact_single_pane", False):
            self._compact_single_pane = False
            self._apply_compact_pane_visibility()

        base_left = tok.WORKSPACE_LIST_MIN_WIDTH
        base_right = tok.WORKSPACE_DETAIL_MIN_WIDTH
        base_sum = base_left + base_right
        full_chrome_w = full_margins[0] + full_margins[2] + self._splitter.handleWidth()

        if win_w >= 880 and hist_w >= base_sum + full_chrome_w:
            if outer is not None and outer.contentsMargins().left() != full_margins[0]:
                outer.setContentsMargins(*full_margins)
            if hasattr(self, "_right_pane_layout") and self._right_pane_layout.contentsMargins().left() != 20:
                self._right_pane_layout.setContentsMargins(20, 0, 0, 0)
            if self._left_pane.minimumWidth() != base_left:
                self._left_pane.setMinimumWidth(base_left)
            if self._right_pane.minimumWidth() != base_right:
                self._right_pane.setMinimumWidth(base_right)
            return

        compact_h = 16
        if outer is not None and outer.contentsMargins().left() != compact_h:
            outer.setContentsMargins(compact_h, full_margins[1], compact_h, full_margins[3])
        if hasattr(self, "_right_pane_layout") and self._right_pane_layout.contentsMargins().left() != 12:
            self._right_pane_layout.setContentsMargins(12, 0, 0, 0)

        avail_split = max(280, hist_w - compact_h * 2 - self._splitter.handleWidth())
        scale = min(win_w / 880.0, (avail_split - 12) / float(base_sum))
        scale = max(0.45, min(0.96, scale))
        left_min = max(120, int(base_left * scale))
        right_min = max(180, int(base_right * scale))
        if left_min + right_min > avail_split:
            ratio = avail_split / float(left_min + right_min)
            left_min = max(100, int(left_min * ratio))
            right_min = max(150, avail_split - left_min)
        if self._left_pane.minimumWidth() != left_min:
            self._left_pane.setMinimumWidth(left_min)
        if self._right_pane.minimumWidth() != right_min:
            self._right_pane.setMinimumWidth(right_min)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not defer_while_live_resize(self, self.sync_viewport_width):
            self.sync_viewport_width()
        if hasattr(self, "_toast") and self._toast.isVisible():
            self._toast.reposition()

    def _sync_detail_toast_margin(self, visible: bool) -> None:
        if not hasattr(self, "_details") or not hasattr(self, "_toast"):
            return
        clearance = (self._toast.height() + 24) if visible and self._toast.isVisible() else 0
        self._details.set_bottom_clearance(clearance)

    def _open_session_row_menu(self, pos) -> None:
        item = self._session_list.itemAt(pos)
        if item is None or not item.data(Qt.ItemDataRole.UserRole):
            return
        if not item.isSelected() and not self._selection_mode:
            self._session_list.setCurrentItem(item)
        from sayink.ui.tray_icon import _menu_font, _menu_stylesheet

        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.setFont(_menu_font())
        menu.setStyleSheet(_menu_stylesheet())
        selected = self._selected_session_ids()
        if len(selected) == 1:
            has_pol = _session_has_polished(self._get_session_segments_effective(selected[0]))
            act_eff = menu.addAction("复制润色文本" if (has_pol and self._view_polished) else "复制当前内容")
            act_eff.triggered.connect(self._copy_selected_effective)
            if has_pol:
                act_raw = menu.addAction("复制识别原文")
                act_raw.triggered.connect(self._copy_selected_raw)
        elif len(selected) > 1:
            act_batch = menu.addAction(f"复制已选 {len(selected)} 条")
            act_batch.triggered.connect(self._copy_selected_effective)
        menu.addSeparator()
        act_export = menu.addAction("导出…")
        act_export.setEnabled(bool(selected) and not self._editing_session)
        act_export.triggered.connect(self._export_selected)
        act_del = menu.addAction("删除")
        act_del.setEnabled(bool(selected))
        act_del.triggered.connect(self._delete_selected_sessions)
        try:
            menu.exec(self._session_list.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _sync_clear_all_enabled(self) -> None:
        enabled = self.session_count() > 0 or bool(self._search_query) or bool(self._pending_delete)
        self._clear_all_action.setEnabled(enabled)
        if hasattr(self, "_manage_btn"):
            self._manage_btn.setEnabled(enabled)

    # ── data → list ───────────────────────────────────────────────

    def refresh(self) -> None:
        # Both branches page by ``_session_limit``: every row is a widget, so a
        # common search word matching thousands of sessions must not freeze
        # the window while it builds them all.
        if self._search_query:
            sessions = self._store.search_sessions(self._search_query, limit=self._session_limit + 1)
        else:
            sessions = self._store.list_sessions(limit=self._session_limit + 1)
        self._has_more = len(sessions) > self._session_limit
        self._load_sessions(sessions[:self._session_limit])

    def set_history_enabled(self, enabled: bool) -> None:
        self._history_enabled = enabled
        self.refresh()

    def _load_more(self) -> None:
        self._session_limit += 50
        self.refresh()

    def session_items(self) -> list[QListWidgetItem]:
        """Session rows only (group headers are non-selectable filler items)."""
        return [
            self._session_list.item(i)
            for i in range(self._session_list.count())
            if self._session_list.item(i).data(Qt.ItemDataRole.UserRole)
        ]

    def session_count(self) -> int:
        return len(self.session_items())

    @property
    def is_selection_mode(self) -> bool:
        return bool(self._selection_mode)

    def set_selection_mode(self, enabled: bool) -> None:
        self._set_selection_mode(enabled)

    def toggle_select_all_loaded(self) -> None:
        self._toggle_select_all_loaded()

    def delete_selected_sessions(self) -> None:
        self._delete_selected_sessions()

    def set_detail_chips(self, texts: list[str]) -> None:
        self._set_detail_chips(texts)

    def search_sessions(self, query: str) -> None:
        self._search_edit.blockSignals(True)
        self._search_edit.setText(query)
        self._search_edit.blockSignals(False)
        self._perform_search()

    @property
    def toast_widget(self) -> QFrame:
        return self._toast

    def _load_sessions(self, sessions: list[SessionSummary]) -> None:
        with freeze_widget_updates(self):
            self._load_sessions_impl(sessions)

    def _load_sessions_impl(self, sessions: list[SessionSummary]) -> None:
        selected = self._selected_session_ids()
        current = self._session_list.currentItem()
        current_id = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        anchor_id, anchor_top = None, 0
        same_query = self._loaded_search_query == self._search_query
        list_at_top = self._session_list.verticalScrollBar().value() == 0
        if same_query and not list_at_top:
            for item in self.session_items():
                rect = self._session_list.visualItemRect(item)
                if rect.bottom() >= 0:
                    anchor_id = item.data(Qt.ItemDataRole.UserRole)
                    anchor_top = rect.top()
                    break
        self._loaded_search_query = self._search_query
        pending = {s.session_id for s in self._pending_delete}
        sessions = [s for s in sessions if s.session_id not in pending]
        if len(self._pending_merge) >= 2:
            ordered_merge = sorted(self._pending_merge, key=lambda s: s.created_at)
            target_id = ordered_merge[0].session_id
            merge_ids = {s.session_id for s in ordered_merge}
            total_segs = sum(s.segment_count for s in ordered_merge)
            merged_segs = self._get_session_segments_effective(target_id)
            merged_sids = {int(seg.speaker_id) for seg in merged_segs if int(seg.speaker_id or 0) > 0}
            merged_summary = SessionSummary(
                session_id=target_id,
                created_at=ordered_merge[0].created_at,
                segment_count=total_segs,
                source=ordered_merge[0].source,
                target_app=ordered_merge[0].target_app,
                preview=ordered_merge[0].preview,
                has_speaker_labels=len(merged_sids) > 1 or any(s.has_speaker_labels for s in ordered_merge),
            )
            rebuilt: list[SessionSummary] = []
            inserted = False
            for s in sessions:
                if s.session_id in merge_ids:
                    if not inserted:
                        rebuilt.append(merged_summary)
                        inserted = True
                else:
                    rebuilt.append(s)
            sessions = sorted(rebuilt, key=lambda s: s.created_at, reverse=True)
        from sayink.ui import design_tokens as tok

        rows_key = (tuple(sessions), tuple(_day_label(session.created_at) for session in sessions),
                    self._search_query, self._has_more, self._history_enabled,
                    getattr(self._store, "disabled", False) is True,
                    tok.FONT, tok.FONT_MONO, tok.TEXT, tok.TEXT_SEC, tok.TEXT_DIM, tok.ACCENT, tok.ACCENT_SOFT)
        if getattr(self, "_session_rows_key", None) == rows_key:
            # Details can change without changing a session's preview/count.
            self._on_selection_changed()
            return
        existing_items = self.session_items()
        existing_ids = [it.data(Qt.ItemDataRole.UserRole) for it in existing_items]
        existing_summaries = [self._sessions_by_id.get(sid) for sid in existing_ids]
        can_append_incrementally = (
            same_query
            and bool(existing_ids)
            and len(sessions) > len(existing_ids)
            and sessions[: len(existing_ids)] == existing_summaries
        )
        if can_append_incrementally:
            prev_scroll = self._session_list.verticalScrollBar().value()
            self._session_list.blockSignals(True)
            try:
                self._more_btn.setText("加载更多结果" if self._search_query else "加载更早的会话")
                self._more_btn.setVisible(self._has_more)
                self._sessions_by_id = {s.session_id: s for s in sessions}
                last_day = _day_label(sessions[len(existing_ids) - 1].created_at)
                for session in sessions[len(existing_ids) :]:
                    day = _day_label(session.created_at)
                    if day != last_day:
                        self._add_group_header(day, first=False)
                        last_day = day
                    item = QListWidgetItem(self._session_item_text(session))
                    item.setData(Qt.ItemDataRole.UserRole, session.session_id)
                    item.setForeground(Qt.GlobalColor.transparent)
                    item.setSizeHint(QSize(0, self.ROW_HEIGHT))
                    self._session_list.addItem(item)
                    row = self._build_stream_row(session)
                    row.setToolTip(
                        f"来源：{_source_chip_text(session.source)} · "
                        f"应用：{session.target_app or '未知应用'} · {session.segment_count} 段"
                    )
                    self._session_list.setItemWidget(item, row)
            finally:
                self._session_list.blockSignals(False)
            self._session_list.verticalScrollBar().setValue(prev_scroll)
        else:
            # Rebuilding the list clears the selection first. That signal would
            # treat the open session as closed and snap the detail back to the top
            # on the next paint. Restore selection, then refresh the detail once.
            self._session_list.blockSignals(True)
            try:
                release_list_item_widgets(self._session_list, self)
                self._history_preferences_btn.setVisible(
                    not sessions and not self._search_query and not self._history_enabled
                )
                self._more_btn.setText("加载更多结果" if self._search_query else "加载更早的会话")
                self._more_btn.setVisible(self._has_more)
                self._sessions_by_id = {s.session_id: s for s in sessions}
                last_day = None
                for session in sessions:
                    day = _day_label(session.created_at)
                    if day != last_day:
                        self._add_group_header(day, first=last_day is None)
                        last_day = day
                    item = QListWidgetItem(self._session_item_text(session))
                    item.setData(Qt.ItemDataRole.UserRole, session.session_id)
                    item.setForeground(Qt.GlobalColor.transparent)
                    item.setSizeHint(QSize(0, self.ROW_HEIGHT))
                    self._session_list.addItem(item)
                    row = self._build_stream_row(session)
                    row.setToolTip(
                        f"来源：{_source_chip_text(session.source)} · "
                        f"应用：{session.target_app or '未知应用'} · {session.segment_count} 段"
                    )
                    self._session_list.setItemWidget(item, row)
                items = self.session_items()
                if items:
                    retained = [it for it in items if it.data(Qt.ItemDataRole.UserRole) in selected]
                    if retained:
                        for it in retained:
                            it.setSelected(True)
                        current = next((it for it in retained if it.data(Qt.ItemDataRole.UserRole) == current_id), retained[0])
                        self._session_list.setCurrentItem(current, QItemSelectionModel.SelectionFlag.NoUpdate)
                    elif not self._selection_mode:
                        self._session_list.setCurrentItem(items[0])
                else:
                    self._set_detail_chips([])
                    self._view_bar.hide()
                    store_disabled = getattr(self._store, "disabled", False) is True
                    if self._search_query:
                        title, empty = "没有搜索结果", "没有匹配的转写。试试更短的关键词，或清除搜索。"
                    elif store_disabled:
                        title = "历史记录不可用"
                        empty = "历史记录数据库无法打开，本次运行不会保存转写历史。\n请查看日志，或删除配置目录下的 history.db 后重启。"
                    elif not self._history_enabled:
                        title = "历史记录未开启"
                        empty = "历史记录未开启。\n可在通用设置中开启，之后的转写文本会保存在本机。"
                    else:
                        title, empty = "还没有会话", "还没有会话。完成一次转写后会出现在这里。"
                    self._detail_title.setText(title)
                    self._set_detail_document(plain=empty)
            finally:
                self._session_list.blockSignals(False)
            if anchor_id is not None:
                anchor = next((it for it in self.session_items() if it.data(Qt.ItemDataRole.UserRole) == anchor_id), None)
                if anchor is not None:
                    self._session_list.doItemsLayout()
                    self._session_list.scrollToItem(anchor, QAbstractItemView.ScrollHint.PositionAtTop)
                    bar = self._session_list.verticalScrollBar()
                    bar.setValue(bar.value() - anchor_top)
            elif same_query and list_at_top:
                self._session_list.verticalScrollBar().setValue(0)
        total_count = None
        if self._has_more and not self._search_query:
            counter = getattr(self._store, "count_sessions", None)
            if callable(counter):
                try:
                    raw_total = int(counter())
                    total_count = max(len(sessions), raw_total - len(pending))
                except Exception:
                    total_count = None
        if self._search_query:
            count = f"{len(sessions)}+" if self._has_more else str(len(sessions))
            self._list_summary_text = f"找到 {count} 条"
        elif total_count is not None and total_count > len(sessions):
            self._list_summary_text = f"最近 {len(sessions)} / 共 {total_count} 条"
        else:
            count = f"{len(sessions)}+" if self._has_more else str(len(sessions))
            self._list_summary_text = f"最近 {count} 条"
        self._sync_clear_all_enabled()
        self._restyle_rows(sync_selection=False)
        self._on_selection_changed()
        self._session_rows_key = rows_key

    def _add_group_header(self, day: str, *, first: bool) -> None:
        item = QListWidgetItem("")
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        height = self.GROUP_HEADER_HEIGHT - (8 if first else 0)
        item.setSizeHint(QSize(0, height))
        self._session_list.addItem(item)
        header = QWidget()
        lay = QHBoxLayout(header)
        lay.setContentsMargins(13, 0 if first else 8, 10, 2)
        lab = QLabel(day, header)
        lab.setObjectName("streamDay")
        lay.addWidget(lab, 0, Qt.AlignmentFlag.AlignBottom)
        lay.addStretch(1)
        self._session_list.setItemWidget(item, header)

    def _build_stream_row(self, session: SessionSummary) -> QWidget:
        row = QWidget()
        row.setObjectName("historyStreamRow")
        row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        outer = QHBoxLayout(row)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(8)
        checkbox = _SessionCheckBox(row)
        checkbox.setFixedSize(24, 32)
        checkbox.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        checkbox.setObjectName("historySessionCheckbox")
        checkbox.setAccessibleName(f"选择会话：{_session_title(session.created_at)}，{session.preview}")
        checkbox.clicked.connect(lambda checked, sid=session.session_id: self._toggle_session_selection(sid, checked))
        outer.addWidget(checkbox, 0, Qt.AlignmentFlag.AlignVCenter)
        checkbox.setVisible(self._selection_mode)
        lay = QVBoxLayout()
        lay.setSpacing(4)
        outer.addLayout(lay, 1)

        line = QHBoxLayout()
        line.setSpacing(10)
        time_lab = QLabel(_safe_dt(session.created_at).strftime("%H:%M"), row)
        time_lab.setObjectName("streamTime")
        time_lab.setFixedWidth(42)
        line.addWidget(time_lab)
        meta_parts: list[str] = []
        if session.target_app:
            meta_parts.append(_friendly_app_name(session.target_app))
        elif session.source:
            meta_parts.append(_source_description(session.source))
        meta_parts.append(f"{session.segment_count} 段")
        if session.has_speaker_labels:
            meta_parts.append("已区分说话人")
        meta = _ElidedLabel(" · ".join(meta_parts), row, show_full_tooltip=False)
        meta.setObjectName("streamMeta")
        line.addWidget(meta, 1)
        lay.addLayout(line)
        preview = _PreviewLabel(
            _search_excerpt(session.preview or "(无内容)", self._search_query),
            row,
            show_full_tooltip=False,
        )
        preview.setObjectName("streamPreview")
        lay.addWidget(preview)
        return row

    def _session_item_text(self, session: SessionSummary) -> str:
        preview = session.preview or "(无内容)"
        return f"{preview}\n{_format_dt(session.created_at)} · {session.segment_count} 段"

    def _perform_search(self) -> None:
        q = self._search_edit.text().strip()
        self._search_query = q
        self._session_limit = 50
        self.refresh()

    # ── detail ────────────────────────────────────────────────────

    def _set_detail_chips(self, texts: list[str]) -> None:
        with freeze_widget_updates(self._detail_chip_bar):
            while self._detail_chips.count():
                item = self._detail_chips.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                    widget.hide()
                    widget.deleteLater()
            self._detail_chip_labels = []
            chip_css = _chip_qss()
            metrics = QFontMetrics(self.font())
            for text in texts:
                if not text:
                    continue
                shown = metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, 240)
                lab = QLabel(shown, self._detail_chip_bar)
                lab.setTextFormat(Qt.TextFormat.PlainText)
                lab.setToolTip(text if shown != text else "")
                lab.setObjectName("streamChip")
                lab.setStyleSheet(chip_css)
                # Chips size to their content and wrap to a new row when the
                # detail pane is narrow; they are never squeezed or clipped.
                lab.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
                self._detail_chip_labels.append(lab)
                self._detail_chips.addWidget(lab)
            has_metadata = bool(self._detail_chip_labels)
            self._metadata_btn.setVisible(has_metadata)
            self._detail_context.setVisible(has_metadata)
            self._detail_chip_bar.setVisible(has_metadata and self._metadata_btn.isChecked())

    def _on_view_toggled(self, polished_checked: bool) -> None:
        if self._editing_session:
            expected = not getattr(self, "_editing_raw_mode", False)
            self._view_polished_btn.blockSignals(True)
            self._view_raw_btn.blockSignals(True)
            self._view_polished_btn.setChecked(expected)
            self._view_raw_btn.setChecked(not expected)
            self._view_polished_btn.blockSignals(False)
            self._view_raw_btn.blockSignals(False)
            return
        self._view_polished = polished_checked
        self._user_view_polished = polished_checked
        self._search_auto_switched = False
        item = self._single_selected_item()
        if item is not None:
            self._expand_session(item)
        has_polished = self._current_selection_has_polished()
        self._apply_copy_action_styles(has_polished)
        self._sync_copy_raw_visibility(len(self._selected_session_ids()), has_polished)

    def _sync_copy_raw_visibility(self, count: int, has_polished: bool) -> None:
        show_quick_raw = (
            not self._selection_mode
            and not self._editing_session
            and count == 1
            and has_polished
            and self._view_polished
        )
        self._copy_raw_btn.setVisible(show_quick_raw)
        self._copy_raw_btn.setEnabled(show_quick_raw)
        if hasattr(self, "_copy_raw_action"):
            self._copy_raw_action.setVisible(count == 1 and has_polished)
            self._copy_raw_action.setEnabled(count == 1 and has_polished and not self._editing_session)

    def _single_selected_item(self) -> QListWidgetItem | None:
        selected = [it for it in self._session_list.selectedItems() if it.data(Qt.ItemDataRole.UserRole)]
        return selected[0] if len(selected) == 1 else None

    def _expand_session(self, item: QListWidgetItem | None) -> None:
        if item is None:
            return
        session_id = item.data(Qt.ItemDataRole.UserRole)
        segments = _segments_in_order(self._get_session_segments_effective(session_id))
        summary = self._sessions_by_id.get(session_id)
        chip_texts: list[str] = []
        if summary is not None:
            self._detail_title.setText(_session_title(summary.created_at))
            context = [_friendly_app_name(summary.target_app), _source_description(summary.source)]
            self._detail_context.set_full_text(" · ".join(part for part in context if part))
            if summary.source:
                chip_texts.append(f"音频来源：{_source_description(summary.source)}")
            if summary.target_app:
                chip_texts.append(f"目标应用：{summary.target_app}")
        stats: list[str] = []
        if segments:
            first = segments[0]
            trigger = _trigger_chip_text(first.trigger_mode)
            if trigger:
                chip_texts.append(f"录音方式：{trigger}")
            if first.model:
                chip_texts.append(f"识别模型：{first.model}")
            stats.append(f"{len(segments)} 段")
            duration = _session_duration_ms(segments)
            if duration > 0:
                stats.append(_format_duration(duration))
        self._detail_stats.setText(" · ".join(stats))
        self._set_detail_chips(chip_texts)
        has_polished = _session_has_polished(segments)
        search_context = (session_id, self._search_query)
        if self._search_query and self._detail_search_context != search_context:
            query = self._search_query.casefold()
            matches_polished = any(query in _effective_text(segment).casefold() for segment in segments)
            matches_raw = any(query in segment.raw_text.casefold() for segment in segments)
            if has_polished and matches_polished != matches_raw:
                self._view_polished = matches_polished
                self._search_auto_switched = True
                self._view_polished_btn.blockSignals(True)
                self._view_raw_btn.blockSignals(True)
                self._view_polished_btn.setChecked(matches_polished)
                self._view_raw_btn.setChecked(not matches_polished)
                self._view_polished_btn.blockSignals(False)
                self._view_raw_btn.blockSignals(False)
                self._apply_copy_action_styles(has_polished)
            elif self._search_auto_switched:
                self._view_polished = self._user_view_polished
                self._search_auto_switched = False
                self._view_polished_btn.blockSignals(True)
                self._view_raw_btn.blockSignals(True)
                self._view_polished_btn.setChecked(self._view_polished)
                self._view_raw_btn.setChecked(not self._view_polished)
                self._view_polished_btn.blockSignals(False)
                self._view_raw_btn.blockSignals(False)
                self._apply_copy_action_styles(has_polished)
        elif not self._search_query and self._search_auto_switched:
            self._view_polished = self._user_view_polished
            self._search_auto_switched = False
            self._view_polished_btn.blockSignals(True)
            self._view_raw_btn.blockSignals(True)
            self._view_polished_btn.setChecked(self._view_polished)
            self._view_raw_btn.setChecked(not self._view_polished)
            self._view_polished_btn.blockSignals(False)
            self._view_raw_btn.blockSignals(False)
            self._apply_copy_action_styles(has_polished)
        self._detail_search_context = search_context
        self._view_bar.setVisible(has_polished)
        self._sync_copy_raw_visibility(1, has_polished)
        show_polished = self._view_polished if has_polished else False
        self._set_detail_document(
            html=self._render_segments_html(segments, show_polished),
            session_id=session_id,
        )

    def _set_detail_document(
        self,
        *,
        html: str | None = None,
        plain: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """Replace the detail document and keep the latest turn in view.

        Segments render oldest-first, so the newest turn sits at the bottom.
        ``setHtml`` resets the scrollbar to the top; during a multi-turn
        session that refresh happens on every committed segment. Stay at the
        bottom while the reader is following the latest turn. If they have
        scrolled up into earlier turns, keep that offset across the refresh.
        """
        key = (html, plain, session_id)
        revision = self._details.document().revision()
        if getattr(self, "_detail_document_key", None) == (key, revision):
            return
        bar = self._details.verticalScrollBar()
        if session_id is not None:
            same = session_id == self._detail_session_id
            if same and not self._detail_follow_tail:
                self._detail_pending_anchor = bar.value()
            else:
                self._detail_follow_tail = True
                self._detail_pending_anchor = None
            self._detail_session_id = session_id
        else:
            self._detail_session_id = None
            self._detail_follow_tail = False
            self._detail_pending_anchor = None
        self._detail_scroll_lock = True
        self._detail_scroll_settle = True
        self._detail_scroll_gen += 1
        try:
            if html is not None:
                self._details.setHtml(html)
            else:
                self._details.setPlainText(plain or "")
        finally:
            self._detail_scroll_lock = False
        self._detail_document_key = (key, self._details.document().revision())
        # setHtml moves the caret to the start on a later event-loop turn,
        # which would undo a synchronous scroll. Re-apply after that reset.
        self._detail_scroll_timer.start(0)
        self._apply_detail_scroll()

    def _on_detail_scroll_timeout(self) -> None:
        self._finish_detail_scroll(self._detail_scroll_gen)

    def _finish_detail_scroll(self, generation: int) -> None:
        if generation != self._detail_scroll_gen:
            return
        self._apply_detail_scroll()
        if generation == self._detail_scroll_gen:
            self._detail_scroll_settle = False

    def _apply_detail_scroll(self) -> None:
        bar = self._details.verticalScrollBar()
        if self._detail_follow_tail:
            target = bar.maximum()
        elif self._detail_pending_anchor is not None:
            target = min(self._detail_pending_anchor, bar.maximum())
        else:
            return
        if bar.value() == target:
            return
        self._detail_scroll_lock = True
        bar.setValue(target)
        self._detail_scroll_lock = False

    def _on_detail_scrollbar_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._detail_scroll_lock:
            return
        # Layout after setHtml grows the range on a later pass. Re-apply once
        # the document height is known, including the first time the page is shown.
        self._apply_detail_scroll()

    def _on_detail_scrollbar_value_changed(self, value: int) -> None:
        if self._detail_scroll_lock or self._detail_scroll_settle:
            return
        bar = self._details.verticalScrollBar()
        maximum = bar.maximum()
        # setHtml briefly collapses the range to 0 before layout. That is not
        # the reader moving; leave the follow/anchor decision alone.
        if maximum <= 0:
            return
        self._detail_pending_anchor = None
        self._detail_follow_tail = value >= maximum - self._DETAIL_TAIL_SLACK

    def _render_segments_html(self, segments: list[SegmentRecord], show_polished: bool) -> str:
        from sayink.ui import design_tokens as tok

        mark_css = f"background: {tok.AMBER_SOFT}; color: {tok.TEXT};"
        blocks: list[str] = []
        many = len(segments) > 1
        show_speakers = history_shows_speakers(segments)
        for index, segment in enumerate(segments, start=1):
            if show_polished and segment.polished_text == _SUPPRESSED_POLISHED_MARKER:
                continue
            text = (segment.polished_text if show_polished else segment.raw_text) or ""
            text = text.strip() or (segment.raw_text or "").strip()
            if not text:
                continue
            if many or show_speakers:
                stamp = _safe_dt(_segment_clock_ms(segment)).strftime("%H:%M:%S")
                if show_speakers:
                    head = _speaker_heading(segment)
                else:
                    head = str(index)
                caption = f"{head} · {stamp}"
                if segment.duration_ms:
                    caption += f" · {_format_duration(segment.duration_ms)}"
                blocks.append(
                    f'<p style="margin:0 0 4px 0; color:{tok.TEXT_DIM};'
                    f' font-size:{tok.TYPE_CAPTION}px; letter-spacing:0;">{html.escape(caption)}</p>'
                )
            body = _highlight_html(text, self._search_query, mark_css).replace("\n", "<br>")
            blocks.append(
                f'<p style="margin:0 0 {20 if many else 0}px 0; color:{tok.TEXT};'
                f' font-size:{tok.READING_FONT_PX}px; line-height:{tok.READING_LINE_HEIGHT}%;">{body}</p>'
            )
        return "".join(blocks)

    def _render_multi_selection_html(self, sessions: list[SessionSummary]) -> str:
        from sayink.ui import design_tokens as tok

        rows = [
            f'<p style="margin:0 0 14px 0; color:{tok.TEXT_SEC}; font-size:{tok.TYPE_BODY_SM}px;">'
            f'已选 {len(sessions)} 条会话，可一起复制、合并、转为会议、导出或删除。'
            '复制与合并会按时间从早到晚拼接最终文本，有润色时使用润色版。</p>'
        ]
        for session in sorted(sessions, key=lambda s: s.created_at, reverse=True):
            preview = html.escape(" ".join((session.preview or "(无内容)").split()))
            rows.append(
                f'<p style="margin:0 0 8px 0; font-size:{tok.TYPE_BODY_SM}px;">'
                f'<span style="color:{tok.TEXT_DIM};">{html.escape(_session_title(session.created_at))}</span>'
                f'&nbsp;&nbsp;<span style="color:{tok.TEXT};">{preview}</span></p>'
            )
        return "".join(rows)

    def _on_selection_changed(self) -> None:
        selected = self._selected_session_ids()
        count = len(selected)
        if self._editing_session and (self._selection_mode or count != 1 or selected[0] != self._editing_session_id):
            if not self._leave_inline_edit_on_row_change():
                self._session_list.blockSignals(True)
                try:
                    for item in self.session_items():
                        match = item.data(Qt.ItemDataRole.UserRole) == self._editing_session_id
                        item.setSelected(match)
                        if match:
                            self._session_list.setCurrentItem(item)
                finally:
                    self._session_list.blockSignals(False)
                self._sync_row_selection()
                return
        if count > 1 and not self._selection_mode:
            self._set_selection_mode(True)
            return
        self._sync_row_selection()
        self._update_list_controls()
        has_polished = False
        if count == 1:
            has_polished = _session_has_polished(self._get_session_segments_effective(selected[0]))
        editing = self._editing_session
        view_tip_locked = "正在编辑中，请先保存或取消后再切换视图"
        self._view_bar.setEnabled(not editing)
        self._view_polished_btn.setEnabled(not editing)
        self._view_raw_btn.setEnabled(not editing)
        self._view_bar.setToolTip(view_tip_locked if editing else "")
        self._view_polished_btn.setToolTip(view_tip_locked if editing else "查看润色后的文本")
        self._view_raw_btn.setToolTip(view_tip_locked if editing else "查看未润色的原始识别文本")
        self._copy_btn.setEnabled(count >= 1 and not editing)
        self._apply_copy_action_styles(count == 1 and has_polished)
        self._sync_copy_raw_visibility(count, has_polished)
        polishing = self._polishing_session_id is not None
        polishing_this = polishing and count == 1 and selected[0] == self._polishing_session_id
        self._polish_btn.setVisible(not self._selection_mode and not editing)
        self._polish_btn.setEnabled(count == 1 and not polishing)
        action = self._llm_action_label()
        if polishing_this:
            total = len(getattr(self, "_polishing_chunks", ()))
            if total > 1:
                idx = min(total, getattr(self, "_polishing_chunk_index", 0) + 1)
                self._polish_btn.setText(f"正在{action} ({idx}/{total})")
            else:
                self._polish_btn.setText(f"正在{action}")
        else:
            self._polish_btn.setText(f"重新{action}" if has_polished else action)
        self._cancel_polish_btn.setVisible(polishing and not self._selection_mode and not editing)
        self._cancel_polish_btn.setEnabled(polishing)
        self._cancel_polish_btn.setText(f"取消{action}")
        self._edit_btn.setVisible(not self._selection_mode)
        self._edit_btn.setEnabled(count == 1 and not polishing)
        self._edit_btn.setText("保存" if editing else "编辑")
        if editing:
            self._edit_btn.setToolTip("保存对当前文本的修改")
        elif count == 1 and has_polished and not self._view_polished:
            self._edit_btn.setToolTip("直接编辑当前识别原文（修改过的段落会同步清除过期的旧润色结果）")
        else:
            self._edit_btn.setToolTip("直接编辑当前会话文本（修改保存为润色版，原文保持不变）")
        self._cancel_edit_btn.setVisible(editing and not self._selection_mode)
        self._merge_btn.setVisible(self._selection_mode)
        self._merge_btn.setEnabled(count >= 2)
        self._merge_btn.setText("合并")
        self._to_meeting_btn.setVisible(self._selection_mode)
        self._to_meeting_btn.setEnabled(count >= 1)
        self._to_meeting_btn.setText("转为会议")
        self._to_meeting_btn.setToolTip(
            "将勾选的多条会话按时间合并复制为一场会议，并打开会议工作台整理纪要"
            if self._selection_mode and count >= 2
            else "复制当前会话的分段生成会议记录，并打开会议工作台整理纪要"
        )
        self._to_meeting_action.setEnabled(count >= 1)
        self._export_btn.setVisible(not editing)
        self._export_btn.setEnabled(count > 0 and not editing)
        self._export_btn.setText(f"导出 {count} 条" if self._selection_mode else "导出")
        self._delete_btn.setEnabled(count > 0)
        self._delete_btn.setText(f"删除 {count} 条")
        self._delete_btn.setVisible(self._selection_mode)
        self._delete_action.setEnabled(count > 0)
        self._detail_more_btn.setVisible(not self._selection_mode and not editing)
        self._detail_more_btn.setEnabled(count > 0)
        for btn in (
            self._view_polished_btn,
            self._view_raw_btn,
            self._copy_btn,
            self._copy_raw_btn,
            self._polish_btn,
            self._cancel_polish_btn,
            self._edit_btn,
            self._cancel_edit_btn,
            self._merge_btn,
            self._to_meeting_btn,
            self._export_btn,
            self._detail_more_btn,
            self._delete_btn,
            self._selection_mode_btn,
            self._select_all_btn,
            self._manage_btn,
            self._metadata_btn,
        ):
            btn.ensurePolished()
            pad = 28 if btn is self._copy_btn else 24
            btn.setMinimumWidth(btn.fontMetrics().horizontalAdvance(btn.text()) + pad)
        self._view_bar.updateGeometry()
        if self._selection_mode:
            self._set_detail_chips([])
            self._detail_stats.clear()
            self._view_bar.hide()
            self._detail_title.setText(f"已选 {count} 条会话" if count else "选择要管理的会话")
            self._set_detail_document(html=self._render_multi_selection_html(self._selected_sessions()))
        elif count == 1:
            if not editing:
                self._expand_session(self._single_selected_item())
        elif self.session_count():
            self._set_detail_chips([])
            self._detail_stats.clear()
            self._view_bar.hide()
            self._detail_title.setText("会话详情")
            self._set_detail_document(plain="选择一条转写查看分段内容")
        else:
            self._detail_stats.clear()
            self._set_detail_chips([])
            self._view_bar.hide()

    def _selected_session_ids(self) -> list[str]:
        return [
            item.data(Qt.ItemDataRole.UserRole)
            for item in self._session_list.selectedItems()
            if item.data(Qt.ItemDataRole.UserRole)
        ]

    def _selected_sessions(self) -> list[SessionSummary]:
        return [
            self._sessions_by_id[sid]
            for sid in self._selected_session_ids()
            if sid in self._sessions_by_id
        ]

    def set_open_session(self, session_id: str | None) -> None:
        """Session still receiving transcript rows; delete and merge leave it alone."""
        self._open_session_id = session_id or None

    def _active_session_id(self) -> str | None:
        ids = self._selected_session_ids()
        if len(ids) == 1:
            return ids[0]
        return None

    # ── actions ───────────────────────────────────────────────────

    @staticmethod
    def _paragraph_segment_similarity(part: str, seg: SegmentRecord) -> float:
        import difflib

        clean_part = " ".join(part.split())
        clean_part = re.sub(r"^(?:说话人|发言人|speaker)\s*\d+\s*[：:]\s*", "", clean_part, flags=re.IGNORECASE)
        if not clean_part:
            return 0.0
        best = 0.0
        for raw_cand in (seg.corrected_text, seg.polished_text, seg.raw_text):
            if not raw_cand or raw_cand == _SUPPRESSED_POLISHED_MARKER:
                continue
            cand = " ".join(str(raw_cand).split())
            if not cand:
                continue
            if clean_part == cand:
                return 2.0
            shorter, longer = min(len(clean_part), len(cand)), max(len(clean_part), len(cand))
            if shorter >= 2 and (clean_part in cand or cand in clean_part):
                score = 1.0 + 0.5 * (shorter / longer)
            else:
                score = difflib.SequenceMatcher(None, clean_part, cand).ratio()
            if score > best:
                best = score
        return best

    def _map_edited_text_to_segments(
        self,
        segments: list[SegmentRecord],
        text: str,
        *,
        merge_extra: bool = True,
    ) -> dict[int, str] | None:
        ordered = _segments_in_order(segments)
        if not ordered:
            return {}
        cleaned = text.strip()
        if len(ordered) == 1:
            return {ordered[0].seq: cleaned}
        parts = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
        if not parts:
            return {seg.seq: _SUPPRESSED_POLISHED_MARKER for seg in ordered}
        active = [
            seg
            for seg in ordered
            if seg.polished_text != _SUPPRESSED_POLISHED_MARKER
            and ((seg.corrected_text or "").strip() or (seg.polished_text or "").strip() or (seg.raw_text or "").strip())
        ] or ordered
        out: dict[int, str] = {seg.seq: _SUPPRESSED_POLISHED_MARKER for seg in ordered}
        if len(parts) > len(active):
            if not merge_extra:
                return None
            n = len(active)
            for i in range(n - 1):
                out[active[i].seq] = parts[i]
            out[active[n - 1].seq] = "\n\n".join(parts[n - 1 :])
            return out
        if len(parts) == len(active):
            for seg, part in zip(active, parts, strict=True):
                out[seg.seq] = part
            return out
        # Fewer paragraphs than active segments: monotonically align paragraphs to
        # their best-matching original segments so deleting an early/middle paragraph
        # preserves downstream speaker IDs and timestamps instead of shifting them.
        m = len(active)
        k = len(parts)
        neg_inf = -1e9
        dp = [[neg_inf] * m for _ in range(k)]
        back = [[-1] * m for _ in range(k)]
        for i in range(m - k + 1):
            dp[0][i] = self._paragraph_segment_similarity(parts[0], active[i]) + (m - i) * 1e-5
        for j in range(1, k):
            best_prev = neg_inf
            best_idx = -1
            max_i = m - (k - j)
            for i in range(j, max_i + 1):
                prev_i = i - 1
                if dp[j - 1][prev_i] > best_prev:
                    best_prev = dp[j - 1][prev_i]
                    best_idx = prev_i
                score = self._paragraph_segment_similarity(parts[j], active[i]) + (m - i) * 1e-5
                dp[j][i] = best_prev + score
                back[j][i] = best_idx
        last_i = max(range(k - 1, m), key=lambda idx: dp[k - 1][idx])
        chosen: list[int] = [0] * k
        cur = last_i
        for j in range(k - 1, -1, -1):
            chosen[j] = cur
            cur = back[j][cur]
        for j, seg_idx in enumerate(chosen):
            out[active[seg_idx].seq] = parts[j]
        return out

    def _verify_store_ticket(self, ticket: object, *, timeout: float = 2.0) -> bool:
        """Verify an async HistoryStore write ticket (compatible with FakeHistoryStore returning None)."""
        if getattr(self._store, "disabled", False):
            return False
        flush_ticket = getattr(self._store, "flush_ticket", None)
        flush = getattr(self._store, "flush", None)
        if isinstance(ticket, int) and not isinstance(ticket, bool):
            if ticket <= 0:
                return False
            if callable(flush_ticket):
                return bool(flush_ticket(ticket, timeout=timeout))
            if callable(flush):
                try:
                    return bool(flush(timeout=timeout, since_ticket=ticket))
                except TypeError:
                    return bool(flush(timeout=timeout))
            return True
        if callable(flush):
            return bool(flush(timeout=timeout))
        return True

    def _update_raw_segments(self, session_id: str, raw_by_seq: dict[int, str]) -> object:
        raw_updater = getattr(self._store, "enqueue_update_raw", None)
        if callable(raw_updater):
            return raw_updater(session_id, raw_by_seq)
        enqueue_write = getattr(self._store, "enqueue_write", None)
        if callable(enqueue_write):
            suppressed = [
                (_SUPPRESSED_POLISHED_MARKER, session_id, int(seq))
                for seq, val in raw_by_seq.items()
                if str(val) == _SUPPRESSED_POLISHED_MARKER
            ]
            updated = [
                (str(val), str(val), str(val), session_id, int(seq))
                for seq, val in raw_by_seq.items()
                if str(val) != _SUPPRESSED_POLISHED_MARKER
            ]

            def _write_raw(conn) -> None:
                if suppressed:
                    conn.executemany(
                        "UPDATE history SET raw_text = '', polished_text = ?, corrected_text = '' "
                        "WHERE session_id = ? AND seq = ?",
                        suppressed,
                    )
                if updated:
                    conn.executemany(
                        "UPDATE history SET "
                        "polished_text = CASE WHEN raw_text != ? THEN '' ELSE polished_text END, "
                        "corrected_text = CASE WHEN raw_text != ? THEN '' ELSE corrected_text END, "
                        "raw_text = ? WHERE session_id = ? AND seq = ?",
                        updated,
                    )

            return enqueue_write(_write_raw)
        segs_map = getattr(self._store, "segments", None)
        if isinstance(segs_map, dict) and session_id in segs_map:
            rebuilt: list[SegmentRecord] = []
            for s in segs_map[session_id]:
                if s.seq not in raw_by_seq:
                    rebuilt.append(s)
                    continue
                val = str(raw_by_seq[s.seq])
                if val == _SUPPRESSED_POLISHED_MARKER:
                    rebuilt.append(replace(s, raw_text="", polished_text=_SUPPRESSED_POLISHED_MARKER, corrected_text=""))
                elif val != s.raw_text:
                    rebuilt.append(replace(s, raw_text=val, polished_text="", corrected_text=""))
                else:
                    rebuilt.append(s)
            segs_map[session_id] = rebuilt
        return None

    def _on_edit_clicked(self) -> None:
        if self._editing_session:
            self._save_inline_edit()
        else:
            self._start_inline_edit()

    def _settle_pending_merge(self) -> bool:
        """Write a merge still inside its undo window before anything edits,
        re-polishes, promotes or deletes those rows. While the merge is only
        previewed, the detail pane shows re-numbered virtual rows that do not
        exist in the DB; an edit mapped onto them would land on the wrong
        rows. Returns True when a merge was committed."""
        if not self._pending_merge:
            return False
        snapshot = list(self._pending_merge)
        self._undo_timer.stop()
        ticket = self._commit_pending_merge_now()
        if not self._verify_store_ticket(ticket, timeout=2.0):
            self._pending_merge = snapshot
            self._show_feedback("未能完成合并，请稍后重试")
            self._refresh_toast()
            return False
        self._toast.hide()
        return True

    def _start_inline_edit(self) -> None:
        session_id = self._active_session_id()
        if not session_id:
            return
        if self._pending_merge:
            if not self._settle_pending_merge():
                return
            self.refresh()
            session_id = self._active_session_id() or session_id
        segments = _segments_in_order(self._get_session_segments_effective(session_id))
        if not segments:
            return
        has_polished = _session_has_polished(segments)
        show_polished = self._view_polished if has_polished else False
        self._editing_raw_mode = has_polished and not self._view_polished
        chunks = []
        for seg in segments:
            if show_polished and seg.polished_text == _SUPPRESSED_POLISHED_MARKER:
                continue
            t = (seg.polished_text if show_polished else seg.raw_text) or ""
            t = t.strip() or (seg.raw_text or "").strip()
            if t:
                chunks.append(t)
        self._editing_session = True
        self._editing_session_id = session_id
        self._editing_original_text = "\n\n".join(chunks)
        self._detail_scroll_timer.stop()
        self._details.setReadOnly(False)
        self._paint_history_styles()
        self._details.setPlainText(self._editing_original_text)
        cursor = self._details.textCursor()
        cursor.movePosition(cursor.MoveOperation.Start)
        self._details.setTextCursor(cursor)
        self._details.verticalScrollBar().setValue(0)
        self._details.setFocus()
        self._on_selection_changed()

    def _exit_inline_edit_state(self) -> None:
        self._editing_session = False
        self._editing_session_id = None
        self._editing_original_text = ""
        self._editing_raw_mode = False
        self._details.setReadOnly(True)
        self._paint_history_styles()

    def _leave_inline_edit_on_row_change(self) -> bool:
        """The user clicked another row mid-edit: keep what they typed (like
        the meeting page's draft autosave) instead of discarding it silently."""
        changed = self._details.toPlainText().strip() != self._editing_original_text.strip()
        if changed and self._details.toPlainText().strip():
            if not self._save_inline_edit(refresh=False):
                return False
            QTimer.singleShot(0, self.refresh)
            return True
        self._exit_inline_edit_state()
        return True

    def _cancel_inline_edit(self) -> None:
        if not self._editing_session:
            return
        self._exit_inline_edit_state()
        self._on_selection_changed()

    @property
    def pending_glossary_suggestion(self) -> tuple[str, str] | None:
        """Latest ``(term, variant)`` candidate detected from a saved session edit."""
        return self._pending_glossary_suggestion

    def edit_selected_session(self, new_text: str) -> bool:
        """Public contract method to enter inline edit on the selected session and commit ``new_text``."""
        self._start_inline_edit()
        if not self._editing_session:
            return False
        self._details.setPlainText(new_text)
        return self._save_inline_edit()

    def accept_glossary_suggestion(self) -> bool:
        """Persist the pending ``(term, variant)`` suggestion into ``stt.glossary``."""
        suggestion = self._pending_glossary_suggestion
        self._pending_glossary_suggestion = None
        if hasattr(self, "_learn_glossary_btn"):
            self._learn_glossary_btn.hide()
        if suggestion is None or self._config is None:
            return False
        from sayink.asr_correction import (
            format_glossary_suggestion_label,
            persist_glossary_learning,
        )

        term, variant = suggestion
        if not persist_glossary_learning(self._config, term, variant):
            return False
        self.glossary_updated.emit()
        self._show_feedback(f"已加入自定义词汇：{format_glossary_suggestion_label(term, variant)}")
        return True

    def _save_inline_edit(self, *, refresh: bool = True, strict_paragraphs: bool = False) -> bool:
        if not self._editing_session or not self._editing_session_id:
            return True
        session_id = self._editing_session_id
        editing_raw = getattr(self, "_editing_raw_mode", False)
        original_edit_text = self._editing_original_text
        new_text = self._details.toPlainText().strip()
        segments = _segments_in_order(self._get_session_segments_effective(session_id))
        if not new_text or not segments:
            self._exit_inline_edit_state()
        else:
            mapping = self._map_edited_text_to_segments(
                segments, new_text, merge_extra=not strict_paragraphs
            )
            if mapping is None:
                self._show_feedback("空行比段落多，修改未保存。请点击「保存」确认合并或去掉多余空行。")
                return False
            if getattr(self._store, "disabled", False):
                self._show_feedback("未能保存修改")
                return False
            if editing_raw:
                ticket = self._update_raw_segments(session_id, mapping)
            else:
                updater = getattr(self._store, "enqueue_update_polished", None)
                ticket = updater(session_id, mapping) if callable(updater) else 0
            if not self._verify_store_ticket(ticket, timeout=2.0):
                self._show_feedback("未能保存修改")
                return False
            self._exit_inline_edit_state()
            after_segments = _segments_in_order(self._get_session_segments_effective(session_id))
            target_polished = (not editing_raw) and _session_has_polished(after_segments)
            self._view_polished = target_polished
            self._user_view_polished = target_polished
            self._search_auto_switched = False
            self._view_polished_btn.blockSignals(True)
            self._view_raw_btn.blockSignals(True)
            self._view_polished_btn.setChecked(target_polished)
            self._view_raw_btn.setChecked(not target_polished)
            self._view_polished_btn.blockSignals(False)
            self._view_raw_btn.blockSignals(False)
            base_msg = "已保存原文修改" if editing_raw else "已保存修改"
            suggestion = None
            if self._config is not None:
                from sayink.asr_correction import extract_learned_correction_pair

                suggestion = extract_learned_correction_pair(
                    original_edit_text,
                    new_text,
                    self._config.get("stt.glossary", []) or [],
                )
            if suggestion is not None and not (self._pending_delete or self._pending_merge):
                from sayink.asr_correction import format_glossary_suggestion_label

                self._pending_glossary_suggestion = suggestion
                label = format_glossary_suggestion_label(*suggestion)
                self._show_feedback(
                    f"{base_msg} · 识别出改词「{label}」",
                    learn_glossary=True,
                    duration_ms=6000,
                )
            else:
                self._pending_glossary_suggestion = None
                self._show_feedback(base_msg)
        if refresh:
            self.refresh()
        return True

    def has_unsaved_inline_edit(self) -> bool:
        """Return True when an inline session edit is open with unsaved text changes."""
        if not getattr(self, "_editing_session", False) or not self._editing_session_id:
            return False
        current_text = self._details.toPlainText().strip()
        return bool(current_text and current_text != self._editing_original_text.strip())

    def try_leave(self) -> bool:
        """Save or close an open inline session edit before switching sidebar pages.

        Returns False when the edit cannot be mapped or written, keeping the
        inline editor, draft text, and feedback toast visible on History.
        """
        if not getattr(self, "_editing_session", False) or not self._editing_session_id:
            return True
        if not self.has_unsaved_inline_edit():
            self._exit_inline_edit_state()
            self._on_selection_changed()
            return True
        return self._save_inline_edit(strict_paragraphs=True)

    def hideEvent(self, event) -> None:
        if getattr(self, "_editing_session", False):
            self.try_leave()
        super().hideEvent(event)

    def _ensure_polisher(self):
        if self._polisher is None:
            from sayink.text_polisher import TextPolisher

            self._polisher = TextPolisher(self)
            self._polisher.polish_complete.connect(self._on_polish_complete)
            self._polisher.polish_error.connect(self._on_polish_error)
        return self._polisher

    def _llm_mode(self) -> str:
        from sayink.text_polisher import LLM_MODE_POLISH, normalize_llm_mode

        if self._config is None:
            return LLM_MODE_POLISH
        return normalize_llm_mode(self._config.get("llm.mode", LLM_MODE_POLISH))

    def _llm_action_label(self) -> str:
        """The AI action is whatever「AI 服务 → 处理方式」says, same as live dictation."""
        from sayink.text_polisher import LLM_MODE_CORRECT

        return "纠错" if self._llm_mode() == LLM_MODE_CORRECT else "润色"

    def _polish_selected_session(self) -> None:
        session_id = self._active_session_id()
        if not session_id or self._polishing_session_id is not None:
            return
        from sayink.text_polisher import polish_settings_complete, prompt_config_key

        config = self._config
        api_url = str(config.get("llm.api_url", "") or "") if config is not None else ""
        api_key = str(config.get("llm.api_key", "") or "") if config is not None else ""
        model_name = str(config.get("llm.model_name", "") or "") if config is not None else ""
        # Same prompt key, mode and glossary as the live pipeline, so the stored
        # text matches what the user would have got at dictation time.
        mode = self._llm_mode()
        prompt = str(config.get(prompt_config_key(mode), "") or "") if config is not None else ""
        glossary = config.get("stt.glossary", []) if config is not None else []
        if not polish_settings_complete(api_url, api_key, model_name):
            self._show_feedback("请先在 AI 服务中配置接口与模型")
            self.ai_settings_requested.emit()
            return
        if config is not None and not bool(config.get("llm.enabled", False)):
            if not confirm_polish_while_disabled(self):
                return
        if self._pending_merge:
            if not self._settle_pending_merge():
                return
            self.refresh()
            session_id = self._active_session_id() or session_id
        from sayink.ui.history_polish import plan_history_polish_chunks

        segments = _segments_in_order(self._get_session_segments_effective(session_id))
        chunks = plan_history_polish_chunks(segments)
        if not chunks:
            return
        self._polishing_session_id = session_id
        self._polishing_chunks = chunks
        self._polishing_chunk_index = 0
        self._polishing_replies = []
        self._polishing_mode = mode
        self._polishing_glossary = list(glossary) if isinstance(glossary, list) else []
        self._polishing_request = {
            "api_url": api_url,
            "api_key": api_key,
            "model_name": model_name,
            "prompt": prompt,
            "proxy_mode": config.get("llm.proxy_mode", "system") if config is not None else "system",
            "proxy_bypass_suffixes": str(config.get("llm.proxy_bypass_suffixes", "") or "") if config is not None else "",
        }
        self._dispatch_polish_chunk()

    def _clear_polish_state(self) -> None:
        self._polishing_session_id = None
        self._polishing_chunks = []
        self._polishing_chunk_index = 0
        self._polishing_replies = []
        self._polishing_request = {}

    def _dispatch_polish_chunk(self) -> None:
        chunk = self._polishing_chunks[self._polishing_chunk_index]
        self._polishing_raw = chunk.raw_text
        self._on_selection_changed()
        req = self._polishing_request
        polisher = self._ensure_polisher()
        polisher.polish(
            chunk.raw_text,
            req["api_url"],
            req["api_key"],
            req["model_name"],
            req["prompt"],
            mode=self._polishing_mode,
            glossary=self._polishing_glossary,
            proxy_mode=req["proxy_mode"],
            proxy_bypass_suffixes=req["proxy_bypass_suffixes"],
        )

    def _polish_rejection(self, polished_text: str) -> str:
        """Why the reply must not replace the stored text; empty when it may.

        The live pipeline falls back to the raw words when a reply fails the
        fidelity guard; the history action keeps the same bar instead of
        saving a rewrite that dropped a number or flipped a negation.
        """
        from sayink.asr_correction import correction_rejection_reason
        from sayink.polish_fidelity import polish_rejection_reason
        from sayink.text_polisher import LLM_MODE_CORRECT

        raw = getattr(self, "_polishing_raw", "")
        if not raw:
            return ""
        if getattr(self, "_polishing_mode", "") == LLM_MODE_CORRECT:
            return correction_rejection_reason(raw, polished_text, getattr(self, "_polishing_glossary", ()))
        return polish_rejection_reason(raw, polished_text)

    def _cancel_polish(self, *, silent: bool = False) -> None:
        if self._polishing_session_id is None:
            return
        action = self._llm_action_label()
        self._clear_polish_state()
        if self._polisher is not None and callable(getattr(self._polisher, "cancel", None)):
            self._polisher.cancel()
        self._on_selection_changed()
        if not silent:
            self._show_feedback(f"已取消{action}")

    def _on_polish_complete(self, polished_text: str) -> None:
        session_id = self._polishing_session_id
        chunks = list(getattr(self, "_polishing_chunks", ()))
        idx = int(getattr(self, "_polishing_chunk_index", 0))
        if not session_id:
            self._clear_polish_state()
            self._on_selection_changed()
            return
        if any(s.session_id == session_id for s in self._pending_delete):
            self._clear_polish_state()
            self._on_selection_changed()
            return
        cleaned = (polished_text or "").strip()
        label = "纠错" if getattr(self, "_polishing_mode", "") == "correct" else "润色"
        prefix = f"第 {idx + 1}/{len(chunks)} 段" if len(chunks) > 1 else ""
        if not cleaned:
            self._clear_polish_state()
            if prefix:
                self._show_feedback(f"{prefix}{label}结果为空，已保留原文")
            self.refresh()
            return
        reason = self._polish_rejection(cleaned)
        if reason:
            logger.warning("历史%s%s结果未通过保真检查（%s），未保存", prefix, label, reason)
            self._clear_polish_state()
            self._show_feedback(f"{prefix}{label}结果未通过保真检查（{reason}），已保留原文")
            self.refresh()
            return
        if chunks:
            self._polishing_replies.append(cleaned)
            if idx + 1 < len(chunks):
                self._polishing_chunk_index = idx + 1
                self._dispatch_polish_chunk()
                return
            from sayink.ui.history_polish import assemble_polished_segments

            replies = list(self._polishing_replies)
            self._clear_polish_state()
            mapping = assemble_polished_segments(chunks, replies, self._map_edited_text_to_segments)
        else:
            self._clear_polish_state()
            segments = _segments_in_order(self._get_session_segments_effective(session_id))
            mapping = self._map_edited_text_to_segments(segments, cleaned)
        if mapping is None:
            self._show_feedback(f"{label}结果分段与原文不一致，未保存")
            self.refresh()
            return
        updater = getattr(self._store, "enqueue_update_polished", None)
        ticket = updater(session_id, mapping) if callable(updater) else 0
        if not self._verify_store_ticket(ticket, timeout=2.0):
            self._show_feedback(f"未能保存{label}结果，已保留原文")
            self.refresh()
            return
        self._view_polished = True
        self._user_view_polished = True
        self._search_auto_switched = False
        self._view_polished_btn.blockSignals(True)
        self._view_raw_btn.blockSignals(True)
        self._view_polished_btn.setChecked(True)
        self._view_raw_btn.setChecked(False)
        self._view_polished_btn.blockSignals(False)
        self._view_raw_btn.blockSignals(False)
        self._show_feedback(f"已完成{label}")
        self.refresh()

    def _on_polish_error(self, error_msg: str) -> None:
        chunks = list(getattr(self, "_polishing_chunks", ()))
        idx = int(getattr(self, "_polishing_chunk_index", 0))
        self._clear_polish_state()
        self._on_selection_changed()
        prefix = f"第 {idx + 1}/{len(chunks)} 段：" if len(chunks) > 1 else ""
        self._show_feedback(f"{prefix}{error_msg}" if error_msg else f"{prefix}{self._llm_action_label()}失败，请稍后重试")

    def _promote_selected_to_meeting(self) -> None:
        ids = self._selected_session_ids()
        if not ids:
            return
        # The promoted meeting reads the rows on another connection: a merge
        # still in the writer queue would leave the newer sessions out of it.
        if self._pending_merge and not self._settle_pending_merge():
            return
        from sayink.meeting_store import MeetingStore

        promoter = getattr(self._store, "create_meeting_from_sessions", None)
        if callable(promoter):
            record = promoter(ids)
        else:
            meeting_store = MeetingStore(self._store)
            record = meeting_store.create_meeting_from_sessions(ids)
            meeting_store.flush(timeout=2.0)
        if record is None:
            self._show_feedback("无法转为会议：未找到有效分段")
            return
        if self._selection_mode:
            self._set_selection_mode(False)
        self._show_feedback("已转为会议")
        self.meeting_created.emit(record.id)

    def _joined_effective_text(self, sessions: list[SessionSummary]) -> str:
        parts: list[str] = []
        for session in sorted(sessions, key=lambda item: item.created_at):
            body = _session_body(self._get_session_segments_effective(session.session_id)).strip()
            if body:
                parts.append(body)
        return "\n\n".join(parts)

    def _copy_joined_effective(self, sessions: list[SessionSummary]) -> None:
        text = self._joined_effective_text(sessions)
        if not text:
            return
        self._copy_with_feedback(text, f"已复制 {len(sessions)} 项")

    def _copy_with_feedback(self, text: str, done_text: str) -> None:
        self._show_feedback(done_text if copy_text(text) else COPY_FAILED_TEXT)

    def _copy_selected_raw(self) -> None:
        sessions = self._selected_sessions()
        if len(sessions) > 1:
            self._copy_joined_effective(sessions)
            return
        session_id = self._active_session_id()
        if not session_id:
            return
        segments = self._get_session_segments_effective(session_id)
        ordered = _segments_in_order(segments)
        show_speakers = history_shows_speakers(ordered)
        text = "\n\n".join(
            _labeled_text(segment, segment.raw_text, show_speakers=show_speakers)
            for segment in ordered
            if segment.raw_text.strip()
        )
        self._copy_with_feedback(text, "已复制原文" if _session_has_polished(segments) else "已复制")

    def _copy_selected_polished(self) -> None:
        session_id = self._active_session_id()
        if not session_id:
            return
        segments = self._get_session_segments_effective(session_id)
        self._copy_with_feedback(_session_body(segments), "已复制润色文本")

    def _copy_selected_effective(self) -> None:
        sessions = self._selected_sessions()
        if self._selection_mode:
            self._copy_joined_effective(sessions)
            return
        if self._copy_follows_raw_view(self._current_selection_has_polished()):
            self._copy_selected_raw()
        else:
            self._copy_selected_polished()

    def _show_feedback(
        self,
        text: str,
        *,
        learn_glossary: bool = False,
        duration_ms: int = 2200,
    ) -> None:
        if not learn_glossary:
            self._pending_glossary_suggestion = None
        self._transient_active = True
        has_undo = bool(self._pending_delete or self._pending_merge)
        if self._pending_delete and "可撤销" not in text:
            display_text = f"{text} · 可撤销删除"
        elif self._pending_merge and "可撤销" not in text:
            display_text = f"{text} · 可撤销合并"
        else:
            display_text = text
        self._feedback_label.setText(display_text)
        self._learn_glossary_btn.setVisible(bool(learn_glossary and not has_undo))
        self._undo_btn.setVisible(has_undo)
        self._toast.reposition()
        self._toast.show()
        self._feedback_timer.start(duration_ms)

    def _end_transient_feedback(self) -> None:
        self._transient_active = False
        self._pending_glossary_suggestion = None
        self._learn_glossary_btn.hide()
        self._refresh_toast()

    def _refresh_toast(self) -> None:
        if self._transient_active:
            return
        if self._pending_delete:
            merged = "（之前的合并已生效）" if self._merge_committed_by_delete else ""
            self._feedback_label.setText(f"已删除 {len(self._pending_delete)} 项{merged} · 8 秒内可撤销删除")
            self._undo_btn.setVisible(True)
            self._toast.reposition()
            self._toast.show()
        elif self._pending_merge:
            self._feedback_label.setText(f"已合并 {len(self._pending_merge)} 项 · 8 秒内可撤销")
            self._undo_btn.setVisible(True)
            self._toast.reposition()
            self._toast.show()
        else:
            self._toast.hide()

    def _merge_selected_sessions(self) -> None:
        sessions = self._selected_sessions()
        if len(sessions) < 2:
            return
        if self._open_session_id and any(s.session_id == self._open_session_id for s in sessions):
            self._show_feedback("这场正在转写，请先结束再合并")
            return
        if self._pending_delete:
            self._commit_pending_delete_now()
        if self._pending_merge:
            self._commit_pending_merge_now()
        ordered = sorted(sessions, key=lambda s: s.created_at)
        target_id = ordered[0].session_id
        self._pending_merge = ordered
        self._set_selection_mode(False)
        self.refresh()
        for item in self.session_items():
            if item.data(Qt.ItemDataRole.UserRole) == target_id:
                self._session_list.setCurrentItem(item)
                item.setSelected(True)
                break
        self._transient_active = False
        self._feedback_timer.stop()
        self._refresh_toast()
        self._undo_timer.start()

    def _delete_selected_sessions(self) -> None:
        selected = self._selected_sessions()
        if not selected:
            return
        blocked = [s for s in selected if s.session_id == self._open_session_id]
        deletable = [s for s in selected if s not in blocked]
        if not deletable:
            self._show_feedback("这场正在转写，请先结束再删除")
            return
        # Deleting the merged row means the merge itself is final; the toast
        # says so, since its own undo window is forfeited here.
        had_pending_merge = bool(self._pending_merge)
        if had_pending_merge and not self._settle_pending_merge():
            return
        self._merge_committed_by_delete = had_pending_merge
        # Undo replaces the confirmation dialog: one safety net, not two.
        ids = {s.session_id for s in deletable}
        if self._polishing_session_id in ids:
            self._cancel_polish(silent=True)
        self._pending_delete.extend(deletable)
        self._load_sessions([
            session for session in self._sessions_by_id.values()
            if session.session_id not in ids
        ])
        self._transient_active = False
        self._feedback_timer.stop()
        self._refresh_toast()
        self._undo_timer.start()

    def _undo_pending_action(self) -> None:
        if self._pending_delete:
            self._undo_pending_delete()
        elif self._pending_merge:
            self._undo_pending_merge()

    def _undo_pending_delete(self) -> None:
        if not self._pending_delete:
            return
        self._undo_timer.stop()
        self._pending_delete = []
        self._toast.hide()
        self.refresh()

    def _undo_pending_merge(self) -> None:
        if not self._pending_merge:
            return
        self._undo_timer.stop()
        self._pending_merge = []
        self._toast.hide()
        self.refresh()

    def flush_pending_delete(self) -> None:
        """Apply a delete or merge still inside its undo window, e.g. before quitting."""
        self._undo_timer.stop()
        self._commit_pending_undo()

    def _commit_pending_undo(self) -> None:
        if self._pending_delete:
            self._commit_pending_delete()
        elif self._pending_merge:
            self._commit_pending_merge()

    def _commit_pending_delete_now(self) -> None:
        if not self._pending_delete:
            return
        ids = [session.session_id for session in self._pending_delete]
        self._pending_delete = []
        self._store.enqueue_delete_sessions(ids)

    def _commit_pending_delete(self) -> None:
        if not self._pending_delete:
            return
        self._commit_pending_delete_now()
        self._toast.hide()
        QTimer.singleShot(250, self.refresh)

    def _commit_pending_merge_now(self) -> object:
        if len(self._pending_merge) < 2:
            self._pending_merge = []
            return None
        ordered = sorted(self._pending_merge, key=lambda s: s.created_at)
        target_id = ordered[0].session_id
        ids = [s.session_id for s in ordered]
        self._pending_merge = []
        merger = getattr(self._store, "enqueue_merge_sessions", None)
        if callable(merger):
            return merger(target_id, ids)
        return 0

    def _commit_pending_merge(self) -> None:
        if not self._pending_merge:
            return
        self._commit_pending_merge_now()
        self._toast.hide()
        QTimer.singleShot(250, self.refresh)

    def _clear_all_history(self) -> None:
        counter = getattr(self._store, "count_sessions", None)
        count = counter() if callable(counter) else None
        from sayink.ui.prompts import retire_modal_dialog

        clear_dlg = _ClearHistoryDialog(self, session_count=count)
        try:
            if clear_dlg.exec() != QDialog.DialogCode.Accepted:
                return
        finally:
            retire_modal_dialog(clear_dlg)
        self._cancel_polish(silent=True)
        self._undo_timer.stop()
        self._feedback_timer.stop()
        self._transient_active = False
        self._pending_delete = []
        self._pending_merge = []
        self._toast.hide()
        self._store.enqueue_delete_all()
        QTimer.singleShot(250, self.refresh)

    def _export_selected(self) -> None:
        sessions = self._selected_sessions()
        if not sessions:
            return
        if len(sessions) == 1:
            self._export_single(sessions[0])
        else:
            self._export_batch(sessions)

    @staticmethod
    def _resolve_export_kind(path: str, selected_filter: str) -> str:
        filt = (selected_filter or "").strip()
        lower = path.lower()
        if filt.startswith("JSON") or lower.endswith(".json"):
            return "json"
        if filt.startswith("CSV") or lower.endswith(".csv"):
            return "csv"
        if filt.startswith("纯文本") or lower.endswith(".txt"):
            return "txt"
        return "md"

    def _confirm_adjusted_overwrite(self, raw_path: str, target_path: str) -> bool:
        if Path(raw_path) == Path(target_path) or not Path(target_path).exists():
            return True
        from sayink.ui.prompts import confirm

        return confirm(
            self,
            "覆盖已有文件",
            f"目标文件「{Path(target_path).name}」已存在，是否覆盖？",
            accept="覆盖",
            destructive=True,
        )

    def _export_single(self, session: SessionSummary) -> None:
        default = export_save_path(suggest_single_export_filename(session))
        with native_file_dialog(self):
            raw_path, selected_filter = QFileDialog.getSaveFileName(
                self,
                "导出历史",
                default,
                "Markdown (*.md);;纯文本 (*.txt);;CSV 表格 (*.csv);;JSON (*.json)",
            )
        if not raw_path:
            return
        kind = self._resolve_export_kind(raw_path, selected_filter)
        path = _with_history_export_suffix(raw_path, kind)
        if not self._confirm_adjusted_overwrite(raw_path, path):
            return
        segments = self._get_session_segments_effective(session.session_id)
        has_polished = _session_has_polished(segments)
        prefer_raw = has_polished and not self._view_polished
        try:
            if kind == "json":
                text = build_single_session_json(session, segments, prefer_raw=prefer_raw)
            elif kind == "csv":
                text = build_single_session_csv(session, segments, prefer_raw=prefer_raw)
            elif kind == "txt":
                text = build_single_session_plain(session, segments, prefer_raw=prefer_raw)
            else:
                text = build_single_session_markdown(session, segments, prefer_raw=prefer_raw)
            atomic_write_text(
                path,
                text,
                encoding="utf-8",
                newline="" if kind == "csv" else None,
            )
        except PermissionError as exc:
            alert_error(self, "导出失败", f"目标文件可能正被其他程序占用，无法写入：{exc}")
            return
        except OSError as exc:
            alert_error(self, "导出失败", f"无法写入文件：{exc}")
            return
        self._show_feedback("已导出历史")

    def _export_batch(self, sessions: list[SessionSummary]) -> None:
        default = export_save_path(suggest_batch_export_filename())
        with native_file_dialog(self):
            raw_path, selected_filter = QFileDialog.getSaveFileName(
                self,
                "批量导出历史",
                default,
                "Markdown (*.md);;CSV 表格 (*.csv);;JSON (*.json)",
            )
        if not raw_path:
            return
        filt = (selected_filter or "").strip()
        lower = raw_path.lower()
        if filt.startswith("JSON") or lower.endswith(".json"):
            kind = "json"
        elif filt.startswith("CSV") or lower.endswith(".csv"):
            kind = "csv"
        else:
            kind = "md"
        path = _with_history_export_suffix(raw_path, kind)
        if not self._confirm_adjusted_overwrite(raw_path, path):
            return
        prefer_raw = False
        segments_by_session = {
            s.session_id: self._get_session_segments_effective(s.session_id)
            for s in sessions
        }
        try:
            if kind == "json":
                text = build_batch_export_json(sessions, segments_by_session, prefer_raw=prefer_raw)
            elif kind == "csv":
                text = build_batch_export_csv(sessions, segments_by_session, prefer_raw=prefer_raw)
            else:
                text = build_batch_export_markdown(sessions, segments_by_session, prefer_raw=prefer_raw)
            atomic_write_text(
                path,
                text,
                encoding="utf-8",
                newline="" if kind == "csv" else None,
            )
        except PermissionError as exc:
            alert_error(self, "导出失败", f"目标文件可能正被其他程序占用，无法写入：{exc}")
            return
        except OSError as exc:
            alert_error(self, "导出失败", f"无法写入文件：{exc}")
            return
        self._show_feedback("已导出历史")
