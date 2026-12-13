"""Speaker edits during capture, and their survival after automatic regrouping."""
from __future__ import annotations

import sqlite3
from dataclasses import replace

import numpy as np
import pytest
from PyQt6.QtCore import QEvent, QPointF, Qt, QUrl
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication, QDialog, QPushButton

from sayink.history_store import HistoryStore, SegmentRecord, _DDL
from sayink.meeting_session import MeetingController, MeetingOptions, MeetingState, resolve_capabilities
from sayink.meeting_store import MeetingStore
from sayink.ui.meeting_page import MeetingPage, PAGE_BROWSE, _SegmentSpeakerDialog, _SegmentTextDialog


def _unit(*values):
    vector = np.array(values, dtype=np.float32)
    return vector / np.linalg.norm(vector)


@pytest.fixture
def live_meeting(config, tmp_path):
    history = HistoryStore(db_path=tmp_path / "live.db")
    pending = {"n": 0}
    controller = MeetingController(config, history, pending_segments=lambda: pending["n"])
    controller._test_pending = pending
    options = MeetingOptions(title="会中纠错", vad="energy")
    caps = resolve_capabilities(config, options, dictation_model_id="funasr-nano")
    record = controller.begin(options, replace(caps, speaker_model_available=False))
    for seq, vector, text in ((2, _unit(1, 0, 0), "采用方案 A"),
                              (7, _unit(0, 1, 0), "周三验证"),
                              (11, _unit(1, 0.6, 0), "接着讨论下一步")):
        sid = controller.speakers.assign(vector)
        history.enqueue(SegmentRecord(record.id, seq, record.started_at + seq * 1000,
                                      raw_text=text, speaker_id=sid, trigger_mode="meeting",
                                      captured_at=record.started_at + seq * 1000))
    assert history.flush()
    page = MeetingPage(config, controller)
    yield page, controller, history, record
    page.deleteLater()
    controller.shutdown()
    history.close(timeout=2)


def test_live_naming_updates_existing_and_future_lines_without_stopping_capture(live_meeting, monkeypatch):
    page, controller, history, record = live_meeting
    page.show()
    monkeypatch.setattr("sayink.ui.prompts.prompt_text", lambda *_args, **_kwargs: "小林")
    page._populate_live_speaker_menu()
    page._live_speaker_menu.actions()[0].trigger()
    assert controller.speaker_names(record.id) == {1: "小林"}
    assert "小林" in page._live_transcript.toPlainText()
    assert "live-speaker:1" in page._live_transcript.toHtml()
    assert "已将说话人1" in page._live_speaker_feedback.text()
    sid = controller.speakers.assign(_unit(1, 0, 0))
    history.enqueue(SegmentRecord(record.id, 15, record.started_at + 15_000, raw_text="同一位继续发言",
                                  speaker_id=sid, trigger_mode="meeting"))
    assert history.flush()
    page._render_live()
    assert sid == 1 and controller.state is MeetingState.LIVE
    assert "同一位继续发言" in page._live_transcript.toPlainText()
    controller.finalize()
    assert controller.speaker_names(record.id)[1] == "小林"
    assert "小林" in controller.export_transcript_markdown(record.id)


def test_distinct_manual_names_cannot_be_merged_or_overwritten_on_finalize(live_meeting):
    _page, controller, _history, record = live_meeting
    assert controller.rename_speaker(record.id, 1, "小林") is not None
    assert controller.rename_speaker(record.id, 3, "小周") is not None
    controller.finalize()
    assert controller.speaker_names(record.id) == {1: "小林", 3: "小周"}
    assert [s.speaker_id for s in controller.store.get_segments(record.id)] == [1, 2, 3]


