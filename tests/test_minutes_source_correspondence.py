"""F06/F07: cited owner, amount and source time must match the transcript line."""

from __future__ import annotations

from sayink.minutes_pipeline import enforce_minutes_consistency, prepare_transcript
from sayink.minutes_prompts import TranscriptLine, get_template, render_transcript
from sayink.minutes_render import UNVERIFIED_MARK, render_markdown


LINES = [
    TranscriptLine(5_000, 1, "我们开始本周的例会。"),
    TranscriptLine(12_000, 1, "本周五由王敏负责补齐压测报告。"),
    TranscriptLine(35_000, 2, "服务器预算30万元。"),
    TranscriptLine(40_000, 1, "办公预算70万元。"),
]
NAMES = {1: "李明", 2: "王敏"}
TRANSCRIPT = render_transcript(LINES, NAMES)

BAD_PAYLOAD = {
    "title": "核对样本",
    "summary": "确定本周任务和预算。",
    "decisions": [
        {"text": "服务器预算70万元", "source_ids": [3]},
        {"text": "办公预算30万元", "source_ids": [4]},
    ],
    "action_items": [
        {
            "task": "补齐压测报告",
            "owner": "李明",
            "due": "本周五",
            "ts": "00:00:05",
            "source_ids": [2],
        }
    ],
}

GOOD_PAYLOAD = {
    "title": "核对样本",
    "summary": "确定本周任务和预算。",
    "decisions": [
        {"text": "服务器预算30万元", "source_ids": [3]},
        {"text": "办公预算70万元", "source_ids": [4]},
    ],
    "action_items": [
        {
            "task": "补齐压测报告",
            "owner": "王敏",
            "due": "本周五",
            "ts": "00:00:12",
            "source_ids": [2],
        }
    ],
}


def _render(payload: dict) -> str:
    prepared = prepare_transcript(LINES, NAMES)
    enforce_minutes_consistency(payload, prepared=prepared, speaker_names=NAMES)
    return render_markdown(
        payload,
        template=get_template("general"),
        duration_ms=40_000,
        transcript_text=TRANSCRIPT,
        speaker_names=NAMES,
    )


def _action_line(markdown: str) -> str:
    return next(line for line in markdown.splitlines() if "补齐压测报告" in line)


def _decision_line(markdown: str, needle: str) -> str:
    return next(line for line in markdown.splitlines() if needle in line)


def test_wrong_owner_swapped_amounts_and_source_time_are_not_accepted():
    markdown = _render(
        {
            "title": BAD_PAYLOAD["title"],
            "summary": BAD_PAYLOAD["summary"],
            "decisions": [dict(item) for item in BAD_PAYLOAD["decisions"]],
            "action_items": [dict(item) for item in BAD_PAYLOAD["action_items"]],
        }
    )
    action = _action_line(markdown)
    assert "— @李明 ·" not in action
    assert "待确认" in action or "待核对" in action
    assert "[00:00:12]" in action
    assert "[00:00:05]" not in action

    server = _decision_line(markdown, "服务器预算70万元")
    office = _decision_line(markdown, "办公预算30万元")
    assert UNVERIFIED_MARK in server
    assert UNVERIFIED_MARK in office


def test_matching_owner_amounts_and_source_time_stay_unflagged():
    markdown = _render(
        {
            "title": GOOD_PAYLOAD["title"],
            "summary": GOOD_PAYLOAD["summary"],
            "decisions": [dict(item) for item in GOOD_PAYLOAD["decisions"]],
            "action_items": [dict(item) for item in GOOD_PAYLOAD["action_items"]],
        }
    )
    action = _action_line(markdown)
    assert "— @王敏 · 本周五 [00:00:12]" in action
    assert "待确认" not in action
    assert UNVERIFIED_MARK not in action

    server = _decision_line(markdown, "服务器预算30万元")
    office = _decision_line(markdown, "办公预算70万元")
    assert UNVERIFIED_MARK not in server
    assert UNVERIFIED_MARK not in office
    assert "[00:00:35]" in server
    assert "[00:00:40]" in office


def test_source_ids_replace_a_parseable_but_wrong_timestamp():
    payload = {
        "action_items": [
            {
                "task": "补齐压测报告",
                "owner": "王敏",
                "due": "本周五",
                "ts": "00:00:05",
                "source_ids": [2],
            }
        ]
    }
    prepared = prepare_transcript(LINES, NAMES)
    enforce_minutes_consistency(payload, prepared=prepared, speaker_names=NAMES)
    assert payload["action_items"][0]["ts"] == "00:00:12"


def test_amount_without_source_ids_still_uses_the_whole_transcript():
    transcript = (
        "[00:00:10] 说话人1：请王五协助准备压测脚本。\n"
        "[00:00:30] 说话人1：预算两千五百元，吞吐提升百分之三十，三月五日完成。"
    )
    markdown = render_markdown(
        {
            "decisions": [{"text": "预算控制在 2500元，提升 30% 吞吐", "ts": "00:00:10"}],
        },
        template=get_template("general"),
        duration_ms=120_000,
        transcript_text=transcript,
        speaker_names={1: "张三"},
    )
    assert "- 预算控制在 2500元，提升 30% 吞吐 [00:00:10]" in markdown
    assert UNVERIFIED_MARK not in markdown
