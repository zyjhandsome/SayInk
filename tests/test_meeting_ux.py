"""Interaction contracts for meeting review, edits, exports and corrections."""
from __future__ import annotations

import sqlite3

import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, QTimer, Qt, QUrl
from PyQt6.QtGui import QColor, QMouseEvent, QTextCursor
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QPushButton

from sayink.ui import design_tokens as tok
from sayink.ui.design_tokens import SECONDARY_CONTAINER
from sayink.ui.flow_layout import PairedToolBar

from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController, MeetingOptions, MeetingState, resolve_capabilities
from sayink.meeting_store import MeetingStore
from sayink.ui.meeting_page import (
    MeetingPage,
    _SegmentTextDialog,
    _export_kind,
    _with_export_suffix,
    notes_for_display,
)


@pytest.fixture
def meeting(config, tmp_path):
    config.set("llm.api_url", "http://localhost:11434/v1")
    config.set("llm.model_name", "local-model")
    history = HistoryStore(db_path=tmp_path / "meetings.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    record = controller.store.create_meeting(title="设计评审")
    for seq, speaker_id, text in ((2, 1, "采用方案 A"), (7, 2, "下周开始验证"), (9, 2, "完成后再发布")):
        history.enqueue(SegmentRecord(record.id, seq, record.started_at + seq * 1000,
                                      raw_text=text, speaker_id=speaker_id, trigger_mode="meeting",
                                      captured_at=record.started_at + seq * 1000))
    controller.store.end_meeting(record.id, ended_at=record.started_at + 85_000)
    controller.store.save_notes(record.id, template_id="general", model="m", json_payload="",
                                markdown="# 设计评审\n\n## 摘要\n采用方案 A。[00:00:02]\n", duration_ms=1)
    controller.store.flush()
    page = MeetingPage(config, controller)
    page.show_meeting(record.id)
    yield page, controller, history, record
    for timer in page.findChildren(QTimer):
        timer.stop()
    page.hide()
    page.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    controller.shutdown()
    history.close(timeout=2)


def test_meeting_list_renders_on_an_ansi_code_page(config, tmp_path, ansi_locale):
    history = HistoryStore(db_path=tmp_path / "meetings.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    record = controller.store.create_meeting()
    controller.store.end_meeting(record.id, ended_at=record.started_at + 60_000)
    controller.store.flush()
    page = MeetingPage(config, controller)
    try:
        assert page.meeting_count() == 1
        row_text = page._list.item(0).data(Qt.ItemDataRole.AccessibleTextRole)
        assert row_text.splitlines()[0].endswith(" 会议")
        assert " · 今天 " in row_text.splitlines()[1]
    finally:
        page.deleteLater()
        controller.shutdown()
        history.close(timeout=2)


def test_unchanged_meeting_refresh_reuses_rows(meeting):
    page, controller, _history, record = meeting
    item = page._list.item(0)
    row = page._list.itemWidget(item)
    page.refresh()
    assert page._list.item(0) is item
    assert page._list.itemWidget(item) is row
    controller.store.save_user_markdown(record.id, "更新后的正文。")
    controller.store.flush()
    page.refresh()
    assert page._list.item(0) is item
    assert "更新后的正文。" in page._notes_view.toPlainText()


def test_empty_search_explains_result_and_clears_old_details(meeting):
    page, _controller, _history, record = meeting
    page.show()
    page._search_edit.setText("没有这场会议")
    page._perform_search()
    assert page.meeting_count() == 0
    assert "找到 0 场" in page._list_summary.text()
    assert "未找到" in page._empty_label.text()
    assert page._empty_label.isVisible()
    assert page._clear_search_btn.isVisible()
    assert page._detail_pane.isHidden()
    assert page._detail_title.placeholderText() == "会议标题"
    page._clear_search_btn.click()
    page._perform_search()
    assert page.meeting_count() == 1
    assert page.current_meeting_id == record.id
    assert page._detail_pane.isVisible()
    assert page._clear_search_btn.isHidden()


def test_failed_draft_save_does_not_replace_search_results(meeting, monkeypatch):
    page, controller, _history, record = meeting
    page._toggle_edit()
    page._notes_edit.setPlainText("尚未保存的草稿")
    monkeypatch.setattr(controller, "save_user_markdown", lambda *_: False)
    page._search_edit.setText("没有这场会议")
    page._perform_search()
    assert page.current_meeting_id == record.id
    assert page._search_edit.text() == ""
    assert page._notes_edit.toPlainText() == "尚未保存的草稿"
    assert page._editing_notes


def test_live_updates_preserve_selection_and_reading_position(meeting):
    from PyQt6.QtGui import QTextCursor

    page, controller, history, _record = meeting
    options = MeetingOptions(title="实时核对", input_source="mixed")
    caps = resolve_capabilities(page._config, options, dictation_model_id="funasr-nano")
    record = controller.begin(options, caps)
    page.resize(900, 600)
    page.show()
    for seq in range(30):
        history.enqueue(SegmentRecord(record.id, seq, record.started_at + seq * 1000,
            raw_text="核对之前的发言，不要跳回开头。" * 10, trigger_mode="meeting",
            captured_at=record.started_at + seq * 1000))
    history.flush()
    page._render_live()
    QApplication.processEvents()
    view = page._live_transcript
    cursor = view.textCursor()
    cursor.setPosition(200)
    cursor.setPosition(220, QTextCursor.MoveMode.KeepAnchor)
    view.setTextCursor(cursor)
    view.verticalScrollBar().setValue(60)
    selection = view.textCursor().selectedText()
    assert selection
    assert view.verticalScrollBar().value() == 60
    history.enqueue(SegmentRecord(record.id, 30, record.started_at + 30_000,
        raw_text="新发言", trigger_mode="meeting", captured_at=record.started_at + 30_000))
    history.flush()
    page._render_live()
    assert view.textCursor().selectedText() == selection
    assert view.verticalScrollBar().value() == 60
    cursor.clearSelection()
    view.setTextCursor(cursor)
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
    history.enqueue(SegmentRecord(record.id, 31, record.started_at + 31_000,
        raw_text="继续跟随新发言", trigger_mode="meeting", captured_at=record.started_at + 31_000))
    history.flush()
    page._render_live()
    assert view.verticalScrollBar().value() == view.verticalScrollBar().maximum()


def test_live_updates_append_without_removing_existing_text(meeting):
    page, controller, history, _record = meeting
    options = MeetingOptions(title="长会议增量显示", input_source="microphone")
    caps = resolve_capabilities(page._config, options, dictation_model_id="funasr-nano")
    record = controller.begin(options, caps)
    for seq in range(40):
        history.enqueue(SegmentRecord(record.id, seq, record.started_at + seq * 1000,
                                      raw_text=f"第 {seq} 条完整发言。" * 10, speaker_id=1, trigger_mode="meeting"))
    history.flush()
    page._render_live()
    reader = page._live_transcript
    before, blocks = reader.toPlainText(), reader.document().blockCount()
    changes = []
    reader.document().contentsChange.connect(lambda _pos, removed, _added: changes.append(removed))
    history.enqueue(SegmentRecord(record.id, 40, record.started_at + 40_000,
                                  raw_text="新发言只追加一次。", speaker_id=2, trigger_mode="meeting"))
    history.flush()

    page._render_live()

    assert reader.toPlainText().startswith(before)
    assert reader.toPlainText().count("新发言只追加一次。") == 1
    assert reader.document().blockCount() == blocks + 1
    assert not any(changes)
    page._render_live()
    assert reader.toPlainText().count("新发言只追加一次。") == 1


def test_find_live_transcript_keeps_meeting_recording(meeting):
    page, controller, history, _record = meeting
    options = MeetingOptions(title="实时查找")
    record = controller.begin(options, resolve_capabilities(page._config, options, dictation_model_id="funasr-nano"))
    history.enqueue(SegmentRecord(record.id, 0, record.started_at,
        raw_text="确认发布范围，然后确认测试结果。", trigger_mode="meeting", speaker_id=1))
    history.flush()
    page.show()
    page._render_live()
    page.focus_search()
    assert page._live_find_bar.isVisible()
    page._live_find_edit.setText("确认")
    first = page._live_transcript.textCursor().selectionStart()
    assert page._live_transcript.textCursor().selectedText() == "确认"
    page._find_live_text()
    assert page._live_transcript.textCursor().selectionStart() > first
    page._find_live_text()
    assert page._live_transcript.textCursor().selectionStart() == first
    page._live_find_edit.setText("不存在")
    assert page._live_find_status.text() == "未找到"
    assert controller.is_active
    page._close_live_find()
    assert page._live_find_bar.isHidden()


def test_meeting_pause_action_and_user_facing_status(meeting):
    page, controller, _history, _record = meeting
    options = MeetingOptions()
    caps = resolve_capabilities(page._config, options, dictation_model_id="funasr-nano")
    controller.begin(options, caps)
    page.show()
    requested = []
    page.pause_requested.connect(lambda: requested.append(True))
    assert page._pause_btn.isVisible()
    page._pause_btn.click()
    assert requested == [True]
    assert "funasr" not in page._live_caps.text()
    assert "Silero" not in page._live_caps.text()
    assert "funasr" in page._live_caps.toolTip()
    controller.pause("你已暂停采集")
    assert page._pause_btn.isHidden()
    assert page._resume_btn.isVisible()
    assert page._resume_btn.accessibleName() == "继续会议采集"
    assert page._resume_btn.toolTip()
    controller.resume()
    assert page._pause_btn.isVisible()
    assert page._resume_btn.isHidden()


def test_copy_tracks_tab_and_works_without_minutes(meeting, monkeypatch):
    page, controller, _history, record = meeting
    copied = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)
    page.show()
    page._copy_btn.click()
    assert copied[-1].startswith("# 设计评审")
    page._tab_transcript.click()
    assert page._transcript_copy_btn.text() == "复制文字稿"
    assert page._transcript_copy_btn.isVisible()
    assert not page._copy_btn.isVisible()
    QApplication.processEvents()
    QTest.mouseClick(page._transcript_copy_btn, Qt.MouseButton.LeftButton)
    assert copied[-1] == controller.transcript_text(record.id)
    assert "说话人2：下周开始验证" in copied[-1]
    controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="")
    controller.store.flush()
    page._render_detail()
    assert page._transcript_copy_btn.isVisible() and page._transcript_copy_btn.isEnabled()
    page._tab_notes.click()
    assert not page._transcript_copy_btn.isVisible()
    assert page._copy_btn.isVisible()
    assert not page._copy_btn.isEnabled()


def test_transcript_copy_reports_clipboard_failure(meeting, monkeypatch):
    page, _controller, _history, _record = meeting
    page.show()
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda _text: False)
    page._tab_transcript.click()
    page._transcript_copy_btn.click()
    assert "复制失败" in page._status_label.text()


def test_transcript_copy_is_disabled_for_empty_meeting(meeting):
    page, controller, _history, _record = meeting
    empty = controller.store.create_meeting(title="空录音")
    controller.store.end_meeting(empty.id)
    assert controller.store.flush()
    page.show()
    page.show_meeting(empty.id)
    page._tab_transcript.click()
    assert page._transcript_copy_btn.isVisible() and not page._transcript_copy_btn.isEnabled()


def test_export_kind_follows_filter_and_rewrites_the_suffix():
    assert _export_kind(r"C:\tmp\notes.md", "SRT 字幕 (*.srt)") == "srt"
    assert _export_kind(r"C:\tmp\talk.srt", "Markdown (*.md)") == "srt"
    assert _export_kind(r"C:\tmp\talk.txt", "") == "txt"
    assert _export_kind(r"C:\tmp\talk.md", "Markdown (*.md)") == "md"
    assert _with_export_suffix(r"C:\tmp\talk.md", "srt").endswith(".srt")
    assert _with_export_suffix(r"C:\tmp\talk.SRT", "srt").endswith(".SRT")


def test_srt_export_writes_transcript_cues(meeting, monkeypatch, tmp_path):
    page, _controller, _history, _record = meeting
    out = tmp_path / "talk.md"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName",
        lambda *_args, path=out: (str(path), "SRT 字幕 (*.srt)"),
    )
    page._export("srt")
    written = tmp_path / "talk.srt"
    text = written.read_text(encoding="utf-8")
    assert "-->" in text
    assert "采用方案 A" in text
    assert "当前草稿" not in text
    assert page._status_label.text() == "已导出文字稿字幕" or "字幕" in page._status_label.text()


