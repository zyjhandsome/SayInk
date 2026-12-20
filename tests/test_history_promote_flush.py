"""F05: promoting history must not report success when the meeting write fails."""

from __future__ import annotations

from PyQt6.QtWidgets import QPushButton

from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_store import MeetingStore
from sayink.ui.history_window import HistoryWindow


def _seed(store: HistoryStore) -> None:
    store.enqueue(
        SegmentRecord(
            session_id="s1",
            seq=0,
            created_at=1_700_000_000_000,
            captured_at=1_700_000_000_000,
            duration_ms=1000,
            raw_text="用于验证转为会议的第1句话。",
            trigger_mode="hotkey",
        )
    )
    assert store.flush(timeout=2.0)


def _button(window: HistoryWindow, *, text: str | None = None, accessible_name: str | None = None) -> QPushButton:
    for button in window.findChildren(QPushButton):
        if accessible_name and button.accessibleName() == accessible_name:
            return button
        if text and button.text() == text:
            return button
    raise AssertionError(f"missing button text={text!r} accessible_name={accessible_name!r}")


def _feedback_text(window: HistoryWindow) -> str:
    return window.toast_widget.label.text()


def _promote_selected(window: HistoryWindow) -> None:
    window.set_selection_mode(True)
    for item in window.session_items():
        item.setSelected(True)
    _button(window, text="转为会议").click()


def test_promote_reports_failure_when_meeting_flush_fails(qapp, tmp_path, monkeypatch):
    store = HistoryStore(db_path=tmp_path / "history.db")
    window = HistoryWindow(store)
    emitted: list[str] = []
    window.meeting_created.connect(emitted.append)
    try:
        _seed(store)
        window.refresh()
        window.show()
        monkeypatch.setattr(MeetingStore, "flush", lambda self, timeout=2.0: False)

        _promote_selected(window)

        assert emitted == []
        assert "已转为会议" not in _feedback_text(window)
        assert store.list_sessions()
    finally:
        window.close()
        store.close(timeout=5)


def test_promote_succeeds_when_meeting_is_readable(qapp, tmp_path):
    store = HistoryStore(db_path=tmp_path / "history-ok.db")
    window = HistoryWindow(store)
    emitted: list[str] = []
    window.meeting_created.connect(emitted.append)
    try:
        _seed(store)
        window.refresh()
        window.show()
        _promote_selected(window)

        assert len(emitted) == 1
        assert MeetingStore(store).get_meeting(emitted[0]) is not None
        assert "已转为会议" in _feedback_text(window)
    finally:
        window.close()
        store.close(timeout=5)
