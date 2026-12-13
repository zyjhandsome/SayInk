"""End-to-end invariants for meeting attribution, recovery, and delivery."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from sayink.history_store import HistoryStore, SegmentRecord
from sayink.lane_echo import DuplicateLaneSuppressor
from sayink.meeting_session import MeetingController
from sayink.minutes_prompts import TranscriptLine, get_template
from sayink.minutes_render import render_markdown
from sayink.speaker_naming import infer_speaker_names
from sayink.ui.history_export import _session_body


@pytest.fixture
def review(config, tmp_path: Path):
    history = HistoryStore(db_path=tmp_path / "review.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    store = controller.store
    meeting = store.create_meeting(title="项目周会", source="mixed")
    for seq, sid, text in [(0, 1, "明天演示。I will send it."), (1, 2, "周五确认。")]:
        t = meeting.started_at + seq * 10_000
        history.enqueue(SegmentRecord(
            meeting.id, seq, t + 6000, raw_text=text, duration_ms=6000, captured_at=t,
            speaker_id=sid, speaker_route="system" if not seq else "mic",
            trigger_mode="meeting", source="mixed",
        ))
    store.end_meeting(meeting.id, ended_at=meeting.started_at + 18_000)
    store.save_notes(meeting.id, template_id="general", model="local", json_payload="{}",
                     markdown="会后提交。", duration_ms=10)
    assert store.flush()
    assert controller.record_attribution_snapshot(meeting.id)
    yield controller, meeting.id
    controller.shutdown()
    history.close(timeout=5)


def test_recovery_identity_survives_history_retry(config, tmp_path):
    history = HistoryStore(db_path=tmp_path / "retry.db")
    try:
        row = SegmentRecord("retry", 2, 1, raw_text="第一份录音", trigger_mode="meeting",
                            speaker_route="system", recording_key="journal-a")
        history.enqueue(row)
        history.enqueue(row, deduplicate_session_seq=True)
        assert history.flush()
        assert history.get_session_segments("retry") == [row]
    finally:
        history.close(timeout=5)


def test_split_preserves_ids_time_route_original_and_undo(review):
    ctrl, mid = review
    store = ctrl.store
    before = store.get_segments(mid)
    assert not ctrl.split_segment(before[0], 0, 1, 2)
    assert ctrl.split_segment(before[0], 5, 1, 2)
    first, second, last = store.get_segments(mid)
    assert first.raw_text + second.raw_text == before[0].raw_text
    assert last == before[1]
    assert [first.seq, second.seq, last.seq] == [0, 2, 1]
    assert first.speaker_locked and second.speaker_locked
    assert second.speaker_id == 2 and second.speaker_route == first.speaker_route == "system"
    assert first.captured_at + first.duration_ms == second.captured_at
    assert first.duration_ms + second.duration_ms == before[0].duration_ms
    assert store.get_notes(mid).transcript_changed
    assert "说话人2：I will send it." in ctrl.export_transcript_srt(mid)
    assert "说话人2：I will send it." in ctrl.export_markdown(mid)
    assert not ctrl.undo_split("other")
    assert ctrl.undo_split(mid)
    assert store.get_segments(mid) == before
    assert not store.get_notes(mid).transcript_changed


def test_do_not_undo_over_newer_edits(review):
    ctrl, mid = review
    segment = ctrl.store.get_segment(mid, 0)
    assert ctrl.split_segment(segment, 5, 0, None)
    left, right, _ = ctrl.store.get_segments(mid)
    assert left.speaker_id == 0 and left.speaker_review
    assert right.speaker_id == 3 and right.speaker_locked
    assert ctrl.save_segment_text(mid, right.seq, "修改后的第二句。")
    assert not ctrl.undo_split(mid)
    assert "修改后的第二句" in ctrl.transcript_text(mid)


def test_manual_minutes_compare_to_hand_edit_not_ai_draft(review):
    ctrl, mid = review
    assert ctrl.correct_segment_speaker(mid, 0, 2)
    assert ctrl.save_user_markdown(mid, "由第二位负责。")
    assert ctrl.revert_segment_speaker(mid, 0, 1, False, restore_fresh_minutes=True)
    assert ctrl.store.get_notes(mid).transcript_changed
    assert "待核对" in ctrl.export_markdown(mid)
    assert "由第二位负责" in ctrl.export_markdown(mid)


def test_stale_undo_cannot_overwrite_a_revised_turn(review):
    ctrl, mid = review
    assert ctrl.correct_segment_speaker(mid, 0, 2)
    expected = ctrl.store.get_segment(mid, 0)
    assert ctrl.save_segment_text(mid, 0, "新版正文")
    assert not ctrl.revert_segment_speaker(mid, 0, 1, False, expected=expected)
    saved = ctrl.store.get_segment(mid, 0)
    assert saved.speaker_id == 2 and saved.speaker_locked and saved.corrected_text == "新版正文"


def test_merge_does_not_include_unconfirmed_new_turn(review):
    ctrl, mid = review
    scope = ctrl.store.merge_scope(mid, 1, 2)
    assert ctrl.correct_segment_speaker(mid, 1, 1)
    before = ctrl.store.get_segments(mid)
    assert ctrl.merge_speakers(mid, 1, 2, confirmed_name="王芳", expected_scope=scope) is None
    assert ctrl.store.get_segments(mid) == before


def test_undo_merge_restores_original_groups_names_reviews_and_notes(review):
    ctrl, mid = review
    assert ctrl.rename_speaker(mid, 1, "主持人") is not None
    assert ctrl.rename_speaker(mid, 2, "李四") is not None
    assert ctrl.save_user_markdown(mid, "主持人负责演示。")
    store = ctrl.store
    before = store.get_segments(mid), store.get_speakers(mid), store.get_notes(mid)
    scope = store.merge_scope(mid, 1, 2)
    assert ctrl.merge_speakers(mid, 1, 2, confirmed_name="李四", expected_scope=scope)
    assert ctrl.speaker_names(mid) == {2: "李四"}
    assert not ctrl.undo_merge("other")
    assert ctrl.undo_merge(mid)
    assert (store.get_segments(mid), store.get_speakers(mid), store.get_notes(mid)) == before
    assert not ctrl.undo_merge(mid)


@pytest.mark.parametrize("edit", ["name", "notes", "text", "speaker"])
def test_undo_merge_refuses_later_changes(review, edit):
    ctrl, mid = review
    assert ctrl.merge_speakers(mid, 1, 2, confirmed_name="李四")
    if edit == "name":
        assert ctrl.rename_speaker(mid, 2, "新姓名") is not None
    elif edit == "notes":
        assert ctrl.save_user_markdown(mid, "新笔记")
    elif edit == "text":
        assert ctrl.save_segment_text(mid, 0, "新内容")
    else:
        assert ctrl.correct_segment_speaker(mid, 1, 0)
    store = ctrl.store
    current = store.get_segments(mid), store.get_speakers(mid), store.get_notes(mid)
    assert not ctrl.undo_merge(mid)
    assert (store.get_segments(mid), store.get_speakers(mid), store.get_notes(mid)) == current


def test_skipped_audio_warning_survives_export_and_copy(review):
    ctrl, mid = review
    assert ctrl.store.set_capture_notice(mid, "结束时跳过了 1 项待处理语音，文字稿可能不完整。")
    for output in (ctrl.export_markdown(mid), ctrl.export_markdown(mid, include_transcript=False),
                   ctrl.transcript_text(mid), ctrl.export_transcript_markdown(mid), ctrl.export_transcript_srt(mid)):
        assert "跳过" in output
    assert "电脑声音" in ctrl.transcript_text(mid) and "麦克风" in ctrl.transcript_text(mid)


@pytest.mark.parametrize("sid", [0, 1])
def test_one_group_copy_keeps_overlap(review, sid):
    ctrl, mid = review
    turn = replace(ctrl.store.get_segment(mid, 0), speaker_review="overlap", speaker_id=sid,
                   trigger_mode="continuous")
    assert "归属待核对" in _session_body([turn])


@pytest.mark.parametrize("phrase", ["not alice", "on the list", "the same", "written here", "confidential"])
def test_english_non_names_are_not_suggestions(phrase):
    assert infer_speaker_names([TranscriptLine(0, 1, "my name is " + phrase)]) == {}


@pytest.mark.parametrize("statement", [
    "原定李明负责提交报价，现改由王芳负责。", "如果预算通过，李明负责提交报价。", "禁止李明负责提交报价。",
    "让李明负责提交报价，行不行？", "拒绝让李明负责提交报价。", "财务说“李明负责提交报价”只是例子。",
    "请李明提交报价的样本，正式报价由王芳交。",
    "李明负责提交报价。\n[00:00:19] 王芳：取消提交报价。",
    "李明负责提交报价。\n[00:00:19] 王芳：提交报价改由王芳负责。",
])
def test_non_commitments_never_clear_owner_review(statement):
    text = "[00:00:12] 李明（归属待核对）：我负责提交报价。\n[00:00:18] 王芳：" + statement
    result = render_markdown(
        {"action_items": [{"task": "提交报价", "owner": "李明", "ts": "00:00:12"}]},
        template=get_template("general"), duration_ms=20_000, transcript_text=text, speaker_names={1: "李明"},
    )
    assert "@待确认" in result


def test_first_delayed_playback_not_kept_as_local_speech():
    playback = np.random.default_rng(8).normal(0, .05, 16000).astype("float32")
    mic = np.pad(playback, (3200, 0))[:len(playback)] * .35
    cleaner = DuplicateLaneSuppressor()
    cleaned = cleaner.process(mic, playback)
    assert np.max(np.abs(cleaned)) < 1e-5
    cleaner.reset()
    local = np.random.default_rng(3).normal(0, .02, 16000).astype("float32")
    assert np.array_equal(cleaner.process(local, playback), local)