def test_live_details_explain_hidden_metadata_without_allowing_text_edits(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    page.show()
    page._rename_speaker(1, "小林", meeting_id=record.id)
    assert "手动命名" not in page._live_transcript.toPlainText()
    assert "此姓名由你设置" in page._live_transcript.document().find("小林").charFormat().toolTip()
    assert controller.correct_segment_speaker(record.id, 7, 1)
    page._render_live()
    shown = []

    def inspect(dialog):
        shown.append(dialog.windowTitle())
        assert "此姓名由你设置" in dialog.details_label.text()
        assert "已手动更正" in dialog.details_label.text()
        assert dialog.editor.isReadOnly() and not dialog.save_btn.isEnabled()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(_SegmentTextDialog, "exec", inspect)
    page._on_live_transcript_link(QUrl("live-details:7"))
    assert shown == ["修改详情"]
    assert controller.state is MeetingState.LIVE
    # Drain pending window teardown and layout work before timing this signal.
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    assert page._live_feedback_timer.isActive()
    assert not page._live_speaker_feedback.isHidden()
    expired = QSignalSpy(page._live_feedback_timer.timeout)
    page._live_feedback_timer.start(1)
    assert expired.wait(1000)
    assert page._live_speaker_feedback.isHidden()
    page._speaker_edit_status(record.id, "姓名尚未保存，请重试")
    assert not page._live_feedback_timer.isActive()
    assert not page._live_speaker_feedback.isHidden()


def test_live_append_preserves_hovered_action_and_selection(live_meeting):
    page, controller, history, record = live_meeting
    assert controller.correct_segment_speaker(record.id, 7, 1)
    page._render_live()
    page.resize(1040, 720)
    page.show()
    QApplication.processEvents()
    view = page._live_transcript
    selection = view.document().find("周三验证")
    view.setTextCursor(selection)
    QApplication.sendEvent(view.viewport(), QMouseEvent(
        QEvent.Type.MouseMove, QPointF(view.cursorRect(selection).center()), Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
    ))
    assert view.document().find("修改详情").charFormat().foreground().color().alpha() == 255
    history.enqueue(SegmentRecord(record.id, 17, record.started_at + 17_000, raw_text="继续讨论",
                                  speaker_id=1, trigger_mode="meeting"))
    assert history.flush()
    page._render_live()
    assert view.textCursor().selectedText() == "周三验证"
    assert "继续讨论" in view.toPlainText()
    assert view.document().find("修改详情").charFormat().foreground().color().alpha() == 255


def test_live_correction_locks_only_the_selected_segment_through_finalize(live_meeting, monkeypatch):
    page, controller, history, record = live_meeting
    history.enqueue(SegmentRecord(record.id, 5, record.started_at, raw_text="", speaker_id=1, trigger_mode="meeting"))
    history.enqueue(SegmentRecord(record.id, 11, record.started_at, raw_text="普通转写", speaker_id=3, trigger_mode="hotkey"))
    assert history.flush()

    def choose(dialog):
        dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.findData(2))
        dialog.save_btn.click()
        return dialog.result()

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", choose)
    page._live_correct_speaker_btn.click()
    assert "live-segment:11" in page._live_transcript.toHtml()
    assert "live-segment:5" not in page._live_transcript.toHtml()
    page._on_live_transcript_link(QUrl("live-segment:11"))
    assert "归属已更正" not in page._live_transcript.toPlainText()
    assert "live-details:11" in page._live_transcript.toHtml()
    assert controller.state is MeetingState.LIVE
    sid = controller.speakers.assign(_unit(1, 0.6, 0))
    history.enqueue(SegmentRecord(record.id, 15, record.started_at, raw_text="后续仍自动分组",
                                  speaker_id=sid, trigger_mode="meeting"))
    assert history.flush()
    controller.finalize()
    rows = {s.seq: s for s in controller.store.get_segments(record.id)}
    assert rows[11].speaker_id == 2 and rows[11].speaker_locked
    assert rows[15].speaker_id == 1 and not rows[15].speaker_locked
    assert not rows[2].speaker_locked and rows[2].speaker_id == 1
    dictation = next(s for s in history.get_session_segments(record.id) if s.trigger_mode == "hotkey")
    assert dictation.speaker_id == 3 and not dictation.speaker_locked


def test_later_named_group_keeps_its_identity_when_earlier_group_merges_into_it(live_meeting):
    _page, controller, _history, record = live_meeting
    assert controller.rename_speaker(record.id, 3, "小林") is not None
    controller.finalize()
    rows = controller.store.get_segments(record.id)
    assert [s.speaker_id for s in rows] == [3, 2, 3]
    assert controller.speaker_names(record.id) == {3: "小林"}


def test_new_manual_identity_is_not_reused_by_later_automatic_assignment(live_meeting):
    _page, controller, history, record = live_meeting
    assert controller.correct_segment_speaker(record.id, 7, None)
    manual = next(s.speaker_id for s in controller.store.get_segments(record.id) if s.seq == 7)
    assert controller.speakers.speaker_count == 3
    automatic = controller.speakers.assign(_unit(0, 0, 1))
    assert automatic > manual
    history.enqueue(SegmentRecord(record.id, 15, record.started_at, raw_text="另一位发言",
                                  speaker_id=automatic, trigger_mode="meeting"))
    assert history.flush()
    assert controller.rename_speaker(record.id, manual, "手动新增") is not None
    controller.finalize()
    rows = {s.seq: s for s in controller.store.get_segments(record.id)}
    assert rows[7].speaker_id == manual and rows[7].speaker_locked
    assert rows[15].speaker_id == automatic
    assert controller.speaker_names(record.id)[manual] == "手动新增"