def test_draft_copy_and_export_use_unsaved_text_without_saving_it(meeting, monkeypatch, tmp_path):
    page, controller, _history, record = meeting
    page._toggle_edit()
    page._notes_edit.setPlainText("当前草稿")
    copied = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)
    page._copy_btn.click()
    assert page._copy_btn.text() == "复制草稿"
    assert copied == ["当前草稿"]
    for scope in ("notes", "transcript", "all"):
        out = tmp_path / f"{scope}.md"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args, path=out: (str(path), "Markdown (*.md)"))
        page._export(scope)
    assert (tmp_path / "notes.md").read_text(encoding="utf-8") == "当前草稿"
    transcript = (tmp_path / "transcript.md").read_text(encoding="utf-8")
    assert "当前草稿" not in transcript and "## 文字稿" in transcript
    complete = (tmp_path / "all.md").read_text(encoding="utf-8")
    assert "当前草稿" in complete and "说话人1：采用方案 A" in complete
    assert "当前草稿" not in controller.store.get_notes(record.id).markdown
    page._toggle_edit()
    assert controller.store.get_notes(record.id).markdown == "当前草稿"


def test_template_choice_survives_refresh_and_is_used_for_generation(meeting, monkeypatch):
    page, controller, _history, record = meeting
    page._template_combo.setCurrentIndex(page._template_combo.findData("standup"))
    page.refresh()
    assert page._template_combo.currentData() == "standup"
    assert "下次生成" in page._content_hint.text()
    assert controller.store.get_notes(record.id).template_id == "general"
    called = []
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    monkeypatch.setattr(controller, "generate", lambda mid, **kwargs: called.append((mid, kwargs)))
    page._toggle_edit()
    page._notes_edit.setPlainText("修改之后再生成")
    page._generate()
    assert called == [(record.id, {"template_id": "standup"})]
    assert controller.store.get_notes(record.id).markdown == "修改之后再生成"


def test_custom_template_added_in_settings_is_available_for_generation(meeting, monkeypatch):
    page, controller, _history, record = meeting
    page._config.set("meeting.custom_templates", [{"id": "custom-project", "name": "项目跟进", "focus": "列出阻塞", "sections": ["action_items"]}])
    page.refresh()
    page._template_combo.setCurrentIndex(page._template_combo.findData("custom-project"))
    called = []
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    monkeypatch.setattr(controller, "generate", lambda mid, **kwargs: called.append((mid, kwargs)))
    page._generate()
    assert called == [(record.id, {"template_id": "custom-project"})]


def test_empty_minutes_instructions_wrap_in_a_narrow_pane(meeting):
    page, controller, _history, _record = meeting
    page._config.set("llm.api_url", "")
    empty = controller.store.create_meeting(title="待整理")
    controller.store.end_meeting(empty.id)
    controller.store.flush()
    page.resize(720, 520)
    page.show_meeting(empty.id)
    page.show()
    QApplication.processEvents()
    assert page._notes_stack.currentWidget() is page._notes_empty
    assert page._notes_empty.wordWrap()
    assert "配置 AI 接口" in page._notes_empty.text()
    assert page._notes_empty.heightForWidth(250) > page._notes_empty.fontMetrics().height()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_minutes_tabs_keep_text_space_when_focused(meeting, mode):
    from PyQt6.QtWidgets import QStyle, QStyleOptionButton
    from sayink.ui import design_tokens

    page, _controller, _history, _record = meeting
    design_tokens.activate(mode)
    page.reapply_theme()
    page.resize(880, 580)
    page.show()
    QApplication.setActiveWindow(page)
    QApplication.processEvents()
    for button in (page._tab_notes, page._tab_transcript):
        button.clearFocus()
        QApplication.processEvents()
        option = QStyleOptionButton()
        button.initStyleOption(option)
        normal = button.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, button)
        button.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        assert button.hasFocus()
        button.initStyleOption(option)
        focused = button.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, button)
        assert normal == focused
        assert focused.height() >= button.fontMetrics().boundingRect(button.text()).height()


def test_refinement_choice_changes_next_action_but_keeps_current_result_labels(meeting):
    page, controller, _history, record = meeting
    page._template_combo.setCurrentIndex(page._template_combo.findData("refine"))
    assert page._generate_btn.text() == "整理原文"
    assert page._copy_btn.text() == "复制纪要"
    assert page._tab_notes.text() == "纪要"
    assert "下次生成" in page._content_hint.text()
    assert controller.store.get_notes(record.id).template_id == "general"
    page.refresh()
    assert page._template_combo.currentData() == "refine"
    assert page._generate_btn.text() == "整理原文"


@pytest.mark.parametrize("structured", [False, True])
def test_refined_body_copy_export_edit_and_render_preserve_prose(meeting, monkeypatch, tmp_path, structured):
    page, controller, _history, record = meeting
    body = "时间：下周再讨论。\n\n保留 <div>、API 和 * 原文符号。"
    if structured:
        body += "\n\n### 验收条件\n\n- 登录\n- 导出\n\n1. 安装\n2. 验证"
    controller.store.save_notes(record.id, template_id="refine", model="m", json_payload="", markdown=body)
    controller.store.flush()
    page._on_generation_finished(record.id)
    assert page._tab_notes.text() == "精整正文"
    assert page._copy_btn.text() == "复制精整正文"
    assert page._generate_btn.text() == "重新整理"
    assert page._export_actions["notes"].text() == "仅导出精整正文"
    assert "时间：下周再讨论。" in page._notes_view.toPlainText()
    assert "<div>" in page._notes_view.toPlainText()
    assert "* 原文符号" in page._notes_view.toPlainText()
    if structured:
        doc = page._notes_view.document()
        assert doc.find("验收条件").block().blockFormat().headingLevel() == 3
        assert doc.find("登录").currentList().itemText(doc.find("登录").block()) != "1."
        assert doc.find("验证").currentList().itemText(doc.find("验证").block()) == "2."
    assert "原文已精整" in page._status_label.text()
    copied = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)
    page._copy_btn.click()
    assert copied == [body]
    dialogs = []
    output = tmp_path / "refined.md"
    def choose(*args):
        dialogs.append(args)
        return str(output), "Markdown (*.md)"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    page._export("notes")
    assert "精整正文" in dialogs[0][1] and "精整正文" in dialogs[0][2]
    assert output.read_text(encoding="utf-8") == body
    page._template_combo.setCurrentIndex(page._template_combo.findData("general"))
    assert page._copy_btn.text() == "复制精整正文"
    assert page._generate_btn.text() == "重新生成"
    page._toggle_edit()
    page._notes_edit.setPlainText("精整正文的手动修改。")
    assert page._copy_btn.text() == "复制草稿"
    page._toggle_edit()
    assert controller.store.get_notes(record.id).markdown == "精整正文的手动修改。"


def test_cross_template_restore_swaps_body_and_metadata_and_survives_rerender(meeting):
    page, controller, _history, record = meeting
    before = controller.store.get_notes(record.id)
    controller.store.save_notes(record.id, template_id="refine", model="other", json_payload='{"kind":"refine","paragraphs":[]}',
                                markdown="精整正文。", generated_at=before.generated_at + 100, chunked=True)
    controller.store.flush()
    page._on_generation_finished(record.id)
    assert page._restore_action.text() == "恢复上一版纪要"
    # Rerendering the current version must not overwrite the real backup.
    current = controller.store.get_notes(record.id)
    controller.store.save_notes(record.id, template_id=current.template_id, model=current.model,
                                json_payload=current.json_payload, markdown=current.markdown, keep_previous=True,
                                generated_at=current.generated_at, chunked=True)
    controller.store.flush()
    page._restore_previous()
    restored = controller.store.get_notes(record.id)
    assert restored.template_id == "general" and restored.model == before.model
    assert restored.markdown == before.markdown and restored.generated_at == before.generated_at
    assert restored.json_payload == before.json_payload and not restored.chunked
    assert page._copy_btn.text() == "复制纪要"
    assert page._template_combo.currentData() == "general"
    assert page._restore_action.text() == "恢复上一版精整正文"
    page._restore_previous()
    restored = controller.store.get_notes(record.id)
    assert restored.template_id == "refine" and restored.model == "other" and restored.chunked
    assert page._copy_btn.text() == "复制精整正文" and page._generate_btn.text() == "重新整理"


def test_refinement_dispatch_uses_raw_transcript_and_failure_preserves_saved_result(meeting, monkeypatch):
    _page, controller, history, record = meeting
    history.enqueue(SegmentRecord(record.id, 20, record.started_at + 20_000, raw_text="原文不能删。",
                                  polished_text="改过的文字。", trigger_mode="meeting", speaker_id=1))
    history.flush()
    seen = []
    monkeypatch.setattr(controller._generator, "generate", seen.append)
    assert controller.generate(record.id, template_id="refine")
    assert seen[0].lines[-1].text == "原文不能删。"
    before = controller.store.get_notes(record.id)
    controller._on_generation_error("第2段未通过完整性检查")
    assert controller.store.get_notes(record.id) == before


def test_generation_locks_edit_template_and_restore_then_unlocks_on_failure(meeting):
    page, controller, _history, record = meeting
    controller.store.save_notes(record.id, template_id="refine", model="m", json_payload="", markdown="精整正文。")
    controller.store.flush()
    controller._generating_for = record.id
    controller.generation_progress.emit(record.id, "正在整理原文… 第 1/2 段")
    assert not page._template_combo.isEnabled()
    assert not page._edit_btn.isEnabled()
    assert not page._restore_action.isEnabled()
    assert not page._generate_btn.isEnabled()
    assert page._generate_btn.text() == "整理中…"
    assert not page._cancel_btn.isHidden()
    assert page._notes_state.text() == "正在整理原文… 第 1/2 段"
    assert page._notes_state.toolTip().startswith("整理进行中")
    assert not page._status_label.isVisible()
    assert "取消" in page._content_hint.text()
    assert "font-weight: 700" in page._notes_state.styleSheet()
    page._restore_previous()
    assert controller.store.get_notes(record.id).template_id == "refine"
    controller._on_generation_error("本次结果未保存")
    assert page._template_combo.isEnabled() and page._edit_btn.isEnabled()
    assert page._restore_action.isEnabled() and page._generate_btn.isEnabled()


def _row_text(page, meeting_id):
    item = next(page._list.item(i) for i in range(page._list.count())
                if page._list.item(i).data(Qt.ItemDataRole.UserRole) == meeting_id)
    return item.data(Qt.ItemDataRole.AccessibleTextRole)


def _ended_without_notes(controller, history, title):
    other = controller.store.create_meeting(title=title)
    history.enqueue(SegmentRecord(other.id, 1, other.started_at + 1000, raw_text="先确认排期",
                                  speaker_id=1, trigger_mode="meeting", captured_at=other.started_at + 1000))
    controller.store.end_meeting(other.id, ended_at=other.started_at + 60_000)
    controller.store.flush()
    return other


def test_copying_a_transcript_paragraph_omits_hidden_actions(meeting):
    page, _controller, _history, _record = meeting
    page._switch_tab(1)
    page._render_detail()
    view = page._transcript_view
    assert "采用方案 A" in view.toPlainText()
    assert "编辑" in view.toPlainText()
    cursor = view.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    view.setTextCursor(cursor)
    copied = view.createMimeDataFromSelection().text()
    assert "采用方案 A" in copied
    assert "编辑" not in copied


