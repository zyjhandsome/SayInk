"""F04: an explicit empty action list must not resurrect cancelled tasks."""

from __future__ import annotations

from sayink.minutes_generator import _preserve_facts


TASK = {"task": "补齐压测报告", "owner": "王敏", "due": "本周五", "ts": "00:00:01"}


def test_explicit_empty_action_items_are_kept():
    merged = _preserve_facts(
        {
            "summary": "会议最后取消补齐压测报告。",
            "decisions": [{"text": "取消补齐压测报告。", "ts": "00:00:35"}],
            "action_items": [],
        },
        [{"action_items": [TASK]}, {"action_items": [], "decisions": [{"text": "取消补齐压测报告。"}]}],
    )
    assert merged["action_items"] == []


def test_missing_action_items_are_backfilled_unless_later_cancelled():
    merged = _preserve_facts(
        {"summary": "merged"},
        [{"action_items": [TASK]}],
    )
    assert [item["task"] for item in merged["action_items"]] == ["补齐压测报告"]

    cancelled = _preserve_facts(
        {"summary": "最终取消补齐压测报告。"},
        [
            {"action_items": [TASK]},
            {
                "summary": "最终决定取消补齐压测报告，不再安排任何人执行。",
                "decisions": [{"text": "取消补齐压测报告。", "ts": "00:00:35"}],
                "action_items": [],
            },
        ],
    )
    assert cancelled["action_items"] == []
