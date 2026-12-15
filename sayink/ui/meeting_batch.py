"""Copy for confirming a hard delete of several meetings."""

from __future__ import annotations

from PyQt6.QtWidgets import QPushButton, QSizePolicy


def batch_delete_copy(count: int, live_count: int, *, title: str = "") -> tuple[str, str]:
    if count == 1 and title.strip():
        text = f"删除「{title.strip()}」？"
    else:
        text = f"删除 {count} 场已结束的会议？"
    info = "文字稿、笔记、标记与纪要会一起删除，无法撤销。"
    if live_count:
        info += f"另有 {live_count} 场正在进行，不会删除。"
    return text, info


def confirm_batch_delete(parent, count: int, live_count: int, *, title: str = "") -> bool:
    if count <= 0:
        return False
    from sayink.ui.prompts import confirm_box

    text, info = batch_delete_copy(count, live_count, title=title)
    box, delete = confirm_box(
        parent,
        "删除会议",
        text,
        accept="删除",
        cancel="取消",
        destructive=True,
        informative_text=info,
    )
    from sayink.ui.prompts import retire_modal_dialog

    try:
        box.exec()
        return box.clickedButton() == delete
    finally:
        retire_modal_dialog(box)


def fit_action_button(button: QPushButton, *, pad: int = 28) -> None:
    """Keep the label intact. A narrow column must not squeeze it to one glyph."""
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    button.ensurePolished()
    button.setMinimumWidth(button.fontMetrics().horizontalAdvance(button.text()) + pad)
