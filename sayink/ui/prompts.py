"""Chinese action buttons for questions and short text prompts.

Qt's standard Yes/No and OK/Cancel stay English because the app does not
ship a QTranslator. Callers pass the verb the button actually performs.
"""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)


_STANDARD_BUTTON_LABELS = {
    QMessageBox.StandardButton.Ok: "确定",
    QMessageBox.StandardButton.Cancel: "取消",
    QMessageBox.StandardButton.Yes: "确定",
    QMessageBox.StandardButton.No: "取消",
    QMessageBox.StandardButton.Close: "关闭",
}

_ENGLISH_FALLBACK_LABELS = {
    "ok": "确定",
    "cancel": "取消",
    "yes": "确定",
    "no": "取消",
    "close": "关闭",
}


def localize_message_box_buttons(box: QMessageBox) -> None:
    """Translate standard English Ok/Cancel/Yes/No/Close buttons into Chinese."""
    if not isinstance(box, QMessageBox):
        return
    for btn in box.buttons():
        std = box.standardButton(btn)
        if std in _STANDARD_BUTTON_LABELS:
            btn.setText(_STANDARD_BUTTON_LABELS[std])
            continue
        cleaned = (btn.text() or "").replace("&", "").strip().lower()
        if cleaned in _ENGLISH_FALLBACK_LABELS:
            btn.setText(_ENGLISH_FALLBACK_LABELS[cleaned])


def _resolve_primary_button(box: QMessageBox, primary: object | None) -> object | None:
    if primary is not None:
        return primary
    buttons = box.buttons()
    if len(buttons) == 1:
        return buttons[0]
    default_btn = box.defaultButton()
    accept_roles = (
        QMessageBox.ButtonRole.AcceptRole,
        QMessageBox.ButtonRole.YesRole,
        QMessageBox.ButtonRole.ActionRole,
    )
    if default_btn in buttons and box.buttonRole(default_btn) in accept_roles:
        return default_btn
    for btn in buttons:
        if box.buttonRole(btn) in (QMessageBox.ButtonRole.AcceptRole, QMessageBox.ButtonRole.YesRole):
            return btn
    return default_btn if default_btn in buttons else None


def style_message_box(
    box: QMessageBox,
    *,
    primary: object | None = None,
    destructive: bool = False,
) -> None:
    """Localize standard buttons and apply active theme tokens + dark titlebar to a QMessageBox."""
    if not isinstance(box, QMessageBox):
        return
    from sayink.ui import design_tokens as tok
    from sayink.ui import settings_styles as ss
    from sayink.ui.theme import sync_window_dark_titlebar

    localize_message_box_buttons(box)
    resolved_primary = _resolve_primary_button(box, primary)
    axis = getattr(tok, "ACTIVE_THEME", "light")
    box.setProperty("_sayinkStyledPrimary", resolved_primary)
    box.setProperty("_sayinkStyledDestructive", bool(destructive))
    box.setProperty("_sayinkMessageBoxStyled", axis)

    box.setStyleSheet(
        ss.WINDOW_CSS
        + f"\nQMessageBox {{ background: {tok.BG}; color: {tok.TEXT}; }}"
        + f"\nQMessageBox QLabel {{ color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; background: transparent; }}"
    )
    primary_css = ss.BTN_DANGER_SOLID_SM if destructive else ss.BTN_ACCENT_SM
    for btn in box.buttons():
        btn.setMinimumWidth(68)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(primary_css if btn is resolved_primary else ss.BTN_GHOST_SM)
    sync_window_dark_titlebar(box, axis == "dark")


def confirm_box(
    parent: QWidget | None,
    title: str,
    text: str,
    *,
    accept: str,
    cancel: str = "取消",
    default_accept: bool = False,
    destructive: bool = False,
    informative_text: str = "",
) -> tuple[QMessageBox, object]:
    """Build a question. The second value is the accept button.

    Delete-style questions default to 取消. ``default_accept`` keeps Enter
    on the confirming action when that action is not destructive.
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    if informative_text:
        box.setInformativeText(informative_text)
    box.setIcon(QMessageBox.Icon.Warning if destructive else QMessageBox.Icon.Question)
    role = QMessageBox.ButtonRole.DestructiveRole if destructive else QMessageBox.ButtonRole.AcceptRole
    accept_btn = box.addButton(accept, role)
    cancel_btn = box.addButton(cancel, QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(accept_btn if default_accept and not destructive else cancel_btn)
    box.setEscapeButton(cancel_btn)
    style_message_box(box, primary=accept_btn, destructive=destructive)
    return box, accept_btn


def retire_modal_dialog(dialog: object) -> None:
    """Detach and schedule deletion of a finished modal dialog (no-op on test doubles)."""
    if dialog is None:
        return
    from PyQt6 import sip
    from PyQt6.QtCore import QObject

    if isinstance(dialog, QObject):
        try:
            if not sip.isdeleted(dialog):
                set_parent = getattr(dialog, "setParent", None)
                if callable(set_parent):
                    set_parent(None)
                dialog.deleteLater()
        except RuntimeError:
            pass


def alert_error(parent: QWidget | None, title: str, text: str) -> None:
    """Show a themed error dialog with a Chinese 确定 button."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    box.setIcon(QMessageBox.Icon.Critical)
    ok_btn = box.addButton("确定", QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok_btn)
    box.setEscapeButton(ok_btn)
    style_message_box(box, primary=ok_btn)
    try:
        box.exec()
    finally:
        retire_modal_dialog(box)