def test_generate_queues_behind_another_meeting_and_can_leave_the_queue(meeting, monkeypatch):
    page, controller, _history, record = meeting
    other = controller.store.create_meeting(title="另一场")
    controller.store.end_meeting(other.id)
    controller.store.flush()
    controller._generating_for = other.id
    page.refresh()
    assert page.current_meeting_id == record.id
    assert page._generate_btn.isEnabled() and page._cancel_btn.isHidden()
    assert "纪要生成中" in _row_text(page, other.id)
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    page._generate()
    job = controller.store.queued_generation(record.id)
    assert job is not None and not job.automatic
    assert not page._generate_btn.isEnabled() and page._generate_btn.text() == "排队中…"
    assert "排队中" in page._notes_state.text() and "第 1 位" in page._notes_state.text()
    assert not page._cancel_btn.isHidden() and page._cancel_btn.text() == "取消排队"
    assert not page._template_combo.isEnabled()
    assert page._edit_btn.isEnabled()
    assert "纪要排队中" in _row_text(page, record.id)
    page._cancel_btn.click()
    assert controller.store.queued_generation(record.id) is None
    assert controller.generating_for == other.id
    assert page._generate_btn.isEnabled() and page._cancel_btn.isHidden()
    assert "纪要排队中" not in _row_text(page, record.id)
    controller._generating_for = ""


def test_an_open_draft_stops_generation_before_it_replaces_the_notes(meeting):
    page, controller, _history, record = meeting
    page._toggle_edit()
    page._notes_edit.setPlainText("还没点保存的草稿")
    started = []
    controller._generator.generate = started.append
    assert controller._start(record.id, "general") is None
    assert started == []
    assert controller.generating_for == ""
    assert controller.store.get_notes(record.id).markdown == "还没点保存的草稿"
    assert page._status_label.text() == "已保留正在编辑的纪要，未用生成结果覆盖。"
    assert "正在生成" not in page._status_label.text()
    assert page._notes_state.text().startswith("已手动编辑")


def test_a_draft_that_cannot_be_saved_is_not_reported_as_still_generating(meeting, monkeypatch):
    page, controller, _history, record = meeting
    page._toggle_edit()
    page._notes_edit.setPlainText("写了一半的纪要")
    monkeypatch.setattr(controller, "save_user_markdown", lambda *_: False)
    controller._generator.generate = lambda _request: None
    assert controller._start(record.id, "general") is None
    assert controller.generating_for == ""
    assert page._status_label.text() == "修改尚未保存，请重试；可先复制草稿保留内容。"
    assert "正在生成" not in page._status_label.text()
    assert page._editing_notes


def test_cancelling_a_refinement_names_the_refinement(meeting, monkeypatch):
    page, controller, _history, record = meeting
    controller.store.save_notes(record.id, template_id="refine", model="m", json_payload="", markdown="精整正文。")
    controller.store.flush()
    page.show_meeting(record.id)
    monkeypatch.setattr(controller._generator, "generate", lambda _request: None)
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    page._generate()
    page._cancel_btn.click()
    assert page._status_label.text() == "已取消原文整理，上一版精整正文保持不变。"


def test_an_unchanged_editor_still_lets_generation_start(meeting):
    page, controller, _history, record = meeting
    page._toggle_edit()
    started = []
    controller._generator.generate = started.append
    assert controller._start(record.id, "general") == ""
    assert len(started) == 1
    assert controller.generating_for == record.id
    assert page._notes_state.toolTip().startswith("生成进行中")


@pytest.mark.parametrize("typed", ["", "手写要点"])
def test_empty_manual_draft_does_not_drop_the_queued_minutes(meeting, monkeypatch, typed):
    page, controller, history, record = meeting
    waiting = _ended_without_notes(controller, history, "排队等纪要")
    seen = []
    monkeypatch.setattr(controller._generator, "generate", seen.append)
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    page._generate()
    assert controller.generating_for == record.id
    assert controller.generate(waiting.id)
    page.show_meeting(waiting.id)
    assert page._edit_btn.text() == "手写纪要"
    page._toggle_edit()
    page._notes_edit.setPlainText(typed)
    controller._on_generation_error("HTTP 401")
    if typed:
        # dfaacca protection: a real draft still wins over the model.
        assert controller.generating_for == ""
        assert len(seen) == 1
        assert controller.store.queued_generation(waiting.id) is None
        assert controller.store.get_notes(waiting.id).markdown == typed
        return
    assert controller.generating_for == waiting.id
    assert len(seen) == 2
    assert controller.store.get_notes(waiting.id) is None
    assert not page._editing_notes
    # Leaving an untouched editor must not dequeue the job either.
    from sayink.meeting_store import QUEUE_PRIORITY_USER

    controller._generating_for = ""
    controller.store.enqueue_generation(waiting.id, "general", priority=QUEUE_PRIORITY_USER)
    controller.store.flush()
    page._editing_notes = True
    page._notes_edit.setPlainText("")
    assert page._save_notes_draft()
    assert controller.store.get_notes(waiting.id) is None
    assert controller.store.queued_generation(waiting.id) is not None


def test_updating_materials_while_generating_notifies_user(meeting, monkeypatch):
    page, controller, _history, record = meeting
    monkeypatch.setattr(controller._generator, "generate", lambda _request: None)
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    page._generate()
    assert controller.generating_for == record.id
    page._participants_edit.setText("张三、李四")
    page._save_participants()
    assert "本次生成仍使用开始时的资料" in page._status_label.text()


def test_finishing_generation_keeps_text_still_in_the_editor(meeting):
    page, controller, _history, record = meeting
    page._toggle_edit()
    page._notes_edit.setPlainText("生成结束前的草稿")
    page._on_generation_finished(record.id)
    assert controller.store.get_notes(record.id).markdown == "生成结束前的草稿"
    assert page._editing_notes is False


def test_cancel_button_still_stops_the_running_job(meeting, monkeypatch):
    page, controller, _history, record = meeting
    monkeypatch.setattr(controller._generator, "generate", lambda _request: None)
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    page._generate()
    assert controller.generating_for == record.id
    assert page._cancel_btn.text() == "取消"
    page._cancel_btn.click()
    assert controller.generating_for == ""
    assert controller.store.queued_generation(record.id) is None


def test_queued_job_starting_updates_the_list(meeting, monkeypatch):
    page, controller, history, record = meeting
    waiting = _ended_without_notes(controller, history, "排在后面")
    seen = []
    monkeypatch.setattr(controller._generator, "generate", seen.append)
    monkeypatch.setattr(page, "_confirm_regenerate", lambda: True)
    page._generate()
    assert controller.generate(waiting.id)
    assert "纪要排队中" in _row_text(page, waiting.id)
    controller._on_generation_error("HTTP 401")
    assert controller.generating_for == waiting.id
    assert "纪要生成中" in _row_text(page, waiting.id)
    assert "纪要生成失败" in _row_text(page, record.id)


def test_failed_automatic_job_shows_the_reason_and_generate_retries_it(meeting, config, monkeypatch):
    from sayink.meeting_store import QUEUE_PRIORITY_AUTO

    page, controller, history, _record = meeting
    config.set("meeting.auto_generate", True)
    failed = _ended_without_notes(controller, history, "自动失败")
    controller.store.enqueue_generation(failed.id, "general", priority=QUEUE_PRIORITY_AUTO)
    controller.store.fail_generation(failed.id, "HTTP 401：密钥无效")
    controller.store.flush()
    page.show_meeting(failed.id)
    assert "自动生成失败" in page._notes_state.text() and "密钥无效" in page._notes_state.text()
    assert "纪要生成失败" in _row_text(page, failed.id)
    assert page._generate_btn.isEnabled() and page._generate_btn.text() == "生成纪要"
    assert page._cancel_btn.isHidden()
    seen = []
    monkeypatch.setattr(controller._generator, "generate", seen.append)
    page._generate()
    assert len(seen) == 1 and controller.generating_for == failed.id
    job = controller.store.queued_generation(failed.id)
    assert job is not None and not job.automatic and not job.failed


def test_automatic_retry_wait_says_why_and_offers_to_retry_now(meeting, config, monkeypatch):
    from sayink.meeting_store import QUEUE_PRIORITY_AUTO, now_ms

    page, controller, history, _record = meeting
    config.set("meeting.auto_generate", True)
    waiting = _ended_without_notes(controller, history, "稍后重试")
    controller.store.enqueue_generation(waiting.id, "general", priority=QUEUE_PRIORITY_AUTO)
    controller.store.reschedule_generation(waiting.id, attempts=1, not_before=now_ms() + 60_000,
                                           last_error="连接超时")
    controller.store.flush()
    page.show_meeting(waiting.id)
    assert "连接超时" in page._notes_state.text() and "自动重试" in page._notes_state.text()
    assert page._generate_btn.isEnabled() and page._generate_btn.text() == "立即重试"
    assert not page._cancel_btn.isHidden()
    seen = []
    monkeypatch.setattr(controller._generator, "generate", seen.append)
    page._generate()
    assert len(seen) == 1 and controller.generating_for == waiting.id


def test_switching_meeting_saves_draft_to_its_original_record(meeting):
    page, controller, _history, record = meeting
    other = controller.store.create_meeting(title="另一场")
    controller.store.end_meeting(other.id)
    controller.store.flush()
    page._toggle_edit()
    page._notes_edit.setPlainText("属于第一场的修改")
    page.refresh()
    other_item = next(page._list.item(i) for i in range(page._list.count())
                      if page._list.item(i).data(Qt.ItemDataRole.UserRole) == other.id)
    page._list.setCurrentItem(other_item)
    assert controller.store.get_notes(record.id).markdown == "属于第一场的修改"
    assert controller.store.get_notes(other.id) is None
    assert page.current_meeting_id == other.id


def test_save_failure_preserves_draft_and_meeting_selection(meeting, monkeypatch):
    page, controller, _history, record = meeting
    other = controller.store.create_meeting(title="另一场")
    controller.store.end_meeting(other.id)
    controller.store.flush()
    page.refresh()
    page._toggle_edit()
    page._notes_edit.setPlainText("必须保留的草稿")
    monkeypatch.setattr(controller, "save_user_markdown", lambda *_args: False)
    other_item = next(page._list.item(i) for i in range(page._list.count())
                      if page._list.item(i).data(Qt.ItemDataRole.UserRole) == other.id)
    page._list.setCurrentItem(other_item)
    assert page.current_meeting_id == record.id
    assert page._editing_notes
    assert page._notes_edit.toPlainText() == "必须保留的草稿"
    assert "尚未保存" in page._status_label.text()


def test_single_segment_correction_keeps_other_rows_and_marks_minutes(meeting):
    page, controller, history, record = meeting
    history.enqueue(SegmentRecord(record.id, 7, record.started_at, raw_text="转写隔离", trigger_mode="hotkey", speaker_id=2))
    history.flush()
    controller.rename_speaker(record.id, 1, "小林")
    assert controller.correct_segment_speaker(record.id, 7, 1)
    segments = controller.store.get_segments(record.id)
    assert [(s.seq, s.speaker_id) for s in segments] == [(2, 1), (7, 1), (9, 2)]
    assert controller.store.get_notes(record.id).transcript_changed
    assert controller.speaker_names(record.id) == {1: "小林"}
    dictation = [s for s in history.get_session_segments(record.id) if s.trigger_mode == "hotkey"]
    assert dictation[0].speaker_id == 2
    page._render_detail()
    assert "需核对" in page._notes_state.text()
    page._correct_speaker_btn.click()
    assert "segment:7" in page._transcript_view.toHtml()
    assert "segment:1\"" not in page._transcript_view.toHtml()


def test_correction_is_refused_during_live_recording_or_generation(meeting):
    _page, controller, history, record = meeting
    controller._generating_for = record.id
    assert not controller.correct_segment_speaker(record.id, 7, 1)
    controller._generating_for = ""
    live = controller.store.create_meeting()
    history.enqueue(SegmentRecord(live.id, 0, live.started_at, raw_text="仍在录制", trigger_mode="meeting", speaker_id=2))
    controller.store.flush()
    assert not controller.correct_segment_speaker(live.id, 0, 1)