def test_saved_live_correction_teaches_the_next_clear_utterance(live_meeting):
    _page, controller, history, record = live_meeting
    voice = _unit(0, 0, 1)
    previous = controller.speakers.assign(voice, sample_key=23, learnable=True)
    history.enqueue(SegmentRecord(record.id, 23, record.started_at, raw_text="清晰的发言片段",
                                  speaker_id=previous, trigger_mode="meeting"))
    assert history.flush()
    assert controller.correct_segment_speaker(record.id, 23, 2)
    assert controller.speakers.assign(voice, sample_key=24, learnable=True) == 2
    assert not any(sid == previous for sid, _ in controller.speakers.history)


def test_unknown_turn_can_be_corrected_without_becoming_speaker_one_by_default(live_meeting, monkeypatch):
    page, controller, history, record = live_meeting
    sid = controller.speakers.assign(np.zeros(1), sample_key=23, learnable=False)
    assert sid == 0
    history.enqueue(SegmentRecord(record.id, 23, record.started_at, raw_text="好的",
                                  speaker_id=sid, trigger_mode="meeting"))
    assert history.flush()
    page._render_live()
    assert "说话人待确认" in page._live_transcript.toPlainText()
    assert "说话人待确认：好的" in controller.export_transcript_markdown(record.id)

    def choose(dialog):
        assert dialog.speaker_combo.findData(0) >= 0
        assert dialog.speaker_combo.currentData() == 0
        dialog.save_btn.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.findData(2))
        dialog.save_btn.click()
        return dialog.result()

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", choose)
    page._prompt_segment_speaker(23, meeting_id=record.id)
    row = next(s for s in controller.store.get_segments(record.id) if s.seq == 23)
    assert row.speaker_id == 2 and row.speaker_locked
    assert controller.speakers.assign(np.zeros(1), sample_key=24, learnable=False) == 0


def test_new_speaker_is_allocated_after_incoming_voice_arrives_during_dialog(live_meeting, monkeypatch):
    page, controller, history, record = live_meeting
    arrivals = []

    def choose_new_after_arrival(dialog):
        sid = controller.speakers.assign(_unit(0, 0, 1))
        arrivals.append(sid)
        history.enqueue(SegmentRecord(record.id, 15, record.started_at, raw_text="弹窗打开期间的新发言",
                                      speaker_id=sid, trigger_mode="meeting"))
        dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.count() - 1)
        assert dialog.speaker_id is None
        dialog.save_btn.click()
        return dialog.result()

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", choose_new_after_arrival)
    page._live_correct_speaker_btn.click()
    page._on_live_transcript_link(QUrl("live-segment:7"))
    rows = {s.seq: s for s in controller.store.get_segments(record.id)}
    assert rows[7].speaker_locked and rows[7].speaker_id > arrivals[0]
    assert rows[15].speaker_id == arrivals[0] and not rows[15].speaker_locked
    assert controller.state is MeetingState.LIVE


