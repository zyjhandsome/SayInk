"""F08: overlap review must warn that spoken content may be missing."""

from __future__ import annotations

from pathlib import Path

from sayink.minutes_prompts import TranscriptLine, review_note
from sayink.ui.meeting_views import build_transcript_html


OVERLAP_SAMPLE = Path(__file__).resolve().parents[1] / "docs" / "speaker-walkthrough-20261208" / "media" / "overlap.wav"
CLEAR_SAMPLE = Path(__file__).resolve().parents[1] / "docs" / "speaker-walkthrough-20261208" / "media" / "two-speakers.wav"


def test_overlap_and_clear_reference_samples_are_present():
    assert OVERLAP_SAMPLE.is_file() and OVERLAP_SAMPLE.stat().st_size > 0
    assert CLEAR_SAMPLE.is_file() and CLEAR_SAMPLE.stat().st_size > 0


def test_overlap_with_audio_warns_that_content_may_be_missing():
    html = build_transcript_html(
        [TranscriptLine(16_000, 1, "Thank you for the update.")],
        {1: "Alice"},
        links=True,
        sequences=[7],
        review_by_seq={7: "overlap"},
        playable=True,
    )
    assert "内容可能缺失" in html
    assert "请回听核对" in html
    assert "seek-ms:16000" in html


def test_overlap_without_recording_warns_missing_content_without_asking_to_replay():
    html = build_transcript_html(
        [TranscriptLine(16_000, 1, "Thank you for the update.")],
        {1: "Alice"},
        links=True,
        sequences=[7],
        review_by_seq={7: "overlap"},
        playable=False,
    )
    assert "内容可能缺失" in html
    assert "归属待核对" in html
    assert "本场未保存录音" in html
    assert "请回听核对" not in html


def test_clear_speech_does_not_warn_that_content_may_be_missing():
    html = build_transcript_html(
        [TranscriptLine(16_000, 1, "今天我们先确认时间，再核对演示材料。")],
        {1: "张三"},
        links=True,
        sequences=[7],
        review_by_seq={},
        playable=True,
    )
    assert "内容可能缺失" not in html
    assert "请回听核对" not in html


def test_overlap_export_note_mentions_missing_content():
    assert "内容可能缺失" in review_note("overlap")
    assert "归属待核对" in review_note("overlap")
    assert "内容可能缺失" not in review_note("unlearnable")
    assert review_note("") == ""