def test_text_correction_preserves_source_and_only_updates_target_segment(meeting):
    page, controller, history, record = meeting
    history.enqueue(SegmentRecord(record.id, 7, record.started_at, raw_text="普通转写", trigger_mode="hotkey"))
    history.flush()
    before = controller.store.get_segments(record.id)
    notes = controller.store.get_notes(record.id)
    assert controller.save_segment_text(record.id, 7, "  周三开始验证，预算 5000 元。  ")
    after = controller.store.get_segments(record.id)
    assert after[0] == before[0] and after[2] == before[2]
    assert after[1].raw_text == before[1].raw_text
    assert after[1].speaker_id == before[1].speaker_id and after[1].captured_at == before[1].captured_at
    assert after[1].corrected_text == "周三开始验证，预算 5000 元。"
    assert controller.store.get_notes(record.id).markdown == notes.markdown
    assert controller.store.get_notes(record.id).transcript_changed
    assert not next(s for s in history.get_session_segments(record.id) if s.trigger_mode == "hotkey").corrected_text
    page._render_detail()
    assert "已编辑" in page._transcript_view.toPlainText()
    assert "建议重新生成" in page._notes_state.text()
    assert controller.store.search_meetings("预算 5000")[0].id == record.id
    assert not controller.store.search_meetings("下周开始验证")


def _transcript_link(view, href):
    from PyQt6.QtGui import QTextCursor

    block = view.document().begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.charFormat().anchorHref() == href:
                cursor = QTextCursor(view.document())
                cursor.setPosition(fragment.position())
                cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.MoveMode.KeepAnchor)
                return cursor
            it += 1
        block = block.next()
    raise AssertionError(f"Missing transcript link: {href}")


def test_paragraph_actions_reveal_on_hover_without_moving_text_or_selection(meeting):
    page, _controller, _history, _record = meeting
    page.resize(1040, 720)
    page.show()
    page._switch_tab(1)
    QApplication.processEvents()
    view = page._transcript_view
    idle_color = QColor(tok.TEXT_DIM).name()
    active_color = QColor(tok.ACCENT_TEXT).name()
    action = _transcript_link(view, "edit-segment:7")
    assert action.charFormat().foreground().color().name() == idle_color
    selection = view.document().find("下周开始验证")
    view.setTextCursor(selection)
    before = view.cursorRect(selection)
    scroll = view.verticalScrollBar().value()
    # Deliver through the viewport: the offscreen plugin may ignore OS cursor moves.
    QApplication.sendEvent(view.viewport(), QMouseEvent(
        QEvent.Type.MouseMove, QPointF(before.center()), Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
    ))
    assert _transcript_link(view, "edit-segment:7").charFormat().foreground().color().name() == active_color
    assert _transcript_link(view, "edit-segment:2").charFormat().foreground().color().name() == idle_color
    assert view.textCursor().selectedText() == "下周开始验证"
    assert view.cursorRect(selection) == before and view.verticalScrollBar().value() == scroll
    QApplication.sendEvent(view, QEvent(QEvent.Type.Leave))
    assert _transcript_link(view, "edit-segment:7").charFormat().foreground().color().name() == idle_color
    page._correct_speaker_btn.click()
    assert _transcript_link(view, "segment:7").charFormat().foreground().color().name() == active_color


def test_keyboard_can_reveal_and_activate_paragraph_edit(meeting, monkeypatch):
    page, _controller, _history, _record = meeting
    page.show()
    page._switch_tab(1)
    QApplication.processEvents()
    view = page._transcript_view
    assert view.tabChangesFocus() is True
    opened = []
    monkeypatch.setattr(page, "_prompt_segment_text", opened.append)
    view.setFocus(Qt.FocusReason.TabFocusReason)
    for _ in range(10):
        if view._primary_block_action_href(view.textCursor().block()) == "edit-segment:7":
            break
        QTest.keyClick(view, Qt.Key.Key_Down)
    assert view._primary_block_action_href(view.textCursor().block()) == "edit-segment:7"
    assert _transcript_link(view, "edit-segment:7").charFormat().foreground().color().alpha() == 255
    QTest.keyClick(view, Qt.Key.Key_Return)
    assert opened == [7]


def test_combined_modifications_have_one_badge_and_details_can_restore_original(meeting, monkeypatch):
    page, controller, _history, record = meeting
    page._rename_speaker(1, "小林")
    assert controller.correct_segment_speaker(record.id, 7, 1)
    assert controller.save_segment_text(record.id, 7, "周三验证")
    page._render_detail()
    plain = page._transcript_view.toPlainText()
    assert plain.count("已编辑") == 1
    assert "手动命名" not in plain and "归属已更正" not in plain
    assert "details-segment:7" not in page._transcript_view.toHtml()

    def restore(dialog):
        assert dialog.windowTitle() == "修改详情"
        assert "此姓名由你设置" in dialog.details_label.text()
        assert "已手动更正，仅作用于本段" in dialog.details_label.text()
        assert dialog.original_btn.isChecked()
        assert dialog.original_view.toPlainText() == "下周开始验证"
        dialog.restore_btn.click()
        dialog.save_btn.click()
        return dialog.result()

    monkeypatch.setattr(_SegmentTextDialog, "exec", restore)
    page._on_transcript_link(QUrl("edited-segment:7"))
    restored = controller.store.get_segments(record.id)[1]
    assert restored.corrected_text == "" and restored.speaker_id == 1 and restored.speaker_locked
    assert "已编辑" not in page._transcript_view.toPlainText()
    assert "details-segment:7" in page._transcript_view.toHtml()


def test_modification_details_remain_read_only_during_generation(meeting, monkeypatch):
    page, controller, _history, record = meeting
    assert controller.save_segment_text(record.id, 7, "周三验证")
    controller._generating_for = record.id
    page._render_detail()
    shown = []

    def inspect(dialog):
        shown.append(dialog.windowTitle())
        assert dialog.editor.isReadOnly()
        assert dialog.restore_btn.isHidden() and dialog.save_btn.isHidden()
        assert not dialog.save_btn.isEnabled()
        assert dialog.original_btn.isChecked()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(_SegmentTextDialog, "exec", inspect)
    page._on_transcript_link(QUrl("edited-segment:7"))
    assert shown == ["修改详情"]
    controller._generating_for = ""


def test_success_feedback_expires_but_cannot_hide_a_later_error(meeting):
    page, _controller, _history, _record = meeting
    page.show()
    page._rename_speaker(1, "小林")
    assert page._status_timer.isActive()
    expired = QSignalSpy(page._status_timer.timeout)
    page._status_timer.start(1)
    assert len(expired) > 0 or expired.wait(5000)
    assert page._status_label.isHidden()
    page._rename_speaker(1, "小周")
    page._set_status("尚未保存，请重试")
    assert not page._status_timer.isActive()
    assert not page._status_label.isHidden()
    assert "尚未保存" in page._status_label.text()


@pytest.mark.parametrize("template_id", ["general", "refine"])
def test_text_correction_flows_into_generation_copy_and_both_exports(meeting, monkeypatch, template_id):
    page, controller, _history, record = meeting
    corrected = "周三开始验证，预算 5000 元。"
    assert controller.save_segment_text(record.id, 7, corrected)
    copied = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)
    page._copy_transcript()
    assert corrected in copied[0] and "下周开始验证" not in copied[0]
    assert corrected in controller.export_transcript_markdown(record.id)
    assert corrected in controller.export_markdown(record.id)
    seen = []
    monkeypatch.setattr(controller._generator, "generate", seen.append)
    assert controller.generate(record.id, template_id=template_id)
    assert seen[0].lines[1].text == corrected and seen[0].lines[1].offset_ms == 7000


def test_text_restore_preserves_original_and_marks_previous_notes_for_review(meeting):
    page, controller, _history, record = meeting
    controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="新版纪要")
    controller.store.flush()
    assert controller.save_segment_text(record.id, 7, "周三验证")
    assert controller.store.get_notes(record.id).previous_transcript_changed
    assert controller.save_segment_text(record.id, 7, None)
    restored = controller.store.get_segments(record.id)[1]
    assert restored.raw_text == "下周开始验证" and restored.corrected_text == ""
    assert "下周开始验证" in controller.transcript_text(record.id)
    controller.restore_previous_notes(record.id)
    assert controller.store.get_notes(record.id).transcript_changed
    page._render_detail()
    assert "已编辑" not in page._transcript_view.toPlainText()


def test_text_corrections_override_polished_and_raw_sources_until_restored(meeting):
    from sayink.minutes_prompts import transcript_lines

    _page, controller, history, record = meeting
    history.enqueue(SegmentRecord(record.id, 20, record.started_at, raw_text="识别原文",
                                  polished_text="原有润色文字", trigger_mode="meeting"))
    history.flush()
    assert controller.save_segment_text(record.id, 20, "人工核对的文字")
    segments = controller.store.get_segments(record.id)
    for prefer_polished in (True, False):
        assert transcript_lines(segments, record.started_at, prefer_polished=prefer_polished)[-1].text == "人工核对的文字"
    assert controller.save_segment_text(record.id, 20, None)
    restored = controller.store.get_segments(record.id)
    assert transcript_lines(restored, record.started_at)[-1].text == "原有润色文字"
    assert transcript_lines(restored, record.started_at, prefer_polished=False)[-1].text == "识别原文"


def test_blank_or_unchanged_text_never_marks_notes_and_failed_write_is_detected(meeting, monkeypatch):
    _page, controller, _history, record = meeting
    assert not controller.save_segment_text(record.id, 7, " \n ")
    assert controller.save_segment_text(record.id, 7, "下周开始验证")
    assert not controller.store.get_notes(record.id).transcript_changed
    monkeypatch.setattr(controller.store, "set_segment_text", lambda *_args: None)
    assert not controller.save_segment_text(record.id, 7, "没有写入")
    assert not controller.store.get_segments(record.id)[1].corrected_text


def test_text_edit_rejected_for_live_generation_missing_or_deleted_segment(meeting):
    page, controller, history, record = meeting
    controller._generating_for = record.id
    page._render_detail()
    assert "edit-segment:" not in page._transcript_view.toHtml()
    assert not controller.save_segment_text(record.id, 7, "改动")
    controller._generating_for = ""
    assert not controller.save_segment_text(record.id, 999, "改动")
    assert not controller.save_segment_text("missing", 7, "改动")
    live = controller.store.create_meeting()
    history.enqueue(SegmentRecord(live.id, 0, live.started_at, raw_text="进行中", trigger_mode="meeting"))
    history.flush()
    assert not controller.save_segment_text(live.id, 0, "改动")
    assert controller.store.get_segments(live.id)[0].corrected_text == ""
    assert controller.store.get_segments(live.id)[0].raw_text == "进行中"
    controller.delete_meeting(record.id)
    assert not controller.save_segment_text(record.id, 7, "改动")


def test_text_link_edits_sparse_sequence_and_keeps_multiline_plain_text(meeting, monkeypatch):
    page, controller, history, record = meeting
    history.enqueue(SegmentRecord(record.id, 5, record.started_at, raw_text="", trigger_mode="meeting"))
    history.flush()
    page._render_detail()
    assert "edit-segment:7" in page._transcript_view.toHtml()
    assert "edit-segment:5" not in page._transcript_view.toHtml()

    def edit(dialog):
        dialog.editor.setPlainText("预算 <5000> 元\n下周三验证")
        dialog.save_btn.click()
        return dialog.result()

    monkeypatch.setattr(_SegmentTextDialog, "exec", edit)
    page._on_transcript_link(QUrl("edit-segment:7"))
    assert controller.store.get_segments(record.id)[2].corrected_text == "预算 <5000> 元\n下周三验证"
    rendered = page._transcript_view.toPlainText()
    assert rendered.index("预算 <5000> 元") < rendered.index("下周三验证")
    assert "已保存这一段" in page._status_label.text()


def test_text_dialog_preserves_failed_draft_then_retries_and_can_restore(meeting):
    page, controller, _history, record = meeting
    segment = controller.store.get_segments(record.id)[1]
    attempts = []

    def save(text):
        attempts.append(text)
        return len(attempts) > 1

    dialog = _SegmentTextDialog(segment, position="0:07", speaker="说话人2", save_text=save, parent=page)
    try:
        dialog.show()
        assert not dialog.save_btn.isEnabled() and not dialog.restore_btn.isEnabled()
        dialog.editor.setPlainText(" \n ")
        assert not dialog.save_btn.isEnabled()
        dialog.editor.setPlainText("应当保留的修改")
        dialog.original_btn.click()
        assert dialog.original_view.isVisibleTo(dialog)
        assert dialog.original_view.toPlainText() == segment.raw_text
        dialog.save_btn.click()
        assert dialog.isVisible() and dialog.error.isVisibleTo(dialog)
        assert dialog.editor.toPlainText() == "应当保留的修改"
        dialog.save_btn.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert attempts == ["应当保留的修改", "应当保留的修改"]
    finally:
        dialog.deleteLater()
    assert controller.save_segment_text(record.id, 7, "修改后的文字")
    segment = controller.store.get_segments(record.id)[1]
    dialog = _SegmentTextDialog(segment, position="0:07", speaker="说话人2",
                                save_text=lambda text: controller.save_segment_text(record.id, 7, text), parent=page)
    try:
        dialog.restore_btn.click()
        assert dialog.editor.toPlainText() == segment.raw_text and dialog.corrected_text is None
        dialog.save_btn.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert not controller.store.get_segments(record.id)[1].corrected_text
    finally:
        dialog.deleteLater()


