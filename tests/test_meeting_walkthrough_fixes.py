"""Regression contracts from the 会议整理 user walkthrough.

Covers result quality (source ids, long-meeting note hints, refinement rendering),
resume safety after renaming speakers, Word export, and history promotion.
Only public contracts and module-level helpers are exercised here.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sayink.config import Config
from sayink.docx_io import read_docx_text, write_docx_document
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController
from sayink.meeting_store import PROMOTED_DICTATION_VAD, MeetingStore, is_promoted_dictation
from sayink.minutes_generator import (
    _preserve_facts,
    _remap_cached_speakers,
    _split_chunk,
    _tag_checkpoint_speakers,
)
from sayink.minutes_pipeline import prepare_transcript
from sayink.minutes_prompts import (
    MeetingContext,
    TranscriptLine,
    build_merge_system_prompt,
    build_system_prompt,
    build_user_prompt,
    get_template,
    match_chunk_note_hints,
)
from sayink.speaker_naming import SpeakerReview, format_speaker_review, speaker_review_has_issues
from sayink.transcript_refiner import (
    RefinementUnit,
    RefinementValidationError,
    refinement_chunks,
    refinement_gap_anchors,
    refinement_html,
    render_refinement,
    validate_refinement,
)


# ── source ids ───────────────────────────────────────────────────────────


def test_schema_declares_source_ids_only_when_requested():
    template = get_template("general")
    with_ids = build_system_prompt(template, include_source_ids=True)
    without = build_system_prompt(template)
    assert '"source_ids": [1]' in with_ids
    assert '"source_ids"' not in without
    assert '"source_ids": [1]' in build_merge_system_prompt(template, include_source_ids=True)


def test_merge_backfills_source_ids_the_merge_model_dropped():
    partials = [{"decisions": [{"text": "采用方案 B", "ts": "00:01:05", "source_ids": [12]}]}]
    merged = _preserve_facts({"summary": "x", "decisions": [{"text": "采用方案 B", "ts": ""}]}, partials)
    assert merged["decisions"][0]["source_ids"] == [12]
    assert merged["decisions"][0]["ts"] == "00:01:05"


def test_mid_line_split_keeps_the_source_number_prefix():
    long_line = "[#12] [00:05:10] 张三：" + "这是一段很长的发言，" * 40
    left, right = _split_chunk(long_line)
    assert left.startswith("[#12] [00:05:10] 张三：")
    assert right.startswith("[#12] [00:05:10] 张三：")


# ── long-meeting note hints ─────────────────────────────────────────────


def test_chunk_hints_only_carry_notes_this_chunk_discusses():
    notes = "- API 网关限流方案\n- 预算审批进度\n- 团建地点"
    chunk = "[00:10:00] 说话人1：网关这边限流阈值先定 500。"
    assert match_chunk_note_hints(notes, chunk) == ["API 网关限流方案"]
    assert match_chunk_note_hints(notes, "[00:20:00] 说话人2：今天天气不错。") == []


def test_chunk_hints_are_bounded_and_never_use_the_user_notes_tag():
    notes = "\n".join(f"- 网关事项{i}" for i in range(50))
    hints = match_chunk_note_hints(notes, "网关")
    assert 0 < len(hints) <= 12 and sum(len(h) for h in hints) <= 600
    prompt = build_user_prompt(MeetingContext(), "网关", focus_hints=hints)
    assert "<focus_hints>" in prompt and "<user_notes>" not in prompt
    assert "严禁把线索本身当作原话事实" in prompt


# ── speaker renames keep checkpoints usable ─────────────────────────────


def test_cached_chunk_written_under_old_name_follows_the_new_name():
    stored = _tag_checkpoint_speakers({"summary": "王五负责预算"}, {1: "王五"}, trusted_existing=False)
    assert stored["_speaker_names"] == {"1": "王五"}
    assert _remap_cached_speakers(stored, {1: "张三"})["summary"] == "张三负责预算"
    # A swap is applied in one pass.
    swapped = _tag_checkpoint_speakers({"summary": "王五和李四"}, {1: "王五", 2: "李四"}, trusted_existing=False)
    assert _remap_cached_speakers(swapped, {1: "李四", 2: "王五"})["summary"] == "李四和王五"


def test_model_supplied_name_map_is_never_trusted():
    tagged = _tag_checkpoint_speakers({"summary": "x", "_speaker_names": {"1": "伪造"}}, {}, trusted_existing=False)
    assert "_speaker_names" not in tagged


# ── refinement rendering and validation ─────────────────────────────────


def test_refinement_view_renders_bold_but_keeps_literal_html_escaped():
    html = refinement_html("- **历史耗时**：40 分钟\n\n<b>原文标签</b>")
    assert "<b>历史耗时</b>" in html and "**" not in html
    assert "&lt;b&gt;原文标签&lt;/b&gt;" in html


def test_recognition_gaps_are_placed_in_order_and_clickable():
    lines = [TranscriptLine(0, 1, "甲。"), TranscriptLine(10_000, 2, "乙。"), TranscriptLine(40_000, 1, "丙。")]
    chunks = refinement_chunks(lines)
    anchors = refinement_gap_anchors([(2, "[00:00:30 语音片段识别失败]")], lines, chunks)
    payload = {"paragraphs": [{"source_ids": [1, 2], "text": "甲乙"}, {"source_ids": [3], "text": "丙"}]}
    assert render_refinement(payload, gap_anchors=anchors) == "甲乙\n\n[00:00:30 语音片段识别失败]\n\n丙\n"
    assert "href='ts:30'" in refinement_html("[00:00:30 语音片段识别失败]")


def test_gap_anchors_follow_spoken_lines_through_prepare_transcript():
    gap = TranscriptLine(30_000, 0, "[00:00:30 语音片段识别失败]", route="asr_gap")
    prepared = prepare_transcript([TranscriptLine(0, 1, "甲。"), gap, TranscriptLine(40_000, 1, "乙。")])
    assert prepared.gap_anchors == ((1, "[00:00:30 语音片段识别失败]"),)


def test_dropping_a_greeting_does_not_count_as_a_lost_english_name():
    unit = RefinementUnit(1, 1, "Hi 大家好，今天我们评审 API 网关方案。")
    out = validate_refinement({"paragraphs": [{"source_ids": [1], "text": "今天我们评审 API 网关方案。"}]}, [unit])
    assert out[0]["text"] == "今天我们评审 API 网关方案。"


@pytest.mark.parametrize(
    ("source", "edited"),
    [
        ("Yes，这个方案我同意。", "这个方案我同意。"),  # a stance word stays protected
        ("我觉得不是不可以推进。", "我觉得可以推进。"),  # double negation keeps its hedge
    ],
)
def test_stance_words_and_hedged_negation_stay_protected(source, edited):
    with pytest.raises(RefinementValidationError):
        validate_refinement({"paragraphs": [{"source_ids": [1], "text": edited}]}, [RefinementUnit(1, 1, source)])


# ── speaker review banner ───────────────────────────────────────────────


def test_review_text_follows_the_selected_action_and_reports_issues():
    review = SpeakerReview(groups=2, named=2, unnamed=0, pending_segments=0, conflicts=())
    assert not speaker_review_has_issues(review)
    assert "「整理原文」" in format_speaker_review(review, generate_label="整理原文")
    assert "继续生成纪要" not in format_speaker_review(review, generate_label=None)
    assert speaker_review_has_issues(SpeakerReview(groups=2, named=1, unnamed=1, pending_segments=0, conflicts=()))


# ── Word export ─────────────────────────────────────────────────────────


def test_docx_export_moves_callouts_and_does_not_repeat_the_header(tmp_path: Path):
    out = tmp_path / "纪要.docx"
    write_docx_document(
        out,
        title="周会",
        metadata_rows=[("时间", "2026-12-18 10:00"), ("参会人", "张三、李四")],
        markdown_body=(
            "> 文字稿已更正，纪要需核对。\n\n"
            "# 周会\n\n- 时间：2026-12-18 10:00\n- 参会人：张三、李四\n\n## 决策\n\n- 采用方案 B\n"
        ),
    )
    text = read_docx_text(out)
    assert text.count("周会") == 1
    assert "> " not in text
    assert "文字稿已更正，纪要需核对。" in text
    assert "- 时间：" not in text and "• 时间" not in text


# ── history promotion ───────────────────────────────────────────────────


@pytest.fixture
def promoted(qapp, tmp_path):
    history = HistoryStore(db_path=tmp_path / "h.db")
    history.enqueue(SegmentRecord(
        session_id="dictation-1", seq=0, created_at=1_700_000_000_000,
        raw_text="单人听写转成会议。", source="mic", duration_ms=2000,
        trigger_mode="continuous", model="funasr-nano", captured_at=1_700_000_000_000,
    ))
    assert history.flush(timeout=2.0)
    config = Config(config_dir=tmp_path / "cfg")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    yield controller, history
    controller.shutdown()
    history.close(timeout=2)


def test_promoted_dictation_is_marked_and_not_labelled_unconfirmed(promoted):
    controller, history = promoted
    record = MeetingStore(history).create_meeting_from_sessions(["dictation-1"])
    assert record is not None and controller.store.flush()
    saved = controller.store.get_meeting(record.id)
    assert saved.vad == PROMOTED_DICTATION_VAD and is_promoted_dictation(saved)
    text = controller.transcript_text(record.id)
    assert "单人听写转成会议。" in text and "说话人待确认" not in text


def test_live_meeting_with_unassigned_voices_still_says_unconfirmed(promoted):
    controller, history = promoted
    live = controller.store.create_meeting()
    history.enqueue(SegmentRecord(
        live.id, 1, live.started_at, raw_text="还没分出人。", trigger_mode="meeting", speaker_id=0,
        captured_at=live.started_at,
    ))
    controller.store.end_meeting(live.id, ended_at=live.started_at + 5_000)
    assert controller.store.flush()
    assert not is_promoted_dictation(controller.store.get_meeting(live.id))
    assert "说话人待确认" in controller.transcript_text(live.id)


def test_checkpoint_payload_round_trips_as_json():
    tagged = _tag_checkpoint_speakers({"summary": "王五"}, {1: "王五"}, trusted_existing=False)
    assert json.loads(json.dumps(tagged, ensure_ascii=False))["_speaker_names"] == {"1": "王五"}
