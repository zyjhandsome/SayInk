"""Stitch Desktop Pro building blocks for SayInk settings UI."""

from __future__ import annotations

import re

from PyQt6.QtCore import (
    QEasingCurve, QEvent, QPointF, QPropertyAnimation, QRectF, QSize, Qt,
    pyqtProperty, pyqtSignal,
)
from PyQt6.QtGui import QColor, QFontMetrics, QKeyEvent, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel,
    QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QStyle, QStyleOptionComboBox, QStylePainter,
    QVBoxLayout, QWidget,
)

from sayink.ui import design_tokens as tok
# Only theme-independent layout tokens may be bound at import time. Colors
# change with the light/dark axis, so they are always read live as ``tok.X``;
# a widget built after a theme switch would otherwise inherit stale colors.
from sayink.ui.design_tokens import (
    PAGE_MARGIN_H,
    PAGE_MARGIN_V,
    SPACE_MD,
    SPACE_SM,
)

_RGBA_TOKEN_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})"
    r"(?:\s*,\s*([0-9]*\.?[0-9]+%?))?\s*\)$",
    re.IGNORECASE,
)


def _qcolor(value: str | QColor) -> QColor:
    """Convert a design token (``#hex``, ``rgb(...)``, ``rgba(...)``) into a valid ``QColor``."""
    if isinstance(value, QColor):
        return QColor(value)
    token_fn = getattr(tok, "qcolor_from_token", None)
    if callable(token_fn):
        return token_fn(value)
    raw = str(value or "").strip()
    match = _RGBA_TOKEN_RE.match(raw)
    if match:
        r = max(0, min(255, int(match.group(1))))
        g = max(0, min(255, int(match.group(2))))
        b = max(0, min(255, int(match.group(3))))
        alpha_str = match.group(4)
        if alpha_str is None:
            return QColor(r, g, b)
        if alpha_str.endswith("%"):
            alpha = round(float(alpha_str[:-1]) * 255.0 / 100.0)
        else:
            alpha_val = float(alpha_str)
            if "." in alpha_str or alpha_val <= 1.0:
                alpha = round(alpha_val * 255.0)
            else:
                alpha = round(alpha_val)
        return QColor(r, g, b, max(0, min(255, alpha)))
    return QColor(raw)

# ── Style fragments (rebuilt from active token axis via reload_styles) ──

SECTION_LABEL = ""
PAGE_TITLE = ""
PAGE_SUBTITLE = ""
FOOTNOTE = ""
GROUP_STYLE = ""


def reload_styles() -> None:
    """Rebuild style fragments from the currently activated design tokens."""
    from sayink.ui import design_tokens as tok

    g = globals()
    g["SECTION_LABEL"] = (
        f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 700;"
        f" padding: 0 2px 2px 2px; letter-spacing: 0;"
        f" background: transparent;"
    )
    g["PAGE_TITLE"] = (
        f"color: {tok.TEXT}; font-family: {tok.FONT_DISPLAY}; font-size: {tok.TYPE_TITLE_LG}px;"
        f" font-weight: 700; letter-spacing: 0; padding: 0; background: transparent;"
    )
    g["PAGE_SUBTITLE"] = (
        f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_BODY_SM}px; padding: 0;"
        f" letter-spacing: 0;"
    )
    g["FOOTNOTE"] = (
        f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px;"
        f" padding: 0 2px 0 2px; letter-spacing: 0;"
    )
    group_style = f"""
    QFrame#settingsGroup {{
        background: {tok.SURFACE};
        border: 1px solid {tok.BORDER};
        border-radius: {tok.RADIUS_LG}px;
    }}
"""
    g["GROUP_STYLE"] = group_style


reload_styles()


def section_header(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("viRole", "sectionLabel")
    lbl.setStyleSheet(SECTION_LABEL)
    return lbl


def page_title_label(title: str) -> QLabel:
    label = QLabel(title)
    label.setProperty("viRole", "pageTitle")
    label.setStyleSheet(PAGE_TITLE)
    label.setMinimumHeight(tok.CONTROL_BTN_SM_HEIGHT + 2)
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    return label


def page_header(title: str, subtitle: str = "") -> QWidget:
    wrap = QWidget()
    lay = QVBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 4)
    lay.setSpacing(4)
    lay.addWidget(page_title_label(title))
    if subtitle:
        lay.addWidget(page_intro(subtitle))
    return wrap


def page_intro(text: str) -> QLabel:
    """Subtitle-only intro — sidebar already shows the page title."""
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setProperty("viRole", "pageSubtitle")
    lbl.setStyleSheet(PAGE_SUBTITLE)
    return lbl


def elide_middle(text: str, max_len: int = 44) -> str:
    if len(text) <= max_len:
        return text
    head = max_len // 2 - 2
    tail = max_len - head - 1
    return f"{text[:head]}…{text[-tail:]}"


def polish_preview_content() -> QWidget:
    """Compact before/after sample matching the selected HTML reference."""
    frame = QWidget()
    frame.setObjectName("polishPreview")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(SPACE_MD, 4, SPACE_MD, SPACE_MD)
    lay.setSpacing(8)

    head = QLabel("效果示例（非实时结果）")
    head.setProperty("viRole", "polishPreviewHeading")
    # Same rank as the other section labels on the page; it used to be set
    # at TYPE_TITLE and outranked the headings above it.
    head.setStyleSheet(SECTION_LABEL)
    lay.addWidget(head)

    rows: list[tuple[QLabel, QLabel]] = []

    def _sample(label: str, body: str) -> None:
        row = QWidget()
        row_lay = QHBoxLayout(row)
        row_lay.setContentsMargins(0, 0, 0, 0)
        row_lay.setSpacing(6)
        tag = QLabel(label)
        tag.setProperty("viRole", "polishPreviewLabel")
        tag.setStyleSheet(
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 700;"
            f" background: transparent;"
        )
        row_lay.addWidget(tag, 0, Qt.AlignmentFlag.AlignTop)
        txt = QLabel(body)
        txt.setProperty("viRole", "polishPreviewText")
        txt.setWordWrap(True)
        txt.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_BODY_SM}px;"
            f" background: transparent;"
        )
        row_lay.addWidget(txt, 1)
        lay.addWidget(row)
        rows.append((tag, txt))

    for label, body in POLISH_PREVIEW_SAMPLES["polish"]:
        _sample(label, body)

    def show_mode(mode: str) -> None:
        """Swap the before/after pair so the example matches the selected
        processing mode (润色 rewrites, 纠错 only fixes mis-heard words)."""
        samples = POLISH_PREVIEW_SAMPLES.get(mode) or POLISH_PREVIEW_SAMPLES["polish"]
        for (tag, txt), (label, body) in zip(rows, samples, strict=True):
            tag.setText(label)
            txt.setText(body)

    frame.show_mode = show_mode  # type: ignore[attr-defined]
    return frame