def test_correction_link_applies_only_the_selected_segment(meeting, monkeypatch):
    page, controller, _history, record = meeting

    def choose(dialog):
        dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.findData(1))
        dialog.save_btn.click()
        return dialog.result()

    monkeypatch.setattr("sayink.ui.meeting_page._SegmentSpeakerDialog.exec", choose)
    page._tab_transcript.click()
    page._correct_speaker_btn.click()
    page._on_transcript_link(QUrl("segment:7"))
    assert [(s.seq, s.speaker_id) for s in controller.store.get_segments(record.id)] == [(2, 1), (7, 1), (9, 2)]
    assert "已将这一段改为说话人1" in page._status_label.text()
    assert "需核对" in page._notes_state.text()


def test_controller_detects_failed_draft_write(meeting, monkeypatch):
    page, controller, _history, record = meeting
    original = controller.store.get_notes(record.id).markdown
    monkeypatch.setattr(controller.store, "save_user_markdown", lambda *_args: None)
    page._toggle_edit()
    page._notes_edit.setPlainText("未能写入的草稿")
    page._toggle_edit()
    assert page._editing_notes
    assert page._notes_edit.toPlainText() == "未能写入的草稿"
    assert controller.store.get_notes(record.id).markdown == original


def test_stale_status_survives_regeneration_and_version_restore(meeting):
    _page, controller, _history, record = meeting
    assert controller.correct_segment_speaker(record.id, 7, 1)
    controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="新纪要")
    controller.store.flush()
    notes = controller.store.get_notes(record.id)
    assert not notes.transcript_changed and notes.previous_transcript_changed
    controller.restore_previous_notes(record.id)
    assert controller.store.get_notes(record.id).transcript_changed
    controller.restore_previous_notes(record.id)
    assert not controller.store.get_notes(record.id).transcript_changed