def confirm(
    parent: QWidget | None,
    title: str,
    text: str,
    *,
    accept: str,
    cancel: str = "取消",
    default_accept: bool = False,
    destructive: bool = False,
) -> bool:
    box, accept_btn = confirm_box(
        parent, title, text,
        accept=accept, cancel=cancel,
        default_accept=default_accept, destructive=destructive,
    )
    try:
        box.exec()
        return box.clickedButton() is accept_btn
    finally:
        retire_modal_dialog(box)


def text_prompt_box(
    parent: QWidget | None,
    title: str,
    label: str,
    text: str = "",
    *,
    validator=None,
    suggested_name: bool = False,
) -> tuple[QDialog, QLineEdit]:
    """A one-line prompt whose buttons say 保存 and 取消."""
    from sayink.ui import design_tokens as tok
    from sayink.ui import settings_styles

    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(420)
    dialog.setStyleSheet(
        settings_styles.WINDOW_CSS
        + f"\nQDialog {{ background: {tok.BG}; color: {tok.TEXT}; }}"
        + "\nQDialogButtonBox { button-layout: 1; }"
    )
    layout = QVBoxLayout(dialog)
    message = QLabel(label, dialog)
    if suggested_name:
        message.setTextFormat(Qt.TextFormat.PlainText)
    message.setWordWrap(True)
    layout.addWidget(message)
    edit = QLineEdit(text, dialog)
    edit.setAccessibleName(title)
    layout.addWidget(edit)
    error_label = QLabel("", dialog)
    error_label.setObjectName("promptErrorLabel")
    error_label.setWordWrap(True)
    error_label.setStyleSheet(
        f"color: {tok.RED_TEXT}; font-size: {tok.TYPE_CAPTION}px;"
        " font-weight: 700; background: transparent;"
    )
    error_label.hide()
    layout.addWidget(error_label)
    dialog._error_label = error_label  # type: ignore[attr-defined]
    buttons = QDialogButtonBox(dialog)
    buttons.setStyleSheet("QDialogButtonBox { button-layout: 1; }")
    save = buttons.addButton("确认姓名" if suggested_name else "保存", QDialogButtonBox.ButtonRole.AcceptRole)
    cancel = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
    save.setStyleSheet(settings_styles.BTN_PRIMARY)
    cancel.setStyleSheet(settings_styles.BTN_GHOST)
    save.setCursor(Qt.CursorShape.PointingHandCursor)
    cancel.setCursor(Qt.CursorShape.PointingHandCursor)
    save.setDefault(True)
    cancel.setAutoDefault(False)

    def _set_validation_error(err: str) -> None:
        msg = (err or "").strip()
        if msg:
            error_label.setText(msg)
            error_label.show()
            edit.setStyleSheet(
                f"QLineEdit {{ background: {tok.SURFACE}; color: {tok.TEXT};"
                f" border: 2px solid {tok.RED_TEXT}; border-radius: {tok.RADIUS_MD}px;"
                " padding: 5px 11px; }"
            )
        else:
            error_label.clear()
            error_label.hide()
            edit.setStyleSheet("")

    dialog.set_validation_error = _set_validation_error  # type: ignore[attr-defined]

    def _on_accept() -> None:
        if callable(validator):
            err = validator(edit.text())
            if err:
                _set_validation_error(str(err))
                edit.setFocus()
                return
        _set_validation_error("")
        dialog.accept()

    edit.textChanged.connect(lambda _txt: _set_validation_error("") if error_label.isVisible() else None)
    buttons.accepted.connect(_on_accept)
    reject_name = None
    if suggested_name:
        reject_name = buttons.addButton("驳回并恢复编号", QDialogButtonBox.ButtonRole.ActionRole)
        reject_name.setStyleSheet(settings_styles.BTN_GHOST)
        reject_name.setCursor(Qt.CursorShape.PointingHandCursor)
        reject_name.setAutoDefault(False)
        reject_name.clicked.connect(edit.clear)
        reject_name.clicked.connect(_on_accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)

    def _reapply_prompt_theme() -> None:
        from sayink.ui.theme import sync_window_dark_titlebar

        dialog.setStyleSheet(
            settings_styles.WINDOW_CSS
            + f"\nQDialog {{ background: {tok.BG}; color: {tok.TEXT}; }}"
            + "\nQDialogButtonBox { button-layout: 1; }"
        )
        error_label.setStyleSheet(
            f"color: {tok.RED_TEXT}; font-size: {tok.TYPE_CAPTION}px;"
            " font-weight: 700; background: transparent;"
        )
        save.setStyleSheet(settings_styles.BTN_PRIMARY)
        cancel.setStyleSheet(settings_styles.BTN_GHOST)
        if reject_name is not None:
            reject_name.setStyleSheet(settings_styles.BTN_GHOST)
        if error_label.isVisible():
            edit.setStyleSheet(
                f"QLineEdit {{ background: {tok.SURFACE}; color: {tok.TEXT};"
                f" border: 2px solid {tok.RED_TEXT}; border-radius: {tok.RADIUS_MD}px;"
                " padding: 5px 11px; }"
            )
        sync_window_dark_titlebar(dialog, getattr(tok, "ACTIVE_THEME", "light") == "dark")

    dialog.reapply_theme = _reapply_prompt_theme  # type: ignore[attr-defined]
    _reapply_prompt_theme()
    edit.setFocus()
    return dialog, edit


def prompt_text(
    parent: QWidget | None,
    title: str,
    label: str,
    text: str = "",
    *,
    validator=None,
    suggested_name: bool = False,
) -> str | None:
    """Return the entered text, including "", or None when cancelled."""
    dialog, edit = text_prompt_box(parent, title, label, text, validator=validator, suggested_name=suggested_name)
    try:
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return edit.text()
    finally:
        retire_modal_dialog(dialog)