# Before/after pairs per llm.mode; the second label names the mode.
POLISH_PREVIEW_SAMPLES = {
    "polish": (("原文", "嗯那个这套房子增送车位，训盘下周开"), ("润色", "这套房子赠送车位，新盘下周开。")),
    "correct": (("原文", "嗯那个这套房子增送车位，训盘下周开"), ("润色", "这套房子赠送车位，新盘下周开。")),
}


def _paint_css(widget, css: str) -> None:
    """Apply a stylesheet only when it actually changed.

    ``setStyleSheet`` with the same text still polishes the widget, and that
    polish is what flashes a card when a neighboring choice is clicked.
    """
    if widget.property("_paintedCss") == css:
        return
    widget.setProperty("_paintedCss", css)
    widget.setStyleSheet(css)


def footnote(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("viRole", "footnote")
    lbl.setWordWrap(True)
    # Maximum: word-wrapped QLabels otherwise report a huge heightHint inside
    # QScrollArea and leave a tall empty band below the last line of text.
    lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    lbl.setStyleSheet(FOOTNOTE)
    return lbl


def info_callout(text: str, object_name: str = "infoCallout") -> QFrame:
    """Prototype v3 amber callout — text only, no leading glyph."""
    frame = QFrame()
    frame.setObjectName(object_name)
    lay = QHBoxLayout(frame)
    lay.setContentsMargins(12, 10, 12, 10)
    lay.setSpacing(0)
    lbl = QLabel(text)
    lbl.setObjectName(f"{object_name}Text")
    lbl.setWordWrap(True)
    lay.addWidget(lbl, 1)
    paint_info_callout(frame)
    return frame


def paint_info_callout(frame: QFrame) -> None:
    """Refresh an info_callout frame from the active token axis."""
    from sayink.ui import design_tokens as tok

    object_name = frame.objectName() or "infoCallout"
    _set_css(
        frame,
        f"""
        QFrame#{object_name} {{
            background: {tok.AMBER_SOFT};
            border: 1px solid {tok.CALLOUT_BORDER};
            border-radius: {tok.RADIUS_MD}px;
        }}
    """,
    )
    child_css = (
        f"color: {tok.AMBER_TEXT}; font-size: {tok.TYPE_FOOTNOTE}px;"
        f" background: transparent;"
    )
    for child in frame.findChildren(QLabel):
        _set_css(child, child_css)


def empty_state(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setProperty("viRole", "emptyState")
    lbl.setStyleSheet(stylesheet_for_role("emptyState"))
    return lbl


def group_divider() -> QWidget:
    """Full-bleed hairline inside a settings card (prototype .row + .row)."""
    wrap = QWidget()
    wrap.setObjectName("settingsGroupDivider")
    lay = QHBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 0)
    line = QFrame()
    line.setObjectName("settingsGroupDividerLine")
    line.setFixedHeight(1)
    line.setStyleSheet(f"background: {tok.DIVIDER_SOFT};")
    lay.addWidget(line)
    return wrap


def recolor_group_divider(wrap: QWidget) -> None:
    from sayink.ui import design_tokens as tok

    css = f"background: {tok.DIVIDER_SOFT};"
    for line in wrap.findChildren(QFrame):
        if line.objectName() == "settingsGroupDividerLine":
            _set_css(line, css)


def stylesheet_for_role(role: object) -> str | None:
    """Map a viRole to a live token stylesheet. None means leave the widget alone."""
    from sayink.ui import design_tokens as live

    if role == "pageTitle":
        return PAGE_TITLE
    if role == "pageSubtitle":
        return PAGE_SUBTITLE
    if role == "sectionLabel":
        return SECTION_LABEL
    if role == "rowTitle":
        return (
            f"color: {live.TEXT}; font-size: {live.TYPE_BODY_SM}px; font-weight: 400;"
            f" background: transparent;"
        )
    if role == "rowSubtitle":
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
    if role == "fieldLabel":
        return (
            f"color: {live.TEXT_SEC}; font-size: {live.TYPE_FOOTNOTE}px; font-weight: 400;"
            f" background: transparent;"
        )
    if role == "hint":
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
    if role == "importantHint":
        return (
            f"color: {live.TEXT_SEC}; font-size: {live.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
    if role == "footnote":
        return FOOTNOTE
    if role == "polishPreviewHeading":
        return SECTION_LABEL
    if role == "polishPreviewLabel":
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_BODY_SM}px; font-weight: 700;"
            f" background: transparent;"
        )
    if role == "polishPreviewText":
        return (
            f"color: {live.TEXT_SEC}; font-size: {live.TYPE_BODY_SM}px;"
            f" background: transparent;"
        )
    if role == "kvKey":
        return (
            f"color: {live.TEXT}; font-size: {live.TYPE_BODY_SM}px; font-weight: 700;"
            f" min-width: 80px; background: transparent;"
        )
    if role == "kvValue":
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_BODY_SM}px; background: transparent;"
        )
    if role == "kvValueMono":
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_FOOTNOTE}px;"
            f" font-family: {live.FONT_MONO}; background: transparent;"
        )
    if role == "pickTitle":
        return (
            f"color: {live.TEXT}; font-size: {live.TYPE_BODY_SM}px; font-weight: 700;"
            f" background: transparent;"
        )
    if role == "pickSubtitle":
        return (
            f"color: {live.TEXT_SEC}; font-size: {live.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
    if role == "emptyState":
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_BODY_SM}px;"
            f" padding: 20px 12px; background: transparent;"
        )
    if role == "engineHeroTitle":
        return (
            f"color: {live.TEXT}; font-family: {live.FONT_DISPLAY};"
            f" font-size: {live.TYPE_HERO}px; font-weight: 700;"
            f" background: transparent;"
        )
    if role == "modelName":
        return (
            f"color: {live.TEXT}; font-size: {live.TYPE_TITLE_SM}px; font-weight: 700;"
            f" background: transparent;"
        )
    if role == "engineHeroBadge":
        return (
            f"background: {live.SURFACE_PEARL}; color: {live.TEXT_SEC};"
            f" border: 1px solid {live.HAIRLINE};"
            f" border-radius: {live.RADIUS_PILL}px; padding: 3px 10px;"
            f" font-size: {live.TYPE_CAPTION}px; font-weight: 700;"
        )
    if role == "modelBadge":
        return (
            f"background: {live.SURFACE_PEARL}; color: {live.TEXT_SEC};"
            f" border-radius: {live.RADIUS_PILL}px; padding: 3px 9px;"
            f" font-size: {live.TYPE_CAPTION}px; font-weight: 700;"
        )
    if role in ("engineHeroSize", "engineHeroMeta", "modelSize", "modelMeta"):
        return (
            f"color: {live.TEXT_DIM}; font-size: {live.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
    if role in ("engineHeroDesc", "modelDesc"):
        return (
            f"color: {live.TEXT_SEC}; font-size: {live.TYPE_BODY_SM}px;"
            f" background: transparent;"
        )
    return None


def _set_css(widget: QWidget, css: str) -> None:
    getter = getattr(widget, "styleSheet", None)
    if callable(getter) and getter() == css:
        return
    widget.setStyleSheet(css)


def reapply_subtree(root: QWidget) -> None:
    """Broadcast theme refresh to widgets that already know how to restyle."""
    from sayink.ui import settings_styles as ss

    for obj in root.findChildren(QWidget):
        hook = getattr(obj, "reapply_styles", None)
        if callable(hook):
            hook()
        if isinstance(obj, SwitchControl):
            obj.update()
        name = obj.objectName() or ""
        if isinstance(obj, QFrame):
            if name == "settingsGroup":
                _set_css(obj, GROUP_STYLE)
            elif name.endswith("Callout") or name == "infoCallout":
                paint_info_callout(obj)
        if name == "settingsGroupDivider":
            recolor_group_divider(obj)
        if isinstance(obj, QLabel):
            css = stylesheet_for_role(obj.property("viRole"))
            if css:
                _set_css(obj, css)
            elif name == "settingsGroupTitle":
                _set_css(obj, SECTION_LABEL)
        elif isinstance(obj, QPushButton):
            if name in ("settingsNavBtn", "deviceSelectionLink", "themeModeSegBtn"):
                continue
            role = obj.property("viBtn")
            if role == "primary":
                _set_css(obj, ss.BTN_PRIMARY)
            elif role == "ghostSm":
                _set_css(obj, ss.BTN_GHOST_SM)
            elif role == "accentSm":
                _set_css(obj, ss.BTN_ACCENT_SM)


def settings_group() -> QFrame:
    frame = QFrame()
    frame.setObjectName("settingsGroup")
    frame.setStyleSheet(GROUP_STYLE)
    return frame


def settings_section(
    title: str,
    group: QFrame,
    *,
    header_action: QWidget | None = None,
) -> QWidget:
    """Section title above a soft white settings container.

    Optional ``header_action`` sits on the title row (e.g. 恢复默认).
    """
    wrap = QWidget()
    wrap.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    lay = QVBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(8 if title else 0)
    if title:
        hdr = QLabel(title)
        hdr.setObjectName("settingsGroupTitle")
        hdr.setProperty("viRole", "sectionLabel")
        hdr.setStyleSheet(SECTION_LABEL)
        if header_action is None:
            lay.addWidget(hdr)
        else:
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            head.setSpacing(8)
            head.addWidget(hdr, 0, Qt.AlignmentFlag.AlignVCenter)
            head.addStretch(1)
            head.addWidget(header_action, 0, Qt.AlignmentFlag.AlignVCenter)
            lay.addLayout(head)
    lay.addWidget(group)
    return wrap


def option_row(title: str, subtitle: str = "") -> QWidget:
    col = QWidget()
    lay = QVBoxLayout(col)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(2)
    t = QLabel(title)
    t.setProperty("viRole", "rowTitle")
    t.setStyleSheet(
        f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 400; background: transparent;"
    )
    lay.addWidget(t)
    if subtitle:
        s = QLabel(subtitle)
        s.setProperty("viRole", "rowSubtitle")
        s.setWordWrap(True)
        s.setStyleSheet(
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
        lay.addWidget(s)
    return col


class _ControlRowLayout(QHBoxLayout):
    """Horizontal setting row that subtracts the right-hand control width before
    measuring wrapped title/subtitle height, and lets wide combos flex in narrow split-screen."""

    def __init__(self, parent: QWidget | None = None, *, flex_combo: QComboBox | None = None):
        super().__init__(parent)
        self._flex_combo = flex_combo

    def _combo_width_for(self, inner_width: int) -> int:
        target = tok.CONTROL_SETTINGS_COMBO_WIDTH
        if inner_width <= 0:
            return target
        return min(target, max(168, int(inner_width * 0.48)))

    def _control_width_for(self, inner_width: int) -> int:
        if self._flex_combo is not None:
            return self._combo_width_for(inner_width)
        if self.count() >= 2:
            ctrl_item = self.itemAt(1)
            if ctrl_item is not None:
                return ctrl_item.sizeHint().width()
        return 0

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        margins = self.contentsMargins()
        inner = max(0, width - margins.left() - margins.right())
        if self.count() < 2:
            return super().heightForWidth(width)
        text_item = self.itemAt(0)
        ctrl_item = self.itemAt(1)
        ctrl_w = self._control_width_for(inner)
        ctrl_h = ctrl_item.sizeHint().height() if ctrl_item is not None else 0
        text_w = max(60, inner - self.spacing() - ctrl_w)
        if text_item is not None and text_item.hasHeightForWidth():
            text_h = text_item.heightForWidth(text_w)
        elif text_item is not None:
            text_h = text_item.sizeHint().height()
        else:
            text_h = 0
        return margins.top() + margins.bottom() + max(text_h, ctrl_h)

    def minimumHeightForWidth(self, width: int) -> int:
        return self.heightForWidth(width)

    def minimumSize(self) -> QSize:
        margins = self.contentsMargins()
        if self._flex_combo is not None:
            min_ctrl_w = 168
        elif self.count() >= 2 and self.itemAt(1) is not None:
            min_ctrl_w = self.itemAt(1).minimumSize().width()
        else:
            min_ctrl_w = 0
        return QSize(
            margins.left() + margins.right() + 96 + self.spacing() + min_ctrl_w,
            margins.top() + margins.bottom() + 28,
        )

    def sync_combo_width_for_row(self, row_width: int) -> None:
        if self._flex_combo is None:
            return
        margins = self.contentsMargins()
        inner = max(0, row_width - margins.left() - margins.right())
        target = self._combo_width_for(inner)
        if self._flex_combo.minimumWidth() != target or self._flex_combo.maximumWidth() != target:
            self._flex_combo.setFixedWidth(target)

    def setGeometry(self, rect) -> None:
        if self.count() != 2:
            super().setGeometry(rect)
            return
        from PyQt6.QtCore import QRect
        from PyQt6.QtWidgets import QLayout

        QLayout.setGeometry(self, rect)
        margins = self.contentsMargins()
        x0 = rect.x() + margins.left()
        y0 = rect.y() + margins.top()
        inner_w = max(0, rect.width() - margins.left() - margins.right())
        inner_h = max(0, rect.height() - margins.top() - margins.bottom())
        text_item = self.itemAt(0)
        ctrl_item = self.itemAt(1)
        ctrl_w = min(inner_w, self._control_width_for(inner_w))
        ctrl_h = min(inner_h, ctrl_item.sizeHint().height()) if ctrl_item is not None else 0
        text_w = max(0, inner_w - self.spacing() - ctrl_w)
        if text_item is not None:
            text_item.setGeometry(QRect(x0, y0, text_w, inner_h))
        if ctrl_item is not None:
            ctrl_y = y0 + max(0, (inner_h - ctrl_h) // 2)
            ctrl_item.setGeometry(QRect(x0 + inner_w - ctrl_w, ctrl_y, ctrl_w, ctrl_h))


def labeled_row(label: str, widget: QWidget, hint: str = "") -> QWidget:
    """Title (+ optional subtitle) on the left; control on the right."""
    flex_combo: QComboBox | None = None
    if isinstance(widget, QComboBox):
        widget.setFixedWidth(tok.CONTROL_SETTINGS_COMBO_WIDTH)
        flex_combo = widget
    row = QWidget()
    row.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    lay = _ControlRowLayout(row, flex_combo=flex_combo)
    lay.setContentsMargins(SPACE_MD, SPACE_SM, SPACE_MD, SPACE_SM)
    lay.setSpacing(SPACE_SM)

    text_col = option_row(label, hint)
    for child in text_col.findChildren(QLabel):
        if child.text() == label:
            child.setBuddy(widget)
            break
    lay.addWidget(text_col, 1)
    lay.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
    return row


def stacked_field_row(
    label: str,
    widget: QWidget,
    hint: str = "",
    *,
    buddy: QWidget | None = None,
) -> QWidget:
    """Vertical field — label, control, optional hint (prototype .field)."""
    row = QWidget()
    outer = QVBoxLayout(row)
    outer.setContentsMargins(SPACE_MD, 12, SPACE_MD, 12)
    outer.setSpacing(6)

    lbl = QLabel(label)
    lbl.setProperty("viRole", "fieldLabel")
    lbl.setStyleSheet(
        f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; font-weight: 400; background: transparent;"
    )
    lbl.setBuddy(buddy if buddy is not None else widget)
    outer.addWidget(lbl)
    outer.addWidget(widget)

    if hint:
        h = QLabel(hint)
        h.setProperty("viRole", "hint")
        h.setWordWrap(True)
        h.setStyleSheet(
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )
        outer.addWidget(h)
    return row


def inline_action_row(widget: QWidget, *, margins: tuple[int, int, int, int] | None = None) -> QWidget:
    """Padded row for buttons or status inside a settings group."""
    row = QWidget()
    m = margins or (SPACE_MD, SPACE_SM, SPACE_MD, SPACE_MD)
    lay = QVBoxLayout(row)
    lay.setContentsMargins(*m)
    lay.setSpacing(8)
    lay.addWidget(widget)
    return row


class CompactPickCard(QFrame):
    """Task choice with visible native radio semantics and a full-row hit target."""

    clicked = pyqtSignal()

    def __init__(
        self,
        title: str,
        subtitle: str,
        radio: QRadioButton,
        parent=None,
    ):
        super().__init__(parent)
        self._radio = radio
        self._subtitle = subtitle
        self.setObjectName("CompactPickCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(title)
        if subtitle:
            self.setAccessibleDescription(subtitle)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(4)
        self._title_label = QLabel(title)
        self._title_label.setProperty("viRole", "pickTitle")
        title_row = QHBoxLayout()
        title_row.addWidget(self._title_label, 1)
        radio.setParent(self)
        radio.setAccessibleName(title)
        radio.setAccessibleDescription(subtitle)
        radio.setFixedSize(28, 28)
        title_row.addWidget(radio)
        lay.addLayout(title_row)
        self._subtitle_label = QLabel(subtitle)
        self._subtitle_label.setProperty("viRole", "pickSubtitle")
        self._subtitle_label.setWordWrap(True)
        lay.addWidget(self._subtitle_label)
        lay.addStretch()

        radio.setVisible(True)
        self.setFocusProxy(radio)
        radio.toggled.connect(self._sync_style)
        self._sync_style(radio.isChecked())

    def reapply_styles(self) -> None:
        self._sync_style(self._radio.isChecked())

    def _sync_style(self, checked: bool) -> None:
        from sayink.ui import design_tokens as tok

        was_checked = self.property("accessibleChecked")
        self.setProperty("accessibleChecked", checked)
        self.setAccessibleDescription(
            f"{self._subtitle}，{'已选中' if checked else '未选中'}".strip("，")
        )
        _paint_css(
            self._title_label,
            f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 700;"
            f" background: transparent;",
        )
        _paint_css(
            self._subtitle_label,
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent;",
        )
        _paint_css(
            self._radio,
            f"""
            QRadioButton {{ padding: 2px; spacing: 0; border: 2px solid transparent; border-radius: 6px; background: transparent; }}
            QRadioButton:focus {{ border-color: {tok.ACCENT_FOCUS}; }}
            QRadioButton::indicator {{ width: 16px; height: 16px; border-radius: 8px;
                border: 1px solid {tok.CONTROL_BORDER_HOVER}; background: {tok.SURFACE}; }}
            QRadioButton::indicator:checked {{ border: 1px solid {tok.PRIMARY_CONTAINER};
                background: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
                    stop:0 {tok.PRIMARY_CONTAINER}, stop:0.55 {tok.PRIMARY_CONTAINER},
                    stop:0.56 {tok.SURFACE}, stop:1 {tok.SURFACE}); }}
            """,
        )
        # One stylesheet for both states. Swapping it on every click cleared
        # the card for a frame and the row jumped.
        _paint_css(
            self,
            f"""
            CompactPickCard {{
                background: {tok.SURFACE_PEARL};
                border: 2px solid {tok.BORDER};
                border-radius: {tok.RADIUS_MD}px;
            }}
            CompactPickCard:hover {{
                border-color: {tok.CONTROL_BORDER};
                background: {tok.SURFACE};
            }}
            CompactPickCard[accessibleChecked="true"] {{
                background: {tok.ACCENT_SOFT};
                border: 2px solid {tok.ACCENT};
            }}
            CompactPickCard[accessibleChecked="true"]:hover {{
                border-color: {tok.ACCENT};
                background: {tok.ACCENT_SOFT};
            }}
            """,
        )
        if was_checked != checked:
            self.style().unpolish(self)
            self.style().polish(self)
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._radio.setChecked(True)
            self._radio.setFocus()
            self.clicked.emit()
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._radio.setChecked(True)
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _PickCardLayout(QHBoxLayout):
    """Measure the new arrangement before the scroll area allocates its rows."""

    def _stacked(self, width: int) -> bool:
        margins = self.contentsMargins()
        return width < margins.left() + margins.right() + self.count() * 160 + (self.count() - 1) * self.spacing()

    def heightForWidth(self, width: int) -> int:
        margins = self.contentsMargins()
        inner = max(0, width - margins.left() - margins.right())
        count = self.count()
        if not count:
            return margins.top() + margins.bottom()
        gaps = (count - 1) * self.spacing()
        stacked = self._stacked(width)
        card_width = inner if stacked else (inner - gaps) // count
        heights = [self.itemAt(i).heightForWidth(card_width) for i in range(count)]
        return margins.top() + margins.bottom() + (sum(heights) + gaps if stacked else max(heights))

    def minimumHeightForWidth(self, width: int) -> int:
        return self.heightForWidth(width)

    def sync_combo_width_for_row(self, row_width: int) -> None:
        if self._flex_combo is None:
            return
        margins = self.contentsMargins()
        inner = max(0, row_width - margins.left() - margins.right())
        target = self._combo_width_for(inner)
        if self._flex_combo.minimumWidth() != target or self._flex_combo.maximumWidth() != target:
            self._flex_combo.setFixedWidth(target)

    def setGeometry(self, rect) -> None:
        self.setDirection(self.Direction.TopToBottom if self._stacked(rect.width()) else self.Direction.LeftToRight)
        super().setGeometry(rect)


class _PickCardRow(QWidget):
    def __init__(self, options: list[tuple[QRadioButton, str, str]], parent=None):
        super().__init__(parent)
        layout = _PickCardLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        for radio, title, subtitle in options:
            layout.addWidget(CompactPickCard(title, subtitle, radio), 1)


class AudioSourcePicker(_PickCardRow):
    """Audio source choices with room for their wrapped descriptions."""

    def __init__(
        self,
        mic_radio: QRadioButton,
        sys_radio: QRadioButton,
        mixed_radio: QRadioButton,
        parent=None,
    ):
        specs = [
            (mic_radio, "仅麦克风", "日常口述，不区分说话人"),
            (sys_radio, "电脑声音", "录制系统播放的音频。持续转写时在历史记录中区分说话人，粘贴为纯文本"),
            (mixed_radio, "混合音源", "麦克风 + 电脑声音。持续转写时在历史记录中区分说话人，粘贴为纯文本"),
        ]
        super().__init__(specs, parent)


class TriggerModePicker(_PickCardRow):
    """Side-by-side trigger mode picks (settings › general prototype)."""

    def __init__(
        self,
        continuous_radio: QRadioButton,
        hotkey_radio: QRadioButton,
        parent=None,
    ):
        specs = [
            (hotkey_radio, "单次转写", "按住录音 · 松开后识别"),
            (continuous_radio, "持续转写", "启动后持续录音 · 停顿后出字"),
        ]
        super().__init__(specs, parent)


class ThemeModeSegment(QWidget):
    """Segmented theme control — API mirrors QComboBox data helpers used by settings."""

    currentIndexChanged = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ThemeModeCombo")
        self.setAccessibleName("主题模式")
        self._items = [("系统", "system"), ("浅色", "light"), ("暗色", "dark")]
        self._index = 0
        self._buttons: list[QPushButton] = []

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._host = QFrame()
        self._host.setObjectName("themeModeSegment")
        host_lay = QHBoxLayout(self._host)
        host_lay.setContentsMargins(3, 3, 3, 3)
        host_lay.setSpacing(0)

        for i, (label, _mode) in enumerate(self._items):
            btn = QPushButton(label)
            btn.setObjectName("themeModeSegBtn")
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, idx=i: self.setCurrentIndex(idx))
            btn.installEventFilter(self)
            self._buttons.append(btn)
            host_lay.addWidget(btn)
        root.addWidget(self._host)
        self._buttons[0].setChecked(True)
        self._sync_tab_stop()
        self.reapply_styles()

    def _handle_nav_key(self, key: int) -> bool:
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
            target = max(0, self._index - 1)
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
            target = min(len(self._items) - 1, self._index + 1)
        elif key == Qt.Key.Key_Home:
            target = 0
        elif key == Qt.Key.Key_End:
            target = len(self._items) - 1
        else:
            return False
        had_focus = self.hasFocus() or any(b.hasFocus() for b in self._buttons)
        self.setCurrentIndex(target)
        if had_focus:
            self._buttons[self._index].setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    def eventFilter(self, obj, event):
        from PyQt6.QtCore import QEvent

        if obj in self._buttons and event.type() == QEvent.Type.KeyPress:
            if self._handle_nav_key(event.key()):
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent):
        if self._handle_nav_key(event.key()):
            event.accept()
            return
        super().keyPressEvent(event)

    def findData(self, data) -> int:
        for i, (_label, mode) in enumerate(self._items):
            if mode == data:
                return i
        return -1

    def currentData(self, _role=None):
        return self._items[self._index][1]

    def currentIndex(self) -> int:
        return self._index

    def setCurrentIndex(self, index: int) -> None:
        if index < 0 or index >= len(self._items):
            return
        changed = index != self._index
        self._index = index
        btn = self._buttons[index]
        if not btn.isChecked():
            btn.setChecked(True)
        self._sync_tab_stop()
        if changed and not self.signalsBlocked():
            self.currentIndexChanged.emit(index)

    def _sync_tab_stop(self) -> None:
        self.setFocusProxy(self._buttons[self._index])
        for index, button in enumerate(self._buttons):
            button.setFocusPolicy(
                Qt.FocusPolicy.StrongFocus if index == self._index else Qt.FocusPolicy.ClickFocus
            )
            button.setAccessibleName(f"主题模式：{self._items[index][0]}")

    def reapply_styles(self) -> None:
        from sayink.ui import design_tokens as tok

        _set_css(
            self._host,
            f"""
            QFrame#themeModeSegment {{
                background: {tok.SURFACE_PEARL};
                border: 1px solid {tok.BORDER};
                border-radius: {tok.RADIUS_MD}px;
            }}
        """,
        )
        btn_css = f"""
                QPushButton#themeModeSegBtn {{
                    border: 2px solid transparent;
                    background: transparent;
                    color: {tok.TEXT_SEC};
                    font-size: {tok.TYPE_FOOTNOTE}px;
                    font-weight: 400;
                    padding: 5px 10px;
                    min-height: 28px;
                    border-radius: 6px;
                }}
                QPushButton#themeModeSegBtn:checked {{
                    background: {tok.SURFACE};
                    color: {tok.TEXT};
                    font-weight: 700;
                    border: 2px solid transparent;
                }}
                QPushButton#themeModeSegBtn:hover:!checked {{
                    color: {tok.TEXT};
                }}
                QPushButton#themeModeSegBtn:focus {{ border-color: {tok.ACCENT_FOCUS}; }}
            """
        for btn in self._buttons:
            _set_css(btn, btn_css)


def device_selection_link(text: str = "手动选择音频设备") -> QPushButton:
    """Accent text link — toggles advanced device panel (prototype v3)."""
    btn = QPushButton(text)
    btn.setObjectName("deviceSelectionLink")
    btn.setCheckable(True)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setAccessibleName(text)
    paint_device_selection_link(btn)
    return btn


def paint_device_selection_link(btn: QPushButton) -> None:
    from sayink.ui import design_tokens as tok

    _set_css(
        btn,
        f"""
        QPushButton#deviceSelectionLink {{
            color: {tok.ACCENT_TEXT}; background: transparent; border: none;
            border-bottom: 1px solid transparent;
            font-size: {tok.TYPE_BODY_SM}px; font-weight: 400; text-align: left; padding: 4px 0;
        }}
        QPushButton#deviceSelectionLink:hover {{ color: {tok.ACCENT_TEXT_HOVER}; }}
        QPushButton#deviceSelectionLink:focus {{
            outline: none;
            border: none;
            border-bottom: 1px solid {tok.ACCENT_FOCUS};
        }}
    """,
    )


def _option_text_column(title: str, subtitle: str) -> QWidget:
    wrap = QWidget()
    lay = QHBoxLayout(wrap)
    # Row padding tuned for 36×20 switch + 13px title (was 12/12 for 42×24).
    lay.setContentsMargins(SPACE_MD, 10, SPACE_SM, 10)
    lay.setSpacing(0)
    lay.addWidget(option_row(title, subtitle), 1)
    return wrap


class SwitchControl(QCheckBox):
    """Compact pill switch: gray off track, green on, white knob."""

    toggled = pyqtSignal(bool)

    # Slightly smaller than prototype 42×24 so switches don't dominate row text.
    _TRACK_W = 36
    _TRACK_H = 20
    _KNOB_MARGIN = 2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SwitchControl")
        self._checked = False
        self._knob_pos = 0.0
        self._hover = False
        self._anim: QPropertyAnimation | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setProperty("accessibleRole", "CheckBox")
        self.setProperty("accessibleChecked", False)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "SwitchControl { background: transparent; border: none; }"
            "SwitchControl::indicator { width: 0; height: 0; border: none; }"
        )
        self.setFixedSize(self._TRACK_W, self._TRACK_H)

    def _track_color(self) -> QColor:
        from sayink.ui import design_tokens as tok

        # Prototype: off #E5E2E3 / on #16A34A (green); hover only slightly shifts.
        if self._checked or self._knob_pos > 0.5:
            return _qcolor(tok.TOGGLE_ON_HOVER if self._hover else tok.TOGGLE_ON)
        return _qcolor(tok.TOGGLE_OFF_HOVER if self._hover else tok.TOGGLE_OFF)

    def _get_knob_pos(self) -> float:
        return self._knob_pos

    def _set_knob_pos(self, value: float) -> None:
        self._knob_pos = value
        self.update()

    knob_pos = pyqtProperty(float, _get_knob_pos, _set_knob_pos)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool, *, animate: bool = True) -> None:
        checked = bool(checked)
        if self._checked == checked and (
            (checked and self._knob_pos >= 0.99) or (not checked and self._knob_pos <= 0.01)
        ):
            return
        self._checked = checked
        super().setChecked(checked)
        self.setProperty("accessibleChecked", checked)
        target = 1.0 if checked else 0.0
        from sayink.ui.theme import prefers_reduced_motion

        if animate and self.isVisible() and not prefers_reduced_motion():
            if self._anim is not None:
                self._anim.stop()
            self._anim = QPropertyAnimation(self, b"knob_pos", self)
            self._anim.setDuration(220)
            self._anim.setStartValue(self._knob_pos)
            self._anim.setEndValue(target)
            self._anim.setEasingCurve(QEasingCurve.Type.OutQuart)
            self._anim.start()
        else:
            self._knob_pos = target
            self.update()
        if not self.signalsBlocked():
            self.toggled.emit(checked)

    def blockSignals(self, block: bool) -> bool:
        return super().blockSignals(block)

    def set_hovered(self, hovered: bool) -> None:
        hovered = bool(hovered)
        if self._hover == hovered:
            return
        self._hover = hovered
        self.update()

    def enterEvent(self, event):
        self.set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.set_hovered(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setChecked(not self._checked)
            self.setFocus()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.setChecked(not self._checked)
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        from sayink.ui import design_tokens as tok

        p = QPainter(self)
        if not self.isEnabled():
            p.setOpacity(0.45)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self._TRACK_W, self._TRACK_H
        radius = h / 2.0
        on = self._checked or self._knob_pos > 0.5

        # Flat pill track — no custom focus ring chrome.
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._track_color())
        p.drawRoundedRect(0, 0, w, h, radius, radius)

        knob_d = h - self._KNOB_MARGIN * 2
        travel = w - knob_d - self._KNOB_MARGIN * 2
        knob_x = self._KNOB_MARGIN + int(travel * self._knob_pos)
        knob_y = self._KNOB_MARGIN

        # Hairline shadow only — heavy drop-shadow made the control feel chunky.
        shadow = QColor(0, 0, 0, 10 if on else 6)
        p.setBrush(shadow)
        p.drawEllipse(knob_x, knob_y + 1, knob_d, knob_d)

        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(knob_x, knob_y, knob_d, knob_d)

        if self.hasFocus():
            focus_pen = QPen(_qcolor(tok.ACCENT_FOCUS), 2)
            focus_pen.setCosmetic(True)
            p.setPen(focus_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), radius - 1, radius - 1)
        p.end()

    def sizeHint(self):
        return QSize(self._TRACK_W, self._TRACK_H)

    def minimumSizeHint(self):
        return QSize(self._TRACK_W, self._TRACK_H)