def test_note_review_flags_upgrade_an_existing_database_without_changing_text(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE meeting_notes (
            meeting_id TEXT PRIMARY KEY, template_id TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '', json_payload TEXT NOT NULL DEFAULT '',
            markdown TEXT NOT NULL DEFAULT '', previous_markdown TEXT NOT NULL DEFAULT '',
            user_edited INTEGER NOT NULL DEFAULT 0, generated_at INTEGER NOT NULL DEFAULT 0,
            duration_ms INTEGER NOT NULL DEFAULT 0, chunked INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("INSERT INTO meeting_notes (meeting_id, markdown, previous_markdown) VALUES (?, ?, ?)",
                     ("legacy", "保留当前纪要", "保留上一版"))
    history = HistoryStore(db_path=path)
    try:
        notes = MeetingStore(history).get_notes("legacy")
        assert notes.markdown == "保留当前纪要" and notes.previous_markdown == "保留上一版"
        assert not notes.transcript_changed and not notes.previous_transcript_changed
    finally:
        history.close(timeout=2)


def test_citation_return_restores_position_and_refresh_keeps_reading(meeting):
    page, controller, _history, record = meeting
    text = "\n\n".join(f"## 议题 {index}\n" + "这是一段需要核对的讨论内容。" * 12 for index in range(30))
    controller.store.save_user_markdown(record.id, text)
    controller.store.flush()
    page._render_detail()
    page.resize(960, 640)
    page.show()
    for _ in range(6):
        QApplication.processEvents()
    bar = page._notes_view.verticalScrollBar()
    assert bar.maximum() > 500
    bar.setValue(420)
    page._on_notes_link(QUrl("ts:7"))
    assert page._return_notes_btn.isVisibleTo(page)
    assert page._transcript_highlight == 1
    page._return_notes_btn.click()
    for _ in range(4):
        QApplication.processEvents()
    assert bar.value() == 420
    page.refresh()
    QApplication.processEvents()
    assert bar.value() == 420


@pytest.mark.parametrize("content", ["minutes", "refine", "transcript", "preview"])
def test_meeting_text_reflows_into_space_freed_by_splitter(meeting, content):
    page, controller, history, record = meeting
    paragraph = "右侧正文应根据面板宽度重新换行，拖动分隔条后应利用扩展后的空间。" * 40
    if content == "transcript":
        history.enqueue(SegmentRecord(record.id, 20, record.started_at + 20_000,
                                      raw_text=paragraph, speaker_id=1, trigger_mode="meeting"))
        history.flush()
    else:
        controller.store.save_notes(record.id, template_id="refine" if content == "refine" else "general",
                                    model="m", json_payload="", markdown="## 摘要\n\n" + paragraph)
        controller.store.flush()
    page._render_detail()
    page.resize(1800, 750)
    page.show()
    if content == "transcript":
        page._tab_transcript.click()
    elif content == "preview":
        controller._generating_for = record.id
        controller.generation_preview_text = "生成预览 · 尚未保存\n\n" + paragraph
        controller.generation_preview.emit(record.id, controller.generation_preview_text)
    reader = page._transcript_view if content == "transcript" else page._notes_view
    saved = controller.store.get_notes(record.id)
    text = reader.toPlainText()
    page._splitter.setSizes([700, 1100])
    for _ in range(4):
        QApplication.processEvents()
    cursor = reader.document().find("右侧正文应根据面板宽度重新换行")
    assert not cursor.isNull()
    reader.setTextCursor(cursor)
    selected = cursor.selectedText()
    block = cursor.block()
    narrow_width, narrow_lines = reader.viewport().width(), block.layout().lineCount()

    page._splitter.setSizes([260, 1540])
    for _ in range(4):
        QApplication.processEvents()

    assert reader.viewport().width() > narrow_width + 300
    assert block.layout().lineCount() < narrow_lines
    assert reader.document().rootFrame().frameFormat().rightMargin() <= 8
    assert reader.horizontalScrollBar().maximum() == 0
    assert reader.toPlainText() == text and reader.textCursor().selectedText() == selected
    assert controller.store.get_notes(record.id) == saved
    page._splitter.setSizes([700, 1100])
    for _ in range(4):
        QApplication.processEvents()
    assert block.layout().lineCount() == narrow_lines


def _shares_one_line(widgets) -> bool:
    tops = [widget.geometry().top() for widget in widgets]
    bottoms = [widget.geometry().bottom() for widget in widgets]
    return min(bottoms) > max(tops)


def test_template_and_action_clusters_wrap_as_whole_rows():
    bar = PairedToolBar(spacing=8)
    left = []
    right = []
    for text in ("模板", "原文精整", "管理模板"):
        button = QPushButton(text)
        button.setMinimumWidth(120)
        bar.add_left(button)
        left.append(button)
    for text in ("重新整理", "编辑正文", "复制精整正文"):
        button = QPushButton(text)
        button.setMinimumWidth(120)
        bar.add_right(button)
        right.append(button)
    cancel = QPushButton("取消")
    cancel.setMinimumWidth(72)
    cancel.hide()
    bar.add_right(cancel)
    bar.resize(420, 160)
    bar.show()
    QApplication.processEvents()
    assert len({button.geometry().y() for button in left}) == 1
    assert len({button.geometry().y() for button in right}) == 1
    # Actions stay on the first row; the leading cluster drops intact.
    assert left[0].geometry().y() > right[0].geometry().y()
    assert right[0].geometry().x() < right[1].geometry().x() < right[2].geometry().x()
    bar.resize(980, 80)
    QApplication.processEvents()
    assert right[0].geometry().y() == left[0].geometry().y()
    assert right[0].geometry().x() > left[-1].geometry().right()
    cancel.show()
    QApplication.processEvents()
    assert cancel.geometry().y() == right[0].geometry().y()
    assert cancel.geometry().x() > right[2].geometry().right()
    bar.deleteLater()


def test_notes_tab_shares_one_line_with_transcript_and_export(meeting):
    page, *_rest = meeting
    page.resize(1100, 720)
    page.show()
    QApplication.processEvents()
    assert page._tab_notes.geometry().y() == page._tab_transcript.geometry().y()
    assert page._tab_notes.height() == page._tab_transcript.height()
    assert page._tab_bar.height() == page._export_btn.height()
    assert page._tab_bar.geometry().y() == page._export_btn.geometry().y()
    css = page._tab_bar.styleSheet()
    assert SECONDARY_CONTAINER in css
    assert "font-weight: 700" not in css
    QApplication.processEvents()
    bar = page._notes_bar
    actions = (page._generate_btn, page._edit_btn, page._copy_btn)
    assert _shares_one_line(actions)
    assert page._copy_btn.geometry().bottom() <= bar.height()
    assert _shares_one_line((page._template_label, page._template_combo, page._manage_templates_btn))
    assert page._generate_btn.geometry().x() < page._edit_btn.geometry().x() < page._copy_btn.geometry().x()


def _top(widget, origin) -> int:
    return widget.mapTo(origin, QPoint(0, 0)).y()


def _right(widget, origin) -> int:
    return widget.mapTo(origin, QPoint(0, 0)).x() + widget.width()


def test_switching_meeting_tabs_keeps_the_action_row_still(meeting):
    """纪要 and 文字稿 must share the gap under the tabs and the button baseline."""
    page, *_rest = meeting
    page.show()

    def gaps():
        for _ in range(4):
            QApplication.processEvents()
        page._tab_notes.click()
        for _ in range(4):
            QApplication.processEvents()
        tab_bottom = _top(page._tab_bar, page) + page._tab_bar.height()
        notes_top = _top(page._copy_btn, page)
        notes_right = _right(page._copy_btn, page)
        page._tab_transcript.click()
        for _ in range(4):
            QApplication.processEvents()
        transcript_top = _top(page._transcript_copy_btn, page)
        return (
            notes_top - tab_bottom,
            transcript_top - tab_bottom,
            notes_top,
            transcript_top,
            notes_right,
            _right(page._transcript_copy_btn, page),
            page._copy_btn.height(),
            page._transcript_copy_btn.height(),
            page._template_combo.height(),
        )

    for width in (1560, 1100, 960, 880):
        page.resize(width, 700)
        notes_gap, transcript_gap, notes_top, transcript_top, notes_right, transcript_right, notes_h, transcript_h, combo_h = gaps()
        assert notes_gap == transcript_gap, (width, notes_gap, transcript_gap)
        assert notes_top == transcript_top, (width, notes_top, transcript_top)
        assert notes_right == transcript_right
        assert notes_h == transcript_h == combo_h
        assert notes_gap > 0


def test_only_empty_decision_sections_are_compacted_for_display():
    markdown = "## 摘要\n记录。\n\n## 决策\n\n本场未识别到\n\n## 待办\n\n本场未识别到\n\n## 遗留问题\n需要评审。\n"
    shown = notes_for_display(markdown, "会议")
    assert "## 决策" not in shown and "## 待办" not in shown
    assert "决策 / 待办：暂未提取到明确内容" in shown
    assert "需要评审。" in shown


def test_empty_filler_sections_are_collapsed_instead_of_saying_unrecognized():
    markdown = (
        "## 摘要\n小林负责整理清单。\n\n"
        "## 议题要点\n\n本场未识别到\n\n"
        "## 遗留问题\n\n本场未识别到\n\n"
        "## 章节\n\n本场未识别到\n\n"
        "## 发言人摘要\n\n本场未识别到\n"
    )
    shown = notes_for_display(markdown, "会议")
    assert "本场未识别到" not in shown
    assert "小林负责整理清单。" in shown
    assert "议题要点 / 遗留问题 / 章节 / 发言人摘要：暂未提取到明确内容" in shown


def _begin_live(page, controller):
    options = MeetingOptions(title="进行中改字")
    return controller.begin(
        options, resolve_capabilities(page._config, options, dictation_model_id="funasr-nano"),
    )


def _link_characters(view, href: str):
    link = _transcript_link(view, href)
    start, end = link.selectionStart(), link.selectionEnd()
    chars = []
    for offset in range(end - start):
        probe = QTextCursor(view.document())
        probe.setPosition(start + offset)
        probe.setPosition(start + offset + 1, QTextCursor.MoveMode.KeepAnchor)
        color = probe.charFormat().foreground().color()
        chars.append((probe.selectedText(), probe.charFormat().anchorHref(), color.name()))
    return chars


def test_live_edit_link_stays_hidden_after_the_transcript_is_redrawn(meeting):
    page, controller, history, _record = meeting
    live = _begin_live(page, controller)
    history.enqueue(SegmentRecord(
        live.id, 3, live.started_at, raw_text="我想会啊啊。去", trigger_mode="meeting", speaker_id=0,
    ))
    history.flush()
    page.resize(1040, 720)
    page.show()
    page._render_live()
    QApplication.processEvents()
    view = page._live_transcript
    link = _transcript_link(view, "live-edit:3")
    caret = view.textCursor()
    caret.setPosition(link.selectionStart() + 1)
    view.setTextCursor(caret)
    view.setFocus(Qt.FocusReason.MouseFocusReason)

    def finish_dialog():
        dialog = page.findChild(_SegmentTextDialog)
        if dialog is None:
            QTimer.singleShot(0, finish_dialog)
            return
        dialog.editor.setPlainText("我想会啊啊。去改")
        dialog.save_btn.click()

    QTimer.singleShot(0, finish_dialog)
    page._on_live_transcript_link(QUrl("live-edit:3"))
    QApplication.processEvents()
    QApplication.sendEvent(view, QEvent(QEvent.Type.Leave))
    QApplication.processEvents()
    muted = _link_characters(view, "live-edit:3")
    idle_color = QColor(tok.TEXT_DIM).name()
    assert "去改" in view.toPlainText()
    assert muted and all(color == idle_color for _text, _href, color in muted), muted
    assert not view.textCursor().charFormat().anchorHref().startswith("live-edit")


def test_live_and_paused_meetings_save_stored_segment_text(meeting):
    page, controller, history, _record = meeting
    live = _begin_live(page, controller)
    captured = live.started_at + 3000
    history.enqueue(SegmentRecord(
        live.id, 3, captured, raw_text="原文还在", trigger_mode="meeting",
        speaker_id=2, captured_at=captured,
    ))
    history.flush()
    page.show()
    page._render_live()
    assert controller.save_segment_text(live.id, 3, "改成这句")
    saved = controller.store.get_segments(live.id)[0]
    assert saved.corrected_text == "改成这句"
    assert saved.raw_text == "原文还在"
    assert saved.speaker_id == 2
    assert saved.captured_at == captured
    page._render_live()
    html = page._live_transcript.toHtml()
    assert "live-edit:3" in html
    assert "live-edit:" not in html.replace("live-edit:3", "")
    assert "live-edit:" in page._live_transcript._CONTEXT_LINKS
    history.enqueue(SegmentRecord(
        live.id, 4, captured + 1000, raw_text="后到的新段落", trigger_mode="meeting", speaker_id=1,
    ))
    history.flush()
    kept = next(segment for segment in controller.store.get_segments(live.id) if segment.seq == 3)
    assert kept.corrected_text == "改成这句"
    assert kept.raw_text == "原文还在"
    controller.pause("你已暂停采集")
    assert controller.save_segment_text(live.id, 3, "暂停时再改")
    assert controller.state is MeetingState.PAUSED
    assert controller.paused_detail == "你已暂停采集"
    paused = next(segment for segment in controller.store.get_segments(live.id) if segment.seq == 3)
    assert paused.corrected_text == "暂停时再改"
    assert paused.raw_text == "原文还在"
    assert paused.speaker_id == 2
    assert paused.captured_at == captured


def test_draining_or_generation_does_not_change_segment_text(meeting):
    page, controller, history, _record = meeting
    live = _begin_live(page, controller)
    history.enqueue(SegmentRecord(
        live.id, 3, live.started_at, raw_text="保持原文", trigger_mode="meeting", speaker_id=1,
    ))
    history.flush()
    controller._generating_for = live.id
    assert not controller.save_segment_text(live.id, 3, "生成中")
    assert controller.store.get_segments(live.id)[0].corrected_text == ""
    assert controller.store.get_segments(live.id)[0].raw_text == "保持原文"
    controller._generating_for = ""
    controller._pending_segments = lambda: 1
    controller.request_end()
    assert controller.state is MeetingState.DRAINING
    assert not controller.save_segment_text(live.id, 3, "收尾中")
    assert controller.store.get_segments(live.id)[0].corrected_text == ""
    assert controller.store.get_segments(live.id)[0].raw_text == "保持原文"


def test_ended_meeting_without_notes_can_be_edited_without_waiting_for_generation(meeting):
    page, controller, history, _record = meeting
    bare = controller.store.create_meeting(title="还没有纪要")
    controller.store.end_meeting(bare.id, ended_at=bare.started_at + 4000)
    history.enqueue(SegmentRecord(
        bare.id, 1, bare.started_at, raw_text="先改字", trigger_mode="meeting", speaker_id=1,
    ))
    history.flush()
    page.show_meeting(bare.id)
    page._tab_transcript.click()
    hint = page._content_hint.text()
    assert "生成完成" not in hint
    assert "编辑" in hint
    assert controller.save_segment_text(bare.id, 1, "已经改过")
    assert controller.store.get_segments(bare.id)[0].corrected_text == "已经改过"
    assert controller.store.get_segments(bare.id)[0].raw_text == "先改字"
    assert "通过方案" in notes_for_display("## 决策\n通过方案。\n", "会议")


def test_live_controls_put_pause_and_end_ahead_of_marking(meeting):
    from sayink.ui import design_tokens as tok
    from sayink.ui import settings_styles as ss

    page, controller, _history, _record = meeting
    options = MeetingOptions()
    caps = resolve_capabilities(page._config, options, dictation_model_id="funasr-nano")
    controller.begin(options, caps)
    page.resize(910, 472)
    page.show()
    QApplication.processEvents()
    assert page._pause_btn.styleSheet() == ss.BTN_GHOST_SM
    assert page._mark_btn.styleSheet() == ss.BTN_ACCENT_SM
    assert page._end_btn.styleSheet() == ss.BTN_DANGER_SOLID_SM
    assert tok.STATE_RECORD in page._live_clock.styleSheet()
    assert page._pause_btn.mapTo(page, QPoint(0, 0)).y() < page._mark_btn.mapTo(page, QPoint(0, 0)).y()
    assert page._end_btn.mapTo(page, page._end_btn.rect().bottomRight()).y() < page.height()
    controller.pause("先停一下")
    assert tok.TEXT_DIM in page._live_clock.styleSheet()
    assert page._resume_btn.isVisible()
    assert page._resume_btn.styleSheet() == ss.BTN_ACCENT_SM


def test_renaming_a_long_transcript_does_not_rebuild_the_document(meeting, monkeypatch):
    import time

    page, _controller, history, record = meeting
    for index in range(1000):
        history.enqueue(SegmentRecord(
            record.id, 100 + index, record.started_at + index * 1000,
            raw_text=f"第{index}段，这里是一句用于计时的示例发言内容。",
            speaker_id=1 + index % 3, trigger_mode="meeting",
            captured_at=record.started_at + index * 1000,
        ))
    assert history.flush()
    page.resize(1100, 720)
    page.show()
    page.show_meeting(record.id)
    page._switch_tab(1)
    page._render_detail()
    QApplication.processEvents()
    calls = []
    original = page._transcript_view.setHtml

    def track(text):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(page._transcript_view, "setHtml", track)
    started = time.perf_counter()
    page._rename_speaker(1, "小林")
    elapsed = time.perf_counter() - started
    assert calls == []
    assert elapsed < 1.0, elapsed
    assert "小林" in page._transcript_view.toPlainText()


def _second_meeting(controller, page, title="周会"):
    other = controller.store.create_meeting(title=title)
    controller.store.end_meeting(other.id, ended_at=other.started_at + 60_000)
    controller.store.flush()
    page.refresh()
    return other


def _enter_batch_with_all(page):
    page._set_batch_mode(True)
    page._select_loaded_meetings()


def test_batch_mode_hides_every_single_meeting_control(meeting):
    page, controller, _history, record = meeting
    _second_meeting(controller, page)
    page.show()
    controller.store.save_notes(record.id, template_id="refine", model="m", json_payload="", markdown="精整正文。")
    controller.store.flush()
    page.refresh()
    _enter_batch_with_all(page)
    assert page._batch_tools.isVisible() and page._batch_notice_scroll.isVisible()
    for widget in (page._tab_bar, page._tab_tools, page._content_stack, page._content_hint,
                   page._detail_title, page._detail_meta, page._state_row, page._export_btn):
        assert not widget.isVisible(), widget
    # Tab switching paths (e.g. a finished generation) must not bring the hint back.
    page._switch_tab(0)
    assert not page._content_hint.isVisible()
    # The notice sits right under the batch tools instead of floating mid-pane.
    gap = page._batch_notice_scroll.geometry().top() - page._batch_tools.geometry().bottom()
    assert gap <= 3 * page.layout().spacing() + 24
    page._set_batch_mode(False)
    assert page._tab_bar.isVisible() and page._content_stack.isVisible()


def test_batch_mode_switch_clears_status_from_the_other_view(meeting):
    page, controller, _history, _record = meeting
    _second_meeting(controller, page)
    page.show()
    page._set_status("已导入文字稿。确认内容后，再点击「生成纪要」。")
    _enter_batch_with_all(page)
    assert not page._status_label.isVisible()
    page._set_status("已导出 2 场会议")
    page._set_batch_mode(False)
    assert not page._status_label.isVisible()


def test_opening_a_meeting_leaves_batch_mode(meeting):
    page, controller, _history, _record = meeting
    other = _second_meeting(controller, page)
    page.show()
    _enter_batch_with_all(page)
    page.show_meeting(other.id)
    assert not page._batch_mode
    assert page.current_meeting_id == other.id
    assert page._detail_title.text() == "周会"
    assert page._tab_bar.isVisible() and not page._batch_tools.isVisible()


def test_single_meeting_generation_notices_stay_out_of_batch_view(meeting):
    page, controller, _history, _record = meeting
    other = _second_meeting(controller, page)
    page.show()
    _enter_batch_with_all(page)
    page._set_status("已排队生成 2 场纪要")
    controller._generating_for = page.current_meeting_id
    controller.generation_progress.emit(page.current_meeting_id, "正在生成纪要… 第 1/2 段")
    assert page._status_label.text() == "已排队生成 2 场纪要"
    controller._generating_for = ""
    page._on_generation_failed(other.id, "接口超时")
    assert "「周会」" in page._status_label.text() and "接口超时" in page._status_label.text()


def test_failed_media_import_restores_the_open_meeting(meeting, monkeypatch):
    page, controller, _history, _record = meeting
    page.show()
    monkeypatch.setattr(type(controller), "importing_media", property(lambda _self: True), raising=False)
    page._media_import_title = "录音"
    page._show_import_detail()
    assert page._detail_title.isReadOnly() and not page._tab_bar.isVisible()
    monkeypatch.setattr(type(controller), "importing_media", property(lambda _self: False), raising=False)
    page._on_media_failed("无法读取音频")
    assert page._detail_title.text() == "设计评审"
    assert not page._detail_title.isReadOnly()
    assert page._tab_bar.isVisible() and page._content_stack.isVisible()
    assert page._status_label.text() == "无法读取音频"


def test_meeting_page_defers_responsive_layout_and_flushes_on_live_resize_end(config, tmp_path):
    import time
    from PyQt6.QtWidgets import QSizePolicy, QStackedWidget, QVBoxLayout, QWidget
    from sayink.ui.flow_layout import set_live_resizing

    class _Shell(QWidget):
        sidebar_width = tok.SIDEBAR_WIDTH

    store = HistoryStore(tmp_path / "history.db")
    ctrl = MeetingController(config, store, pending_segments=lambda: 0)
    rec = ctrl.import_transcript(
        "\n".join(f"[00:00:{i:02d}] 张三：第 {i + 1} 段会议发言内容。" for i in range(25)),
        title="缩放防抖评审",
    )
    assert rec is not None
    ctrl.store.save_notes(
        rec.id,
        template_id="general",
        model="qwen2.5",
        json_payload="{}",
        markdown="## 结论\n保持拖拽丝滑。",
    )
    store.flush()

    shell = _Shell()
    lay = QVBoxLayout(shell)
    lay.setContentsMargins(0, 0, 0, 0)
    stack = QStackedWidget(shell)
    stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
    page = MeetingPage(config, ctrl, stack)
    stack.addWidget(page)
    lay.addWidget(stack)

    def wait_ms(ms: int) -> None:
        done = False

        def _done() -> None:
            nonlocal done
            done = True

        QTimer.singleShot(ms, _done)
        deadline = time.perf_counter() + (ms / 1000.0) + 1.0
        while not done and time.perf_counter() < deadline:
            QApplication.processEvents()
            time.sleep(0.002)
        QApplication.processEvents()

    try:
        shell.resize(1080, 680)
        shell.show()
        page.show_meeting(rec.id)
        page._tab_transcript.click()
        wait_ms(30)

        assert page.is_compact_single_pane is False
        assert page._browse_left.minimumWidth() == tok.WORKSPACE_LIST_MIN_WIDTH
        assert page._detail_pane.minimumWidth() == tok.WORKSPACE_DETAIL_MIN_WIDTH
        assert page._browse_left.isVisible() and page._detail_pane.isVisible()

        # Enter live resize, sweep across 880px / 720px / 680px thresholds, and pause >32ms.
        set_live_resizing(shell, True)
        for w in (860, 710, 620, 560):
            shell.resize(w, 500)
            QApplication.processEvents()
        wait_ms(70)

        assert page.width() == 560
        assert page.is_compact_single_pane is False
        assert page._browse_left.minimumWidth() == tok.WORKSPACE_LIST_MIN_WIDTH
        assert page._detail_pane.minimumWidth() == tok.WORKSPACE_DETAIL_MIN_WIDTH
        assert page._browse_left.isVisible() and page._detail_pane.isVisible()
        assert page._transcript_view._layout_timer.isActive() is False

        # Ending live resize flushes responsive compact layout and transcript relayout immediately.
        set_live_resizing(shell, False)
        assert page.is_compact_single_pane is True
        assert page._browse_left.minimumWidth() == 180
        assert page._detail_pane.minimumWidth() == 180
        assert page._browse_left.isVisible() and not page._detail_pane.isVisible()

        # Drag back wide -> holds compact until release, then restores full dual-pane.
        set_live_resizing(shell, True)
        shell.resize(1080, 680)
        QApplication.processEvents()
        wait_ms(65)
        assert page.is_compact_single_pane is True

        set_live_resizing(shell, False)
        assert page.is_compact_single_pane is False
        assert page._browse_left.minimumWidth() == tok.WORKSPACE_LIST_MIN_WIDTH
        assert page._browse_left.isVisible() and page._detail_pane.isVisible()

        # Reading the result does not require clicking inside its text.
        page._tab_notes.click()
        page._tab_notes.setFocus()
        assert page._notes_view.isVisible() and not page._notes_view.hasFocus()
        # Explicit host_width passed during live resize is preserved across deferred flush
        set_live_resizing(shell, True)
        page.sync_viewport_width(520)
        assert page.is_compact_single_pane is False
        set_live_resizing(shell, False)
        assert page.is_compact_single_pane is True
        assert page._notes_view.isVisible() and not page._browse_left.isVisible()
        assert page.current_meeting_id == rec.id
        page.show_compact_list()
        assert page._browse_left.isVisible() and not page._detail_pane.isVisible()
    finally:
        page.cleanup()
        shell.close()
        store.close()


def test_finalize_save_failed_leaves_live_page_and_exposes_retry_and_discard_controls(meeting, monkeypatch):
    from unittest.mock import patch
    from sayink.ui.meeting_page import PAGE_BROWSE, PAGE_LIVE

    page, controller, _history, _record = meeting
    page.show()
    live = _begin_live(page, controller)
    QApplication.processEvents()
    assert page._stack.currentIndex() == PAGE_LIVE

    state = {"unsaved": True, "retry_ok": False}

    def fake_retry():
        if state["retry_ok"]:
            state["unsaved"] = False
            return None
        return "数据库繁忙"

    def fake_discard() -> bool:
        state["unsaved"] = False
        return True

    monkeypatch.setattr(controller, "has_unsaved_finalize", lambda: state["unsaved"], raising=False)
    monkeypatch.setattr(controller, "unsaved_finalize_title", lambda: "进行中改字", raising=False)
    monkeypatch.setattr(controller, "retry_finalize_save", fake_retry, raising=False)
    monkeypatch.setattr(controller, "discard_unsaved_finalize", fake_discard, raising=False)

    # Simulate DRAINING -> IDLE without ENDED when finalize DB write fails
    controller._state = MeetingState.IDLE
    page._live_ui.on_state_changed(MeetingState.IDLE)
    page._on_finalize_save_failed(live.id, "磁盘空间不足，终态未保存")

    assert page._stack.currentIndex() == PAGE_BROWSE
    assert "磁盘空间不足" in page._status_label.text()
    assert page._finalize_retry_btn.isVisible()
    assert page._finalize_retry_btn.text() == "重试保存结束状态"
    assert page._finalize_discard_btn.isVisible()
    assert page._finalize_discard_btn.text() == "放弃"

    # Failed retry keeps recovery buttons visible
    page._retry_finalize_save()
    assert page._finalize_retry_btn.isVisible()
    assert "数据库繁忙" in page._status_label.text()

    # Declining discard confirmation preserves unsaved state
    with patch("sayink.ui.meeting_page.QMessageBox") as box_cls:
        cancel_btn = object()
        box_cls.return_value.addButton.side_effect = [cancel_btn, object()]
        box_cls.return_value.clickedButton.return_value = cancel_btn
        page._discard_unsaved_finalize()
    assert state["unsaved"] is True
    assert page._finalize_retry_btn.isVisible()

    # Successful retry clears unsaved finalize state and hides buttons
    state["retry_ok"] = True
    page._retry_finalize_save()
    assert state["unsaved"] is False
    assert not page._finalize_retry_btn.isVisible()
    assert not page._finalize_discard_btn.isVisible()


def test_live_add_mark_preserves_note_when_store_write_fails(meeting, monkeypatch):
    page, controller, _history, _record = meeting
    page.show()
    _begin_live(page, controller)
    page._mark_note.setText("关键风险待跟进")

    real_add_mark = controller.add_mark
    monkeypatch.setattr(controller, "add_mark", lambda _note="": None)
    page._mark_btn.click()
    assert page._mark_note.text() == "关键风险待跟进"
    assert "标记未能写入数据库" in page._live_speaker_feedback.text()

    monkeypatch.setattr(controller, "add_mark", real_add_mark)
    page._mark_btn.click()
    assert page._mark_note.text() == ""


def test_speaker_merge_delegation_time_readback_and_atomic_export_guard(meeting, monkeypatch, tmp_path):
    page, controller, _history, record = meeting
    page.show()
    assert not hasattr(page, "_sync_aux_buttons")

    # 1) Renaming speaker 1 -> "林工", then speaker 2 -> "林工" delegates to atomic merge_speakers
    page._rename_speaker(1, "林工")
    assert controller.speaker_names(record.id).get(1) == "林工"
    merge_calls: list[tuple[str, int, int]] = []
    merge_ok = False

    def fake_merge(mid: str, from_sid: int, to_sid: int, confirmed_name: str | None = None) -> bool:
        merge_calls.append((mid, from_sid, to_sid, confirmed_name))
        return merge_ok

    monkeypatch.setattr(controller, "merge_speakers", fake_merge, raising=False)
    page._rename_speaker(2, "林工")
    assert merge_calls == [(record.id, 2, 1, "林工")]
    assert "姓名尚未保存" in page._status_label.text()

    merge_ok = True
    page._rename_speaker(2, "林工")
    assert merge_calls == [(record.id, 2, 1, "林工"), (record.id, 2, 1, "林工")]
    assert "并入「林工」" in page._status_label.text()

    # 2) _edit_meeting_time verifies DB readback before announcing success
    from types import SimpleNamespace

    monkeypatch.setattr(
        "sayink.ui.meeting_page._MeetingTimeDialog",
        lambda *_a, **_kw: SimpleNamespace(
            exec=lambda: QDialog.DialogCode.Accepted,
            started_ms=record.started_at + 120_000,
        ),
    )
    monkeypatch.setattr(controller.store, "shift_meeting_start", lambda *_a, **_kw: None)
    page._edit_meeting_time()
    assert "会议时间没能保存" in page._status_label.text()

    # 3) Atomic export failure preserves existing target file intact and reports error on UI export
    target = tmp_path / "existing_notes.md"
    target.write_text("do-not-truncate", encoding="utf-8")
    monkeypatch.setattr(
        "sayink.ui.meeting_page.atomic_write_text",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("file locked")),
    )
    assert page.export_meeting_to_path(record.id, target) is False
    assert target.read_text(encoding="utf-8") == "do-not-truncate"

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "sayink.ui.meeting_page.alert_error",
        lambda _parent, title, body: alerts.append((title, body)),
    )
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *_a, **_kw: (str(target), "Markdown (*.md)"),
    )
    page._export("notes")
    assert target.read_text(encoding="utf-8") == "do-not-truncate"
    assert alerts and alerts[0][0] == "导出失败" and "file locked" in alerts[0][1]