def test_speaker_edits_work_while_paused_and_preserve_pause_reason(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    controller.pause("设备断开，等待继续")
    monkeypatch.setattr("sayink.ui.prompts.prompt_text", lambda *_args, **_kwargs: "主持人")
    page._on_live_transcript_link(QUrl("live-speaker:1"))
    assert controller.correct_segment_speaker(record.id, 11, 2)
    assert controller.state is MeetingState.PAUSED
    assert "设备断开" in page._live_status.text()
    assert controller.speaker_names(record.id)[1] == "主持人"
    assert page._live_speaker_btn.isEnabled() and page._live_correct_speaker_btn.isEnabled()


def test_draining_and_generation_reject_late_speaker_writes(live_meeting):
    page, controller, _history, record = live_meeting
    controller._test_pending["n"] = 1
    controller.request_end()
    assert controller.state is MeetingState.DRAINING
    assert not page._live_speaker_btn.isEnabled() and not page._live_correct_speaker_btn.isEnabled()
    assert controller.rename_speaker(record.id, 1, "不应保存") is None
    assert not controller.correct_segment_speaker(record.id, 11, 2)
    controller.finalize()
    controller._generating_for = record.id
    assert controller.rename_speaker(record.id, 1, "不应保存") is None
    assert not controller.correct_segment_speaker(record.id, 11, 2)


def test_correction_dialog_retains_selection_after_failed_write_and_retries(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    segment = controller.store.get_segments(record.id)[2]
    write = controller.store.set_segment_speaker
    monkeypatch.setattr(controller.store, "set_segment_speaker", lambda *_args: None)
    dialog = _SegmentSpeakerDialog(segment, [(1, "说话人1"), (2, "说话人2"), (3, "说话人3")], page,
                                   live=True, save_speaker=lambda sid: controller.correct_segment_speaker(record.id, 11, sid))
    try:
        dialog.show()
        dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.findData(2))
        dialog.save_btn.click()
        assert dialog.isVisible() and dialog.error.isVisibleTo(dialog) and dialog.speaker_id == 2
        assert not controller.store.get_segments(record.id)[2].speaker_locked
        monkeypatch.setattr(controller.store, "set_segment_speaker", write)
        dialog.save_btn.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert controller.store.get_segments(record.id)[2].speaker_locked
    finally:
        dialog.deleteLater()


def test_meeting_ending_during_dialog_does_not_apply_stale_selection(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting

    def end_during_dialog(dialog):
        controller.finalize()
        dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.findData(2))
        dialog.save_btn.click()
        assert dialog.result() != QDialog.DialogCode.Accepted
        assert not dialog.error.isHidden()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", end_during_dialog)
    page._live_correct_speaker_btn.click()
    page._on_live_transcript_link(QUrl("live-segment:11"))
    assert not next(s for s in controller.store.get_segments(record.id) if s.seq == 11).speaker_locked


def test_new_meeting_resets_live_correction_and_names(live_meeting):
    page, controller, _history, record = live_meeting
    page._live_correct_speaker_btn.click()
    page._rename_speaker(1, "第一场", meeting_id=record.id)
    page._populate_live_speaker_menu()
    assert page._live_speaker_menu.actions()
    controller.finalize()
    options = MeetingOptions(vad="energy")
    caps = resolve_capabilities(page._config, options, dictation_model_id="funasr-nano")
    next_record = controller.begin(options, replace(caps, speaker_model_available=False))
    assert not page._live_correcting_speakers
    assert page._live_speaker_feedback.isHidden()
    assert not page._live_speaker_btn.isEnabled()
    assert not page._live_speaker_menu.actions()
    assert controller.speaker_names(next_record.id) == {}
    assert controller.speakers.assign(_unit(1, 0, 0)) == 1


def test_old_database_adds_assignment_lock_without_changing_existing_text(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(_DDL.replace(",\n  speaker_locked INTEGER NOT NULL DEFAULT 0", ""))
        conn.execute("INSERT INTO meetings (id, status, started_at) VALUES ('m', 'interrupted', 1)")
        conn.execute("INSERT INTO history (session_id, seq, created_at, raw_text, corrected_text, speaker_id, trigger_mode) "
                     "VALUES ('m', 7, 1, '识别原文', '人工文字修正', 1, 'meeting')")
    history = HistoryStore(db_path=path)
    try:
        store = MeetingStore(history)
        before = store.get_segments("m")[0]
        assert not before.speaker_locked and before.corrected_text == "人工文字修正"
        store.set_segment_speaker("m", 7, 2)
        assert store.flush()
    finally:
        history.close(timeout=2)
    history = HistoryStore(db_path=path)
    try:
        saved = MeetingStore(history).get_segments("m")[0]
        assert saved.speaker_locked and saved.speaker_id == 2
        assert saved.raw_text == before.raw_text and saved.corrected_text == before.corrected_text
    finally:
        history.close(timeout=2)


def test_live_incremental_recluster_resolves_unknown_and_merges_without_reentrant_loop(config, tmp_path, monkeypatch):
    import time

    history = HistoryStore(db_path=tmp_path / "live_inc.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    page = MeetingPage(config, controller)
    try:
        options = MeetingOptions(title="会中增量重聚类", vad="energy")
        caps = resolve_capabilities(config, options, dictation_model_id="funasr-nano")
        record = controller.begin(options, replace(caps, speaker_model_available=False))
        page.show()

        relabel_calls: list[dict[int, int]] = []
        orig_set_speakers = controller.store.set_segment_speakers

        def tracked_set_speakers(mid: str, changes: dict[int, int], **kw):
            relabel_calls.append(dict(changes))
            return orig_set_speakers(mid, changes, **kw)

        monkeypatch.setattr(controller.store, "set_segment_speakers", tracked_set_speakers)

        voice_a = _unit(1.0, 0.0, 0.0)
        voice_a_drift = _unit(1.0, 0.6, 0.0)  # cos ~0.857: < 0.88 online mel bar, >= 0.75 cluster bar
        voice_b = _unit(0.0, 1.0, 0.0)

        plan = [
            (0, voice_a, "mic", False, "嗯对"),
            (1, voice_b, "system", True, "我们先看排期"),
            (2, voice_a, "mic", True, "排期没问题"),
            (3, voice_a_drift, "mic", True, "周四可以提测"),
        ]
        initial_ids = []
        for seq, vec, route, learnable, text in plan:
            start = record.started_at + seq * 4000
            sid = controller.speakers.assign(
                vec, route, start_ms=start, end_ms=start + 3000, sample_key=seq, learnable=learnable
            )
            initial_ids.append(sid)
            history.enqueue(
                SegmentRecord(
                    record.id,
                    seq,
                    start + 3000,
                    raw_text=text,
                    speaker_id=sid,
                    speaker_route=route,
                    trigger_mode="meeting",
                    duration_ms=3000,
                    captured_at=start,
                )
            )
        assert initial_ids[0] == 0
        assert len({initial_ids[2], initial_ids[3]}) == 2
        assert history.flush(timeout=2.0)

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            QApplication.processEvents()
            rows = controller.store.get_segments(record.id)
            if rows and rows[0].speaker_id > 0 and rows[2].speaker_id == rows[3].speaker_id:
                break
            time.sleep(0.02)

        assert controller.state is MeetingState.LIVE
        rows = {s.seq: s for s in controller.store.get_segments(record.id)}
        assert rows[0].speaker_id == rows[2].speaker_id == rows[3].speaker_id
        assert rows[1].speaker_id != rows[2].speaker_id
        assert len(relabel_calls) == 1

        # Wait past another debounce interval to ensure set_segment_speakers commit does NOT re-trigger reclustering.
        extra_wait = time.monotonic() + 0.55
        while time.monotonic() < extra_wait:
            QApplication.processEvents()
            time.sleep(0.02)
        assert len(relabel_calls) == 1
        page._render_live()
        assert "说话人待确认" not in page._live_transcript.toPlainText()

        # Throttling: a single new clear segment without any unknown segment must not re-run until >=3 new segments arrive.
        reconcile_runs = []
        orig_bounded = __import__("sayink.meeting_session", fromlist=["_bounded_final_assignments"])._bounded_final_assignments
        monkeypatch.setattr(
            "sayink.meeting_session._bounded_final_assignments",
            lambda *a, **kw: (reconcile_runs.append(1), orig_bounded(*a, **kw))[1],
        )
        start4 = record.started_at + 16_000
        sid4 = controller.speakers.assign(
            voice_a, "mic", start_ms=start4, end_ms=start4 + 3000, sample_key=4, learnable=True
        )
        history.enqueue(
            SegmentRecord(
                record.id, 4, start4 + 3000, raw_text="补充一句", speaker_id=sid4,
                speaker_route="mic", trigger_mode="meeting", duration_ms=3000, captured_at=start4,
            )
        )
        assert history.flush(timeout=2.0)
        assert controller.reconcile_live_speakers() == {}
        assert reconcile_runs == []
    finally:
        page.deleteLater()
        controller.shutdown()
        history.close(timeout=2)


def test_live_incremental_recluster_splits_merged_speakers_and_syncs_memory_profiles(config, tmp_path):
    from sayink.speaker_clustering import TurnObservation

    history = HistoryStore(db_path=tmp_path / "live_split.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    try:
        options = MeetingOptions(title="拆分误并说话人", vad="energy")
        caps = resolve_capabilities(config, options, dictation_model_id="funasr-nano")
        record = controller.begin(options, replace(caps, speaker_model_available=False))
        speakers = controller.speakers

        voice_a = _unit(1.0, 0.0, 0.0)
        voice_b = _unit(0.0, 1.0, 0.0)
        vectors = [voice_a, voice_a, voice_a, voice_b, voice_b, voice_b]
        for seq, vec in enumerate(vectors):
            start = record.started_at + seq * 4000
            speakers.assign(vec, start_ms=start, end_ms=start + 3000, sample_key=seq, learnable=True)
            # Simulate an online chain-merge that mistakenly stored all 6 turns as speaker 1.
            history.enqueue(
                SegmentRecord(
                    record.id, seq, start + 3000, raw_text=f"发言{seq}", speaker_id=1,
                    trigger_mode="meeting", duration_ms=3000, captured_at=start,
                )
            )
        with speakers._lock:
            speakers._turns = [
                TurnObservation(t.key, 1, t.vector, t.duration_ms, t.learnable, t.route)
                for t in speakers._turns
            ]
        assert history.flush(timeout=2.0)

        hook_calls = []
        orig_apply = getattr(speakers, "apply_reassignments", None)
        if callable(orig_apply):
            def spy_apply(assignments, **kw):
                hook_calls.append((dict(assignments), kw))
                return orig_apply(assignments, **kw)

            speakers.apply_reassignments = spy_apply  # type: ignore[method-assign]

        changed = controller.reconcile_live_speakers()
        assert changed == {3: 2, 4: 2, 5: 2}
        if callable(orig_apply):
            assert len(hook_calls) == 1
        assert controller.store.flush(timeout=2.0)

        saved = [s.speaker_id for s in controller.store.get_segments(record.id)]
        assert saved == [1, 1, 1, 2, 2, 2]
        assert [t.speaker_id for t in speakers.turns] == [1, 1, 1, 2, 2, 2]

        # Subsequent online turns match the purified profiles and new voices never collide with speaker 2.
        assert speakers.assign(voice_b, start_ms=record.started_at + 30_000, end_ms=record.started_at + 33_000, sample_key=6) == 2
        assert speakers.assign(_unit(0.0, 0.0, 1.0), start_ms=record.started_at + 35_000, end_ms=record.started_at + 38_000, sample_key=7) >= 3
    finally:
        controller.shutdown()
        history.close(timeout=2)


def test_live_incremental_recluster_protects_named_speakers_and_locked_segments_while_paused(config, tmp_path):
    history = HistoryStore(db_path=tmp_path / "live_protect.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    try:
        options = MeetingOptions(title="保护人工修改", vad="energy")
        caps = resolve_capabilities(config, options, dictation_model_id="funasr-nano")
        record = controller.begin(options, replace(caps, speaker_model_available=False))
        speakers = controller.speakers

        # Close enough (>0.75 mel cluster bar, <0.88 online bar) that clustering would merge if unprotected.
        v1 = _unit(1.0, 0.0, 0.0)
        v2 = _unit(1.0, 0.6, 0.0)
        v3 = _unit(0.0, 1.0, 0.0)
        for seq, vec, dur in ((0, v1, 4000), (1, v2, 3000), (2, v3, 3000)):
            start = record.started_at + seq * 5000
            sid = speakers.assign(vec, start_ms=start, end_ms=start + dur, sample_key=seq, learnable=True)
            history.enqueue(
                SegmentRecord(
                    record.id, seq, start + dur, raw_text=f"初判{seq}", speaker_id=sid,
                    trigger_mode="meeting", duration_ms=dur, captured_at=start,
                )
            )
        assert history.flush(timeout=2.0)

        assert controller.rename_speaker(record.id, 1, "小林") is not None
        assert controller.rename_speaker(record.id, 2, "小周") is not None
        assert controller.correct_segment_speaker(record.id, 2, 2)
        controller.pause("用户暂停核对")
        assert controller.state is MeetingState.PAUSED

        # Add an unknown short turn (< 0.96 non-learnable online bar, >= 0.75 cluster bar) matching 小林 while paused.
        v1_soft = _unit(1.0, -0.45, 0.0)
        start3 = record.started_at + 20_000
        sid3 = speakers.assign(v1_soft, start_ms=start3, end_ms=start3 + 800, sample_key=3, learnable=False)
        assert sid3 == 0
        history.enqueue(
            SegmentRecord(
                record.id, 3, start3 + 800, raw_text="收到", speaker_id=sid3,
                trigger_mode="meeting", duration_ms=800, captured_at=start3,
            )
        )
        assert history.flush(timeout=2.0)

        changed = controller.reconcile_live_speakers()
        assert changed == {3: 1}
        assert controller.store.flush(timeout=2.0)

        rows = {s.seq: s for s in controller.store.get_segments(record.id)}
        assert rows[0].speaker_id == 1
        assert rows[1].speaker_id == 2
        assert rows[2].speaker_id == 2 and rows[2].speaker_locked
        assert rows[3].speaker_id == 1 and not rows[3].speaker_locked
        assert controller.speaker_names(record.id) == {1: "小林", 2: "小周"}
        assert controller.state is MeetingState.PAUSED
    finally:
        controller.shutdown()
        history.close(timeout=2)


def test_a_wrong_speaker_correction_can_be_cleared_confirmed_and_undone(live_meeting):
    page, controller, _history, record = live_meeting
    original = controller.store.get_segment(record.id, 7)
    assert controller.confirm_segment_speaker_lock(record.id, 7)
    locked = controller.store.get_segment(record.id, 7)
    assert locked.speaker_id == original.speaker_id and locked.speaker_locked
    assert controller.revert_segment_speaker(record.id, 7, original.speaker_id, False, "")
    restored = controller.store.get_segment(record.id, 7)
    assert restored.speaker_id == original.speaker_id and not restored.speaker_locked
    assert controller.correct_segment_speaker(record.id, 7, 0)
    cleared = controller.store.get_segment(record.id, 7)
    assert cleared.speaker_id == 0 and not cleared.speaker_locked
    page._remember_speaker_undo(record.id, 7, (original.speaker_id, False, ""))
    page._undo_speaker_correction()
    back = controller.store.get_segment(record.id, 7)
    assert back.speaker_id == original.speaker_id and not back.speaker_locked


def _commit_buttons(dialog):
    return [button for button in dialog.findChildren(QPushButton) if button.text() != "取消"]


def _choose_and_commit(dialog, speaker_id):
    dialog.speaker_combo.setCurrentIndex(dialog.speaker_combo.findData(speaker_id))
    commits = _commit_buttons(dialog)
    assert len(commits) == 1
    commits[0].click()


def test_choosing_another_speaker_commits_that_speaker(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    page.show()
    current = controller.store.get_segment(record.id, 7)
    target = next(
        s.speaker_id for s in controller.store.get_segments(record.id)
        if s.speaker_id > 0 and s.speaker_id != current.speaker_id
    )
    controller.rename_speaker(record.id, target, "李四")
    controller.store.write_segment_speaker_state(record.id, 7, current.speaker_id, False, "overlap")
    assert controller.store.flush()

    def choose_other(self):
        _choose_and_commit(self, target)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", choose_other)
    page._prompt_segment_speaker(7, meeting_id=record.id)
    saved = controller.store.get_segment(record.id, 7)
    assert saved.speaker_id == target
    assert saved.speaker_locked
    assert saved.speaker_review == ""
    assert "李四" in page._live_speaker_feedback.text()


def test_confirming_the_same_speaker_only_locks_it(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    page.show()
    current = controller.store.get_segment(record.id, 7)
    controller.rename_speaker(record.id, current.speaker_id, "张三")
    controller.store.write_segment_speaker_state(record.id, 7, current.speaker_id, False, "overlap")
    assert controller.store.flush()

    def keep_current(self):
        _choose_and_commit(self, current.speaker_id)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", keep_current)
    page._prompt_segment_speaker(7, meeting_id=record.id)
    saved = controller.store.get_segment(record.id, 7)
    assert saved.speaker_id == current.speaker_id
    assert saved.speaker_locked
    assert saved.speaker_review == ""
    assert "张三" in page._live_speaker_feedback.text()
    assert "改为" not in page._live_speaker_feedback.text()


def test_cancel_segment_speaker_dialog_writes_nothing(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    current = controller.store.get_segment(record.id, 7)
    controller.store.write_segment_speaker_state(record.id, 7, current.speaker_id, False, "overlap")
    assert controller.store.flush()

    def cancel(self):
        self.speaker_combo.setCurrentIndex(self.speaker_combo.findData(0))
        self.reject()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", cancel)
    page._prompt_segment_speaker(7, meeting_id=record.id)
    saved = controller.store.get_segment(record.id, 7)
    assert saved.speaker_id == current.speaker_id
    assert not saved.speaker_locked
    assert saved.speaker_review == "overlap"


def _lock_segment_for_undo(page, controller, record):
    current = controller.store.get_segment(record.id, 7)
    target = next(
        s.speaker_id for s in controller.store.get_segments(record.id)
        if s.speaker_id > 0 and s.speaker_id != current.speaker_id
    )
    assert controller.correct_segment_speaker(record.id, 7, target)
    page._remember_speaker_undo(
        record.id, 7, (current.speaker_id, bool(current.speaker_locked), str(current.speaker_review or "")),
    )
    return current, target


def test_undo_from_another_meeting_leaves_the_original_unchanged(live_meeting):
    page, controller, history, record = live_meeting
    _current, target = _lock_segment_for_undo(page, controller, record)
    other = controller.store.create_meeting(title="会议乙")
    assert controller.store.flush()
    history.enqueue(SegmentRecord(
        other.id, 1, other.started_at, raw_text="乙的发言", speaker_id=1, trigger_mode="meeting",
    ))
    assert history.flush()
    page._detail_id = other.id
    page._stack.setCurrentIndex(PAGE_BROWSE)
    page._undo_speaker_correction()
    kept = controller.store.get_segment(record.id, 7)
    assert kept.speaker_id == target and kept.speaker_locked
    assert controller.store.get_segment(other.id, 1).raw_text == "乙的发言"


def test_undo_after_returning_to_the_same_meeting_restores_the_segment(live_meeting):
    page, controller, _history, record = live_meeting
    current, target = _lock_segment_for_undo(page, controller, record)
    page._detail_id = record.id
    page._undo_speaker_correction()
    restored = controller.store.get_segment(record.id, 7)
    assert restored.speaker_id == current.speaker_id
    assert bool(restored.speaker_locked) == bool(current.speaker_locked)
    assert target != current.speaker_id


def test_merge_stores_the_confirmed_name_not_the_source_manual_name(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    page.show()
    controller.rename_speaker(record.id, 1, "主持人")
    controller.store.set_speaker(record.id, 2, suggested_name="李四")
    assert controller.store.flush()
    moving = sum(1 for s in controller.store.get_segments(record.id) if int(s.speaker_id) == 1)
    seen: dict[str, str] = {}

    def confirm_and_record(parent, title, text, **kwargs):
        from PyQt6.QtWidgets import QMessageBox

        box = QMessageBox()
        accept = box.addButton("永久并入", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        seen["info"] = kwargs.get("informative_text", "")
        box.exec = lambda: QMessageBox.DialogCode.Accepted
        box.clickedButton = lambda: accept
        return box, accept

    monkeypatch.setattr("sayink.ui.prompts.confirm_box", confirm_and_record)
    assert page._rename_speaker(1, "李四", meeting_id=record.id, confirm_duplicate=True)
    assert controller.speaker_names(record.id).get(2) == "李四"
    assert "李四" in page._live_speaker_feedback.text()
    assert "主持人" not in page._live_speaker_feedback.text()
    assert "李四" in seen["info"]
    assert str(moving) in seen["info"]


def test_new_live_turn_before_confirmation_requires_a_new_merge_preview(live_meeting, monkeypatch):
    page, controller, history, record = live_meeting
    assert controller.rename_speaker(record.id, 1, "主持人") is not None
    assert controller.rename_speaker(record.id, 2, "李四") is not None

    def confirm_after_new_speech(*args, **kwargs):
        history.enqueue(SegmentRecord(
            record.id, 19, record.started_at + 19000, raw_text="补充一句", speaker_id=1, trigger_mode="meeting",
        ))
        assert history.flush()
        return "merge"

    monkeypatch.setattr(page, "_confirm_speaker_merge", confirm_after_new_speech)
    assert not page._rename_speaker(1, "李四", meeting_id=record.id, confirm_duplicate=True)
    assert controller.speaker_names(record.id)[1] == "主持人"
    latest = controller.store.get_segment(record.id, 19)
    assert latest.speaker_id == 1 and not latest.speaker_locked
    assert "合并未执行" in page._live_speaker_feedback.text()


def test_declining_a_speaker_merge_leaves_both_names(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    controller.rename_speaker(record.id, 1, "主持人")
    controller.store.set_speaker(record.id, 2, suggested_name="李四")
    assert controller.store.flush()
    monkeypatch.setattr(page, "_confirm_speaker_merge", lambda *_args, **_kwargs: False)
    assert page._rename_speaker(1, "李四", meeting_id=record.id, confirm_duplicate=True) is False
    names = controller.speaker_names(record.id)
    assert names.get(1) == "主持人"
    assert names.get(2) == "李四"


def test_confirm_does_not_lock_a_speaker_changed_while_the_dialog_is_open(live_meeting, monkeypatch):
    page, controller, _history, record = live_meeting
    page.show()
    current = controller.store.get_segment(record.id, 7)
    target = next(
        segment.speaker_id for segment in controller.store.get_segments(record.id)
        if segment.speaker_id > 0 and segment.speaker_id != current.speaker_id
    )
    controller.rename_speaker(record.id, current.speaker_id, "张三")
    controller.rename_speaker(record.id, target, "李四")
    controller.store.write_segment_speaker_state(record.id, 7, current.speaker_id, False, "overlap")
    assert controller.store.flush()

    def regroup_then_confirm(self):
        self.speaker_combo.setCurrentIndex(self.speaker_combo.findData(current.speaker_id))
        self._sync_commit_label()
        assert "张三" in self.save_btn.text()
        controller.store.write_segment_speaker_state(record.id, 7, target, False, "overlap")
        assert controller.store.flush()
        self.save_btn.click()
        return self.result()

    monkeypatch.setattr(_SegmentSpeakerDialog, "exec", regroup_then_confirm)
    page._prompt_segment_speaker(7, meeting_id=record.id)
    saved = controller.store.get_segment(record.id, 7)
    assert saved.speaker_id == target
    assert not saved.speaker_locked
    assert saved.speaker_review == "overlap"
    assert "已将这一段改为李四" not in page._live_speaker_feedback.text()


def test_merge_invalidates_the_previous_segment_undo(live_meeting, monkeypatch):
    page, controller, history, record = live_meeting
    page.show()
    history.enqueue(SegmentRecord(
        record.id, 20, record.started_at + 20_000, raw_text="仍然是第一位",
        speaker_id=1, trigger_mode="meeting", captured_at=record.started_at + 20_000,
    ))
    assert history.flush()
    original = controller.store.get_segment(record.id, 2)
    assert controller.correct_segment_speaker(record.id, 2, 2)
    page._remember_speaker_undo(record.id, 2, (original.speaker_id, False, ""))
    assert controller.rename_speaker(record.id, 1, "主持人") is not None
    assert controller.rename_speaker(record.id, 2, "李四") is not None
    monkeypatch.setattr(page, "_confirm_speaker_merge", lambda *_args, **_kwargs: True)
    page._detail_id = ""
    assert page._rename_speaker(1, "李四", meeting_id=record.id, confirm_duplicate=True)
    page._detail_id = record.id
    page._stack.setCurrentIndex(PAGE_BROWSE)
    page._undo_speaker_correction()
    kept = controller.store.get_segment(record.id, 2)
    assert kept.speaker_id == 2
    assert kept.speaker_locked


def test_live_undo_restores_the_voice_for_subsequent_turns(live_meeting):
    _, controller, history, record = live_meeting
    vector = _unit(0, 1, 0)
    original = controller.speakers.assign(vector, sample_key=21)
    history.enqueue(SegmentRecord(record.id, 21, record.started_at, raw_text="继续",
                                  speaker_id=original, trigger_mode="meeting"))
    assert history.flush()
    assert original != 1
    assert controller.correct_segment_speaker(record.id, 21, 1)
    assert controller.revert_segment_speaker(record.id, 21, original, False)
    assert 21 not in controller.speakers.confirmed
    assert controller.speakers.assign(vector, sample_key=22) == original