class ToggleOptionRow(QWidget):
    """Full-width toggle row with explicit title/subtitle.

    Must be a QWidget (not QCheckBox): QAbstractButton sizeHint ignores child
    layouts and uses Fixed vertical policy, which collapses the row to 0 height.
    """

    def __init__(self, title: str, subtitle: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("ToggleOptionRow")
        self._switch = SwitchControl()
        self._switch.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._switch.setAccessibleName(title)
        self.setFocusProxy(self._switch)
        if subtitle:
            self._switch.setAccessibleDescription(subtitle)

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.setProperty("accessibleRole", "CheckBox")
        self.setProperty("accessibleChecked", False)
        self._switch.toggled.connect(
            lambda checked: self.setProperty("accessibleChecked", checked)
        )
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAccessibleName(title)
        if subtitle:
            self.setAccessibleDescription(subtitle)
        self._sync_row_style()

        text_col = _option_text_column(title, subtitle)
        _set_click_through(text_col)

        switch_slot = QWidget()
        switch_slot.setFixedSize(SwitchControl._TRACK_W, SwitchControl._TRACK_H)
        switch_slot.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        slot_lay = QHBoxLayout(switch_slot)
        slot_lay.setContentsMargins(0, 0, 0, 0)
        slot_lay.addWidget(self._switch)

        lay = _ControlRowLayout(self)
        lay.setContentsMargins(0, 0, 16, 0)
        lay.setSpacing(12)
        lay.addWidget(text_col, 1)
        lay.addWidget(switch_slot, 0, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        self.setMinimumHeight(48)

    def reapply_styles(self) -> None:
        from sayink.ui import design_tokens as tok

        title_css = (
            f"color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 400;"
            f" background: transparent;"
        )
        sub_css = (
            f"color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px;"
            f" background: transparent;"
        )
        for label in self.findChildren(QLabel):
            role = label.property("viRole")
            if role == "rowTitle":
                _set_css(label, title_css)
            elif role == "rowSubtitle":
                _set_css(label, sub_css)
        self._sync_row_style()
        self._switch.update()

    def _toggle(self) -> None:
        self._switch.setChecked(not self._switch.isChecked())
        self.setFocus()

    def _sync_row_style(self) -> None:
        from sayink.ui import design_tokens as tok

        # No rounded “card inside card” — rows are flat slices like prototype .row.
        css = f"""
            ToggleOptionRow {{
                background: transparent;
                border: none;
                border-radius: 0;
            }}
            ToggleOptionRow:hover, ToggleOptionRow:focus {{
                background: {tok.ROW_HOVER};
            }}
        """
        if self.styleSheet() != css:
            self.setStyleSheet(css)

    def enterEvent(self, event):
        self._switch.set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._switch.set_hovered(False)
        super().leaveEvent(event)

    @property
    def toggled(self):
        return self._switch.toggled

    def isChecked(self) -> bool:
        return self._switch.isChecked()

    def setChecked(self, checked: bool) -> None:
        self._switch.setChecked(checked, animate=False)
        self.setProperty("accessibleChecked", bool(checked))

    def blockSignals(self, block: bool) -> bool:
        return self._switch.blockSignals(block)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._toggle()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._toggle()
            event.accept()
            return
        super().keyPressEvent(event)


def _set_click_through(widget: QWidget) -> None:
    """Let parent rows receive clicks across labels and padding."""
    widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    for child in widget.findChildren(QWidget):
        child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)


def _tab_stops(widget: QWidget) -> list[QWidget]:
    """What to hand ``setTabOrder`` for ``widget``.

    A composite with a focus proxy (CompactPickCard, ToggleOptionRow, QSpinBox)
    is chained as itself so Qt moves it together with the child that takes
    focus. A plain container (ThemeModeSegment) contributes its focusable
    children in creation order. Anything else is chained as is."""
    if widget.focusProxy() is not None or widget.focusPolicy() != Qt.FocusPolicy.NoFocus:
        return [widget]
    return [
        child for child in widget.findChildren(QWidget)
        if child.focusPolicy() != Qt.FocusPolicy.NoFocus and child.focusProxy() is None
    ]


def chain_tab_order(widgets: list[QWidget]) -> None:
    """``QWidget.setTabOrder`` over consecutive pairs (U-07)."""
    stops: list[QWidget] = []
    for widget in widgets:
        for stop in _tab_stops(widget):
            if stop not in stops:
                stops.append(stop)
    for first, second in zip(stops, stops[1:], strict=False):
        QWidget.setTabOrder(first, second)


def sync_group_tab_stop(group) -> None:
    """Make an exclusive button group a single Tab stop that lands on the
    checked button (arrows move inside the group, as on native Windows).

    Qt only drops TabFocus from the other buttons once one of them has had
    focus; before that, Tab entered the group at the first button in order
    instead of the checked card (U-07)."""
    checked = group.checkedButton()
    for button in group.buttons():
        base = button.property("baseFocusPolicy")
        if base is None:
            base = button.focusPolicy()
            button.setProperty("baseFocusPolicy", base)
        if button.isChecked():
            policy = Qt.FocusPolicy(base | Qt.FocusPolicy.TabFocus)
        else:
            policy = Qt.FocusPolicy(base & ~Qt.FocusPolicy.TabFocus)
        if button.focusPolicy() != policy:
            button.setFocusPolicy(policy)
        if not button.isChecked() and button.hasFocus():
            if isinstance(checked, QRadioButton):
                checked.setFocus()
            else:
                button.clearFocus()


class SettingsPage(QScrollArea):
    """Scrollable content shell with consistent margins."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # The page itself is not a control: Tab goes straight to its content
        # (the viewport still scrolls to whichever child receives focus).
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        body = QWidget()
        body.setMaximumWidth(tok.CONTENT_MAX_WIDTH)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        # Maximum keeps the scroll document as tall as real content — not the
        # viewport — so AlignTop slack is not scrollable empty space.
        body.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        self._layout = QVBoxLayout(body)
        self._layout.setContentsMargins(*tok.SETTINGS_CONTENT_MARGINS)
        self._layout.setSpacing(tok.SETTINGS_SECTION_SPACING)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setWidget(body)
        self._paint_page_surface()
        # Keep AsNeeded, but reserve the bar gutter when it is hidden so
        # tall sections (e.g. 润色接口配置) don't shift rows horizontally.
        self.verticalScrollBar().rangeChanged.connect(self._sync_scroll_gutter)
        self._sync_scroll_gutter(
            self.verticalScrollBar().minimum(),
            self.verticalScrollBar().maximum(),
        )

    def _scrollbar_gutter_px(self) -> int:
        """Reserve the styled bar, not the platform size hint.

        The stylesheet draws a 6px bar. ``sizeHint()`` is often the Windows
        metric (~16px). Reserving that, then swapping in the real 6px bar,
        changes the page width, reflows wrapped lines, and the height flip
        shows and hides the bar again — the expand/collapse flicker.
        """
        bar = self.verticalScrollBar()
        width = bar.width()
        if 0 < width <= 12:
            return width
        return 6

    def _sync_scroll_gutter(self, vmin: int = 0, vmax: int = 0) -> None:
        if getattr(self, "_syncing_gutter", False):
            return
        self._syncing_gutter = True
        try:
            gutter = 0 if vmax > vmin else self._scrollbar_gutter_px()
            if self.viewportMargins().right() != gutter:
                self.setViewportMargins(0, 0, gutter, 0)
        finally:
            self._syncing_gutter = False

    def _paint_page_surface(self) -> None:
        """Fill the scroll surface. A transparent viewport keeps the desktop.

        The main window does not erase with the system brush. After sleep, or
        the moment the startup cloak drops, any region this page does not paint
        still shows the windows behind it.
        """
        from sayink.ui import design_tokens as live

        viewport = self.viewport()
        viewport.setObjectName("settingsPageViewport")
        viewport.setAutoFillBackground(True)
        _set_css(
            viewport,
            f"QWidget#settingsPageViewport {{ background: {live.BG}; }}",
        )
        body = self.widget()
        if body is None:
            return
        body.setObjectName("settingsPageBody")
        body.setAutoFillBackground(True)
        _set_css(body, f"QWidget#settingsPageBody {{ background: {live.BG}; }}")

    def reapply_styles(self) -> None:
        self._paint_page_surface()

    def _sync_responsive_combo_widths(self) -> None:
        body = self.widget()
        if body is None:
            return
        vp_w = self.viewport().width()
        if vp_w <= 0:
            return
        margins = self._layout.contentsMargins()
        card_w = min(tok.CONTENT_MAX_WIDTH, max(240, vp_w - margins.left() - margins.right() - 2))
        for row_lay in body.findChildren(_ControlRowLayout):
            row_lay.sync_combo_width_for_row(card_w)

    def resizeEvent(self, event) -> None:
        self._sync_responsive_combo_widths()
        super().resizeEvent(event)
        self._sync_responsive_combo_widths()

    def set_compact(self, compact: bool = True) -> None:
        m = tok.SETTINGS_CONTENT_MARGINS if compact else (PAGE_MARGIN_H, PAGE_MARGIN_V, PAGE_MARGIN_H, PAGE_MARGIN_V)
        self._layout.setContentsMargins(*m)

    def set_spacing(self, px: int) -> None:
        self._layout.setSpacing(px)

    def add(self, widget: QWidget) -> None:
        self._layout.addWidget(widget)


class ThemedCheckBox(QCheckBox):
    """Token-painted ``QCheckBox`` with an explicit checkmark glyph.

    Styling ``QCheckBox::indicator:checked`` via QSS replaces the native Windows
    indicator without drawing a tick glyph unless an external ``image:`` asset
    is supplied, leaving checked boxes as unmarked solid squares. Painting the
    16x16 box and checkmark polyline directly keeps ``QCheckBox`` semantics,
    keyboard navigation, mnemonics, and theme live-switching intact.
    """

    _BOX = 16
    _GAP = 8
    _PAD_V = 4
    _FOCUS_PAD = 2

    def __init__(self, text: str = "", parent: QWidget | None = None):
        super().__init__(text, parent)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        font = self.font()
        font.setPixelSize(tok.TYPE_BODY_SM)
        self.setFont(font)

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        label = self.text()
        if label:
            text_rect = fm.boundingRect(0, 0, 10_000, 10_000, int(Qt.TextFlag.TextShowMnemonic), label)
            width = self._FOCUS_PAD * 2 + self._BOX + self._GAP + text_rect.width() + 2
        else:
            width = self._FOCUS_PAD * 2 + self._BOX
        height = max(self._BOX + self._FOCUS_PAD * 2, fm.height()) + self._PAD_V * 2
        return QSize(width, height)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        enabled = self.isEnabled()
        checked = self.isChecked()
        box_x = float(self._FOCUS_PAD)
        box_y = (self.height() - self._BOX) / 2.0
        box_rect = QRectF(box_x, box_y, float(self._BOX), float(self._BOX))

        if enabled and self.hasFocus():
            focus_pen = QPen(_qcolor(tok.ACCENT_FOCUS), 2.0)
            p.setPen(focus_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(box_rect.adjusted(-1.5, -1.5, 1.5, 1.5), 5.5, 5.5)

        if not enabled:
            fill = _qcolor(tok.BAR_OFF)
            border = _qcolor(tok.HAIRLINE)
        elif checked:
            fill = _qcolor(tok.ACCENT)
            border = _qcolor(tok.ACCENT)
        else:
            fill = _qcolor(tok.INPUT_BG)
            border = _qcolor(tok.CONTROL_BORDER_HOVER if self._hovered else tok.CONTROL_BORDER)

        p.setPen(QPen(border, 1.2))
        p.setBrush(fill)
        p.drawRoundedRect(box_rect.adjusted(0.6, 0.6, -0.6, -0.6), 4.0, 4.0)

        if checked:
            tick_color = _qcolor(tok.TEXT_DIM if not enabled else tok.ACCENT_ON_DARK)
            tick_pen = QPen(tick_color, 1.8)
            tick_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            tick_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(tick_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolyline(
                QPolygonF(
                    [
                        QPointF(box_x + 4.0, box_y + 8.3),
                        QPointF(box_x + 6.9, box_y + 11.2),
                        QPointF(box_x + 12.2, box_y + 5.2),
                    ]
                )
            )

        label = self.text()
        if label:
            p.setFont(self.font())
            p.setPen(_qcolor(tok.TEXT if enabled else tok.TEXT_DIM))
            text_left = int(box_x + self._BOX + self._GAP)
            text_rect = self.rect().adjusted(text_left, 0, 0, 0)
            p.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextShowMnemonic),
                label,
            )
        p.end()


class ElidedComboBox(QComboBox):
    """Closed-state eliding combo box that exposes full current text via tooltip when truncated."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._custom_tooltip: str = ""
        self._applying_auto_tooltip: bool = False
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(0)
        self.currentIndexChanged.connect(self._on_combo_content_changed)
        self.currentTextChanged.connect(self._on_combo_content_changed)
        self._connect_model_signals(self.model())

    def _connect_model_signals(self, model) -> None:
        if model is None:
            return
        for sig_name in ("dataChanged", "rowsInserted", "rowsRemoved", "modelReset"):
            sig = getattr(model, sig_name, None)
            if sig is not None:
                sig.connect(self._on_combo_content_changed)

    def setModel(self, model) -> None:
        super().setModel(model)
        self._connect_model_signals(model)
        self._refresh_elided_tooltip()

    def _on_combo_content_changed(self, *_args) -> None:
        self._refresh_elided_tooltip()

    def setToolTip(self, tip: str) -> None:
        if not self._applying_auto_tooltip:
            self._custom_tooltip = tip or ""
            self._refresh_elided_tooltip()
            return
        super().setToolTip(tip)

    def _available_text_width(self) -> int:
        self.ensurePolished()
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        edit_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            opt,
            QStyle.SubControl.SC_ComboBoxEditField,
            self,
        )
        if edit_rect.width() <= 0:
            base_w = self.width() or self.minimumWidth() or tok.CONTROL_SETTINGS_COMBO_WIDTH
            return max(24, base_w - 44)
        return max(24, edit_rect.width() - 4)

    def elidedCurrentText(self) -> str:
        full_text = self.currentText()
        if not full_text:
            return ""
        return self.fontMetrics().elidedText(
            full_text, Qt.TextElideMode.ElideRight, self._available_text_width()
        )

    def isTextElided(self) -> bool:
        full_text = self.currentText()
        return bool(full_text) and self.elidedCurrentText() != full_text

    def _refresh_elided_tooltip(self) -> None:
        full_text = self.currentText()
        if full_text and self.isTextElided():
            if self._custom_tooltip and self._custom_tooltip != full_text:
                target = f"{full_text}\n{self._custom_tooltip}"
            else:
                target = full_text
        else:
            target = self._custom_tooltip
        if super().toolTip() != target:
            self._applying_auto_tooltip = True
            try:
                super().setToolTip(target)
            finally:
                self._applying_auto_tooltip = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_elided_tooltip()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_elided_tooltip()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event is not None and event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.Polish,
        ):
            self._refresh_elided_tooltip()

    def paintEvent(self, _event) -> None:
        painter = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        edit_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            opt,
            QStyle.SubControl.SC_ComboBoxEditField,
            self,
        )
        avail = max(24, edit_rect.width() - 4)
        opt.currentText = self.fontMetrics().elidedText(
            opt.currentText, Qt.TextElideMode.ElideRight, avail
        )
        self._refresh_elided_tooltip()
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, opt)