def test_same_display_name_can_stay_on_two_groups(meeting, monkeypatch):
    page, controller, _history, record = meeting
    assert page._rename_speaker(1, "林工")
    calls: list[str] = []

    def confirm(*_args, **_kwargs):
        calls.append("distinguish")
        return "distinguish"

    monkeypatch.setattr(page, "_confirm_speaker_merge", confirm)
    renamed = page._rename_speaker(2, "林工", confirm_duplicate=True)
    assert calls == ["distinguish"]
    names = controller.speaker_names(record.id)
    rows = [(row.speaker_id, row.display_name, row.suggested_name, row.name_locked) for row in controller.store.get_speakers(record.id)]
    assert renamed, (names, rows, page._status_label.text())
    assert names[1] == "林工"
    assert names[2] == "林工（说话人2）"
    assert {int(segment.speaker_id) for segment in controller.store.get_segments(record.id)} == {1, 2}


def test_merge_dialog_offers_keeping_both_groups(meeting, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    page, controller, _history, record = meeting
    assert page._rename_speaker(1, "林工")
    seen: list[str] = []

    def exec_box(box):
        seen.extend(button.text() for button in box.buttons())
        next(button for button in box.buttons() if button.text() == "取消").click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", exec_box)
    assert page._rename_speaker(2, "林工", confirm_duplicate=True) is False
    assert "保留两组并区分" in seen
    assert {int(segment.speaker_id) for segment in controller.store.get_segments(record.id)} == {1, 2}


@pytest.mark.parametrize(("choice", "consent", "expected"), [
    ("取消", True, []),
    ("跳过手写稿", True, ["plain"]),
    ("确认替换并重新生成", False, []),
    ("确认替换并重新生成", True, ["plain", "edited"]),
])
def test_stale_batch_regeneration_confirms_before_dispatch(meeting, monkeypatch, choice, consent, expected):
    from PyQt6.QtWidgets import QMessageBox

    page, controller, _history, record = meeting
    store = controller.store
    edited = store.create_meeting(title="手写稿评审")
    store.end_meeting(edited.id, ended_at=edited.started_at + 5_000)
    store.save_notes(edited.id, template_id="general", model="m", json_payload="", markdown="旧版", duration_ms=1)
    store.save_user_markdown(edited.id, "手动改过的正文")
    assert store.flush()
    assert controller.save_segment_text(record.id, 2, "采用方案 B")
    store.set_transcript_changed(edited.id, True)
    assert store.flush()
    dialogs = []
    requests = []
    jobs = []

    def exec_box(box):
        dialogs.append(box.informativeText())
        label = "重新生成" if len(dialogs) == 1 else choice
        next(button for button in box.buttons() if button.text() == label).click()
        return 0

    def confirm(template_id, *, batch, meeting_ids=None):
        assert not jobs
        requests.append((template_id, batch))
        return consent, False

    def generate(mid, *, template_id, include_user_notes=None):
        jobs.append(("plain" if mid == record.id else "edited", template_id, include_user_notes))
        return True

    monkeypatch.setattr(QMessageBox, "exec", exec_box)
    monkeypatch.setattr(page, "_ask_remote_minutes", confirm)
    monkeypatch.setattr(controller, "generate", generate)
    assert not page._confirm_stale_batch_delivery([record.id, edited.id])
    assert len(dialogs) == 2 and "手写稿评审" in dialogs[1] and record.display_title not in dialogs[1]
    assert requests == ([] if choice == "取消" else [("general", True)])
    assert jobs == [(label, "general", False) for label in expected]
    assert page._drafts.user_markdown_backups.get(edited.id) == ("手动改过的正文" if "edited" in expected else None)
    assert store.get_notes(edited.id).markdown == "手动改过的正文"


@pytest.mark.parametrize("allow", [False, True])
def test_mixed_batch_checks_the_remote_notes_choice_before_any_job(meeting, monkeypatch, allow):
    from PyQt6.QtWidgets import QMessageBox
    from sayink import meeting_session

    page, controller, _history, record = meeting
    store = controller.store
    refine = store.create_meeting(title="精整")
    store.end_meeting(refine.id, ended_at=refine.started_at + 5_000)
    store.save_notes(refine.id, template_id="refine", model="m", json_payload="", markdown="旧版", duration_ms=1)
    store.set_transcript_changed(refine.id, True)
    store.set_transcript_changed(record.id, True)
    assert store.flush()
    monkeypatch.setattr(meeting_session, "minutes_settings", lambda _config: ("https://minutes.example.invalid/v1", "k", "m"))
    prompts = []
    submitted = []

    def choose(box):
        assert not submitted
        prompts.append(box.text())
        assert "minutes.example.invalid" in box.text() and "还没有纪要" not in box.text()
        assert box.defaultButton().text() == "取消"
        assert box.checkBox() is None
        label = "发送并生成" if allow else "取消"
        next(button for button in box.buttons() if button.text() == label).click()
        return 0

    def generate(mid, *, template_id, include_user_notes):
        submitted.append((mid, template_id, include_user_notes))
        return True

    monkeypatch.setattr(QMessageBox, "exec", choose)
    monkeypatch.setattr(controller, "generate", generate)
    page._regenerate_stale_batch({refine.id: refine.display_title, record.id: record.display_title})
    assert len(prompts) == 1
    assert submitted == ([(refine.id, "refine", False), (record.id, "general", True)] if allow else [])


def test_select_all_copy_uses_the_whole_document_path(qapp):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QKeyEvent, QTextCursor
    from sayink.ui.meeting_views import _ReadingView

    view = _ReadingView()
    view.setPlainText("李明负责提交报价。")
    copied: list[str] = []
    view.copy_document_requested.connect(lambda: copied.append("document"))
    cursor = view.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    view.setTextCursor(cursor)
    view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier))
    assert copied == ["document"]
    cursor = view.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
    view.setTextCursor(cursor)
    view.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier))
    assert copied == ["document"]
    view.deleteLater()


def test_context_copy_checks_full_minutes_and_leaves_partial_selection_alone(meeting, monkeypatch):
    page, controller, _history, record = meeting
    assert controller.save_segment_text(record.id, 2, "采用方案 B")
    page._render_detail()
    page._tab_notes.click()
    view = page._notes_view
    clipboard = QApplication.clipboard()
    clipboard.setText("保留剪贴板")
    requests = []
    monkeypatch.setattr(page, "_confirm_stale_minutes_delivery", lambda *, copying: requests.append(copying))

    def copy_selection():
        menu = view.createStandardContextMenu(QPoint(1, 1))
        next(action for action in menu.actions() if action.objectName() == "edit-copy").trigger()
        menu.deleteLater()

    view.selectAll()
    copy_selection()
    assert requests == [True]
    assert clipboard.text() == "保留剪贴板"
    view.setTextCursor(view.document().find("采用方案"))
    copy_selection()
    assert requests == [True]
    assert clipboard.text() == "采用方案"


def test_first_generation_placeholder_does_not_ask_to_pick_a_template(meeting):
    page, controller, _history, record = meeting
    controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="", duration_ms=1)
    assert controller.store.flush()
    controller._generating_for = record.id
    page._render_detail()
    assert "正在生成纪要" in page._notes_state.text()
    assert not page._cancel_btn.isHidden() and page._cancel_btn.text() == "取消"
    assert page._notes_stack.currentWidget() is page._notes_empty
    assert "文字稿和姓名已保留" in page._notes_empty.text()
    assert "正在生成纪要" not in page._notes_empty.text()
    assert "选择模板" not in page._notes_empty.text()
    hint = page._content_hint.text()
    assert "位发言人" in hint
    assert "正在生成纪要" not in hint and "继续生成纪要" not in hint
    assert "核对发言人" not in hint and "纠正发言人" not in hint


# ── walkthrough regressions (会议整理) ─────────────────────────────────────


def test_clearing_the_editor_then_switching_away_keeps_the_saved_minutes(meeting):
    page, controller, _history, record = meeting
    other = controller.store.create_meeting(title="另一场会议")
    controller.store.end_meeting(other.id, ended_at=other.started_at + 1_000)
    assert controller.store.flush()
    page.refresh()
    saved = controller.store.get_notes(record.id).markdown
    page._toggle_edit()
    page._notes_edit.setPlainText("")
    # The explicit save refuses an empty document and points at 「取消」.
    page._toggle_edit()
    assert page._editing_notes
    assert "不能为空" in page._status_label.text()
    # Leaving the meeting treats the blank draft as abandoned instead of saving it.
    for row in range(page._list.count()):
        if page._list.item(row).data(Qt.ItemDataRole.UserRole) == other.id:
            page._list.setCurrentRow(row)
            break
    assert page._detail_id == other.id
    assert "空白草稿未保存" in page._status_label.text()
    assert controller.store.get_notes(record.id).markdown == saved
    assert not page._editing_notes


def test_ctrl_s_rejects_blank_minutes_and_keeps_the_editor_open(meeting):
    page, controller, _history, record = meeting
    saved = controller.store.get_notes(record.id).markdown
    page._toggle_edit()
    page._notes_edit.setPlainText("   \n")
    QTest.keyClick(page._notes_edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert page._editing_notes
    assert "不能为空" in page._status_label.text()
    assert controller.store.get_notes(record.id).markdown == saved
    page._notes_edit.setPlainText("已核对的正文")
    QTest.keyClick(page._notes_edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert not page._editing_notes
    assert controller.store.get_notes(record.id).markdown == "已核对的正文"


@pytest.mark.parametrize("field, label", [("agenda", "议程"), ("participants", "参会人")])
def test_search_preserves_unsaved_materials_until_retry(meeting, monkeypatch, field, label):
    page, controller, _history, record = meeting
    edit = page._materials_agenda if field == "agenda" else page._participants_edit
    edit.setText("待保存" + label)
    with monkeypatch.context() as mp:
        mp.setattr(controller, "update_meeting", lambda *args, **kwargs: False)
        page._search_edit.setText("没有匹配的会议")
        page._perform_search()
        assert page._search_query == "" and page._search_edit.text() == ""
        assert page.current_meeting_id == record.id
        page._render_detail()
        assert edit.text() == "待保存" + label
        assert label + "尚未保存" in page._status_label.text()
        assert page._materials_dialog.isVisible()
    assert page.try_leave()
    assert getattr(controller.store.get_meeting(record.id), field) == "待保存" + label


def test_untouched_partial_refinement_survives_rename_copy_edit_and_navigation(meeting, monkeypatch):
    import json
    from unittest.mock import patch

    from sayink.minutes_generator import MinutesWorker, request_fingerprint

    page, controller, history, other = meeting
    record = controller.store.create_meeting(title="断点续跑")
    for seq in range(45):
        history.enqueue(SegmentRecord(
            record.id, seq, record.started_at + seq * 1000,
            raw_text=f"第{seq + 1}段讨论发布计划和回滚预案。" * 3, speaker_id=1 + seq % 2,
            trigger_mode="meeting", captured_at=record.started_at + seq * 1000,
        ))
    controller.store.end_meeting(record.id, ended_at=record.started_at + 60_000)
    assert controller.store.flush()
    request = controller._compose_minutes_request(record, "refine", use_notes=False)
    worker = MinutesWorker(request)
    chunks, system = worker._plan_refine_chunks(request.lines)
    assert len(chunks) > 1
    key = worker._step_key(system, worker._refine_prompt(chunks, 0))
    payload = {"paragraphs": [{"source_ids": [u.source_id], "text": u.text} for u in chunks[0]]}
    controller.store.save_generation_checkpoint(record.id, request_fingerprint(request), key, json.dumps(payload))
    assert controller.store.flush()
    page.show_meeting(record.id)
    page._template_combo.setCurrentIndex(page._template_combo.findData("refine"))
    assert page.generate_action_text() == "继续整理"
    assert controller.rename_speaker(record.id, 1, "张三") is not None
    with patch.object(controller, "partial_generation_draft", wraps=controller.partial_generation_draft) as lookup:
        page._render_detail()
        assert lookup.call_count == 1
    assert f"1/{len(chunks)}" in page.notes_state_text()
    assert page.generate_action_text() == "继续整理"
    assert page._copy_btn.text() == "复制草稿" and page._copy_btn.isEnabled()
    copied = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)
    page._copy_btn.click()
    assert "第1段讨论" in copied[0]
    assert page._edit_btn.text() == "基于草稿编辑"
    page._edit_btn.click()
    assert "第1段讨论" in page._notes_edit.toPlainText()
    page.show_meeting(other.id)
    assert page.current_meeting_id == other.id
    assert controller.store.get_notes(record.id) is None
    assert controller.partial_generation_draft(record.id, "refine").completed_chunks == 1
    page.show_meeting(record.id)
    page._edit_btn.click()
    page._notes_edit.setPlainText("根据已完成分段核实的内容")
    page._edit_btn.click()
    assert controller.store.get_notes(record.id).markdown == "根据已完成分段核实的内容"


def test_review_row_hides_in_batch_mode_and_once_everyone_is_named(meeting):
    page, _controller, _history, record = meeting
    page._tab_transcript.click()
    page._render_detail()
    assert "位发言人" in page._content_hint.text()
    # A saved result already offers 「重新生成」; the extra generate button would only duplicate it.
    assert page._continue_generate_btn.isHidden()
    page._set_batch_mode(True)
    assert page._review_action_row.isHidden()
    page._set_batch_mode(False)
    page.show_meeting(record.id)
    page._rename_speaker(1, "张三")
    page._rename_speaker(2, "李四")
    page._render_detail()
    assert "位发言人" not in page._content_hint.text()
    assert page._review_action_row.isHidden()


def test_review_generate_button_follows_the_template_before_any_result(meeting):
    page, controller, _history, record = meeting
    controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="", duration_ms=1)
    assert controller.store.flush()
    index = page._template_combo.findData("refine")
    assert index >= 0
    page._template_combo.setCurrentIndex(index)
    page._render_detail()
    assert page._continue_generate_btn.text() == "整理原文"
    assert "「整理原文」" in page._content_hint.text()


def test_promoted_meeting_opens_on_the_result_tab_with_a_next_step(meeting):
    page, _controller, _history, record = meeting
    page._switch_tab(1)
    page.show_promoted_meeting(record.id)
    assert page._content_stack.currentIndex() == 0
    assert "已从历史转为会议" in page._status_label.text()


def test_exit_draft_saves_an_edited_agenda(meeting):
    page, controller, _history, record = meeting
    page._materials_agenda.setPlainText("1. 发布窗口\n2. 回滚预案")
    assert page.unsaved_exit_draft() is None
    assert controller.store.get_meeting(record.id).agenda == "1. 发布窗口\n2. 回滚预案"
