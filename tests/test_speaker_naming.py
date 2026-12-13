"""Source-backed names, ambiguous people, manual overrides and export parity."""
from __future__ import annotations

import json
import sqlite3

import pytest

from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController, MeetingOptions, resolve_capabilities
from sayink.meeting_store import MeetingStore
from sayink.minutes_generator import MinutesResult
from sayink.minutes_prompts import BUILTIN_TEMPLATES, TranscriptLine, get_template, transcript_lines
from sayink.minutes_render import render_markdown
from sayink.speaker_naming import infer_speaker_names
from sayink.ui.meeting_page import MeetingPage


def _lines(*pairs):
    return [TranscriptLine(i * 1000, sid, text) for i, (sid, text) in enumerate(pairs)]


@pytest.mark.parametrize("text,name", [
    ("大家好，我叫张三，负责研发。", "张三"),
    ("你好，我是李明。", "李明"),
    ("我的名字叫欧阳修。", "欧阳修"),
    ("我是王小明，今天汇报。", "王小明"),
    ("我叫Alice。", "Alice"),
    ("My name is Alice Smith.", "Alice Smith"),
    ("Hi, My name is Alice.", "Alice"),
    ("会议刚开始。我的名字是张三。", "张三"),
    ("刚刚是小明在讲话，我是赵一淳。", "赵一淳"),
    ("我是刚刚是那个小明在讲话，我是赵一淳。", "赵一淳"),
    ("我是张三。大家能听到吗？", "张三"),
    ("大家好，我是张三。大家能听到吗？", "张三"),
    ("我做个自我介绍，我叫张三。", "张三"),
])
def test_explicit_self_introduction(text, name):
    assert infer_speaker_names(_lines((2, text), (1, "请开始"))) == {2: name}


def test_overlap_quote_cannot_stay_a_certain_action_owner():
    transcript = "\n".join([
        "[00:00:00] 李明：我叫李明。",
        "[00:00:06] 王芳：我叫王芳。",
        "[00:00:12] 李明（归属待核对）：我负责提交报价。",
    ])
    payload = {
        "summary": "李明负责提交报价。",
        "action_items": [{"task": "提交报价", "owner": "说话人1", "due": "未提及", "ts": "00:00:12"}],
    }
    markdown = render_markdown(
        payload, template=get_template("general"), duration_ms=12_000,
        transcript_text=transcript, speaker_names={1: "李明", 2: "王芳"},
    )
    assert "- [ ] 提交报价 — @待确认 · 未提及 [00:00:12]" in markdown


def test_clear_assignment_keeps_a_certain_action_owner():
    transcript = "[00:00:18] 王芳：报价由李明负责提交。"
    payload = {
        "action_items": [{"task": "提交报价", "owner": "李明", "due": "未提及", "ts": "00:00:18"}],
    }
    markdown = render_markdown(
        payload, template=get_template("general"), duration_ms=20_000,
        transcript_text=transcript, speaker_names={1: "李明", 2: "王芳"},
    )
    assert "- [ ] 提交报价 — @李明 · 未提及 [00:00:18]" in markdown


def test_speaker_review_counts_groups_names_and_pending_lines():
    from sayink.speaker_naming import format_speaker_review, summarize_speakers

    lines = [
        TranscriptLine(0, 1, "我叫张三。"),
        TranscriptLine(1000, 2, "我叫王芳。"),
        TranscriptLine(2000, 3, "还没说名字。"),
        TranscriptLine(3000, 1, "这句重叠。", review="overlap"),
        TranscriptLine(4000, 3, "这句也待核对。", review="unlearnable"),
    ]
    summary = summarize_speakers(lines, {1: "张三", 2: "王芳"})
    assert (summary.groups, summary.named, summary.unnamed, summary.pending_segments) == (3, 2, 1, 2)
    text = format_speaker_review(summary)
    assert "3 位发言人" in text and "已识别姓名 2 人" in text
    assert "待命名 1 人" in text and "归属待核对 2 段" in text


def test_same_introduction_is_explained_as_a_conflict():
    from sayink.speaker_naming import introduction_conflicts

    lines = _lines((1, "我叫李明。"), (2, "我叫李明。"))
    assert introduction_conflicts(lines) == ("李明",)


def test_failed_name_refresh_after_a_text_edit_is_visible(naming, monkeypatch):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。")])
    assert controller.auto_name_speakers(record.id)
    monkeypatch.setattr(controller, "auto_name_speakers", lambda *_args, **_kwargs: False)
    assert controller.save_segment_text(record.id, 0, "我叫李铭。")
    assert record.id in controller.speaker_name_save_failed
    assert controller.speaker_names(record.id).get(1) == "李明"


def test_failed_speaker_name_save_can_be_retried_without_minutes(naming, monkeypatch):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。")])
    monkeypatch.setattr(controller, "auto_name_speakers", lambda *_args, **_kwargs: False)
    assert controller.retry_speaker_names(record.id) is False
    assert record.id in controller.speaker_name_save_failed
    monkeypatch.undo()
    assert controller.retry_speaker_names(record.id) is True
    assert record.id not in controller.speaker_name_save_failed
    assert controller.speaker_names(record.id).get(1) == "李明"


def test_lowercase_english_introduction_stops_at_the_name():
    text = "my name is alice i will prepare the notes"
    assert infer_speaker_names(_lines((2, text))) == {2: "Alice"}


@pytest.mark.parametrize("text,expected", [
    ("MY NAME IS ALICE.", {2: "Alice"}),
    ("my name is deepseek.", {}),
    ("我读一下他的自我介绍，大家好，我叫张三。", {}),
    ("举个例子，大家好，我叫张三。", {}),
    ("例如，我叫张三。", {}),
    ("我做个自我介绍，大家好，我叫张三。", {1: "张三"}),
])
def test_reported_greeting_and_english_case_boundaries(text, expected):
    speaker = 1 if "张三" in text or "自我介绍" in text else 2
    if text.startswith("我做个"):
        speaker = 1
    assert infer_speaker_names(_lines((speaker, text))) == expected


def test_filtered_introduction_stays_a_candidate_until_confirmed():
    from sayink.speaker_naming import introduction_candidates

    lines = _lines((1, "我读一下他的自我介绍，大家好，我叫张三。"))
    assert infer_speaker_names(lines) == {}
    assert introduction_candidates(lines)[1] == ("张三",)


def test_distinguished_same_name_is_not_still_an_unresolved_conflict():
    from sayink.speaker_naming import introduction_conflicts, speaker_intro_conflict

    lines = _lines((1, "我叫李明。"), (2, "我叫李明。"))
    assert introduction_conflicts(lines) == ("李明",)
    names = {1: "李明", 2: "李明（说话人2）"}
    assert introduction_conflicts(lines, names) == ()
    assert speaker_intro_conflict(lines, 2, "李明（说话人2）") == ""


@pytest.mark.parametrize(("statement", "owner", "confirmed"), [
    ("这次不是由李明负责提交报价。", "李明", False),
    ("这次并非李明负责提交报价。", "李明", False),
    ("李明负责收集材料，王芳负责提交报价。", "李明", False),
    ("李明负责收集材料，王芳负责提交报价。", "王芳", True),
    ("请李明确认一下谁来提交报价。", "李明", False),
    ("请李明提醒王芳提交报价。", "李明", False),
    ("提交报价请李明确认人选。", "李明", False),
    ("李明负责提交报价吗", "李明", False),
    ("提交报价由李明负责。", "李明", True),
    ("报价由李明负责提交。大家同意吗？", "李明", True),
    ("请李明提交报价。", "李明", True),
    ("请李明在周五前提交报价。", "李明", True),
    ("我负责提交报价。", "王芳", True),
    ("提交报价交给李明。", "李明", True),
])
def test_only_an_affirmative_clause_linking_the_owner_and_task_confirms_it(statement, owner, confirmed):
    payload = {
        "summary": f"{owner}负责提交报价。",
        "action_items": [{"task": "提交报价", "owner": owner, "ts": "00:00:12"}],
    }
    markdown = render_markdown(
        payload, template=get_template("general"), duration_ms=20_000,
        transcript_text=f"[00:00:12] 李明（归属待核对）：我负责提交报价。\n[00:00:18] 王芳：{statement}",
        speaker_names={1: "李明", 2: "王芳"},
    )
    expected = owner if confirmed else "待确认"
    assert f"提交报价 — @{expected} · 未提及 [00:00:12]" in markdown
    assert ("（归属待核对）" in markdown) is not confirmed


def test_summary_marks_the_disputed_task_even_when_the_model_names_two_different_people():
    payload = {
        "summary": "说话人1负责提交报价。",
        "action_items": [{"task": "提交报价", "owner": "说话人2", "ts": "00:00:12"}],
    }
    markdown = render_markdown(
        payload, template=get_template("general"), duration_ms=20_000,
        transcript_text="[00:00:12] 李明（归属已调整）：我负责提交报价。",
        speaker_names={1: "李明", 2: "王芳"},
    )
    assert "@待确认" in markdown
    assert "李明负责提交报价。（归属待核对）" in markdown


def test_negation_and_questions_do_not_clear_an_uncertain_owner():
    base = "[00:00:12] 李明（归属待核对）：我负责提交报价。"
    payload = {"action_items": [{"task": "提交报价", "owner": "李明", "due": "未提及", "ts": "00:00:12"}]}
    for extra in ("[00:00:18] 李明：我不负责提交报价。", "[00:00:18] 李明：谁负责提交报价？"):
        markdown = render_markdown(
            payload, template=get_template("general"), duration_ms=20_000,
            transcript_text=base + "\n" + extra, speaker_names={1: "李明"},
        )
        assert "- [ ] 提交报价 — @待确认 · 未提及 [00:00:12]" in markdown
    clear = render_markdown(
        payload, template=get_template("general"), duration_ms=20_000,
        transcript_text=base + "\n[00:00:18] 王芳：报价由李明负责提交。",
        speaker_names={1: "李明", 2: "王芳"},
    )
    assert "- [ ] 提交报价 — @李明 · 未提及 [00:00:12]" in clear
    mismatch = render_markdown(
        {"action_items": [{"task": "提交报价", "owner": "王芳", "due": "未提及", "ts": "00:00:12"}]},
        template=get_template("general"), duration_ms=20_000,
        transcript_text=base, speaker_names={1: "李明", 2: "王芳"},
    )
    assert "- [ ] 提交报价 — @待确认 · 未提及 [00:00:12]" in mismatch


@pytest.mark.parametrize("text", [
    "请张三汇报。", "张三，你说一下。", "李明做得不错。", "张三是负责人。",
    "他说我叫张三。", "张三说：我叫李四。", "我叫张三？", "假如我叫张三。",
    "比如我是李明。", "“我叫张三。”", "我叫张三，这是台词。",
    "我是负责研发的。", "我是王总的助理。", "我是王经理。", "我是高兴。",
    "我是张三的同事。", "我是张三还是李四？", "我不是张三。", "我叫张三不对。",
    "我的名字是测试。", "我是明天。",
    "张三说，我叫李四。", "Alice said, My name is Bob.",
    "可能，我叫张三。", "先假定一下，我是李明。",
    "她的邮件写着：大家好，我是张三。",
    "她的邮件写着：各位好，初次见面，我是张三。",
    "她的邮件写着：“各位好。初次见面，我是张三。请多关照。”",
    "他说：我是李四。",
    "我是张三，对吧？",
    "据李四说，我是王五。",
    "Her email wrote: My name is Alice.",
    "I'm ready.", "My name is Assistant.", "我叫DeepSeek。",
    "我读一下他的自我介绍，我叫张三。",
    "举个例子，我叫张三。",
])
def test_mentions_quotes_roles_and_uncertainty_do_not_name_a_speaker(text):
    assert infer_speaker_names(_lines((1, text))) == {}


def test_overlap_cannot_supply_an_automatic_name():
    assert infer_speaker_names([TranscriptLine(0, 1, "我叫张三。", review="overlap")]) == {}


def test_address_followed_by_short_reply_and_participant_list_are_not_identity():
    assert infer_speaker_names(_lines((1, "张三你在吗？"), (2, "在的，我来汇报。"))) == {}


def _reported_recording():
    return [
        TranscriptLine(0, 1, "直到前不久，我去参加了一次线下活动，体验到了一台完全不一样的笔记本。没错，就是我现在手上这台笔记本。"),
        TranscriptLine(8000, 1, "这是AIGC，像U盘Pro是Magic Spark，可以这么介绍。"),
        TranscriptLine(13000, 1, "那以往的Windows笔记本不同，它搭载了M V D R X Spark N文件超级芯片，就搭载了六千一百四十四个酷的核数的blackwear G P U."),
        TranscriptLine(38000, 2, "你好啊，我现在你能识别到我是不一样的声音吗？"),
        TranscriptLine(46000, 2, "我是刚刚是那个小明在讲话，我是赵一淳。"),
        TranscriptLine(57000, 2, "纯是纯净的纯，赵一纯。"),
    ]


def test_reported_recording_uses_explicit_character_spelling_without_naming_previous_voice():
    assert infer_speaker_names(_reported_recording()) == {2: "赵一纯"}


@pytest.mark.parametrize("intro,spelling,expected", [
    ("我是赵一淳。", "纯是纯净的纯，赵一纯。", {1: "赵一纯"}),
    ("我是赵一淳。", "纯净的纯，赵一纯。", {1: "赵一纯"}),
    ("我是赵一淳，纯是纯净的纯，赵一纯。", "", {1: "赵一纯"}),
    ("我叫赵一淳。", "赵一纯。", {}),
    ("我叫赵一淳。", "纯是纯净的纯，赵一淳。", {}),
    ("我叫赵一淳。", "纯是纯净的纯，赵一纯，赵一淳。", {}),
    ("我叫赵一淳。", "纯是纯净的纯，王小明。", {1: "赵一淳"}),
])
def test_spelling_requires_repeated_full_name_and_matching_character(intro, spelling, expected):
    assert infer_speaker_names(_lines((1, intro), (1, spelling))) == expected


def test_spelling_does_not_cross_speakers_intervening_turns_or_long_gaps():
    intro = TranscriptLine(0, 1, "我是赵一淳。")
    clarification = "纯是纯净的纯，赵一纯。"
    assert infer_speaker_names([intro, TranscriptLine(1000, 2, clarification)]) == {1: "赵一淳"}
    assert infer_speaker_names([intro, TranscriptLine(31000, 1, clarification)]) == {}
    assert infer_speaker_names([intro, TranscriptLine(1000, 2, "好的。"), TranscriptLine(2000, 1, clarification)]) == {}


def test_spelling_never_overrides_manual_name_or_hides_other_identity_conflicts():
    lines = _reported_recording()
    assert infer_speaker_names(lines, manual_names={2: "主持人"}) == {}
    assert infer_speaker_names(lines + [TranscriptLine(58000, 2, "我叫王五。")]) == {}
    assert infer_speaker_names(lines + [TranscriptLine(58000, 3, "我是赵一纯。")]) == {}


@pytest.mark.parametrize("pairs", [
    ((1, "我叫张三。"), (1, "我是李四。")),
    ((1, "我叫张三。"), (2, "我是张三。")),
    ((1, "我叫张三，我是李四。"),),
    ((1, "我叫张三。"), (1, "我不叫张三。")),
])
def test_conflicting_identity_does_not_pick_a_winner(pairs):
    assert infer_speaker_names(_lines(*pairs)) == {}


def test_manual_names_and_explicit_number_restore_take_precedence():
    lines = _lines((1, "我叫张三。"), (2, "我叫李四。"), (3, "我是王五。"))
    assert infer_speaker_names(lines, manual_names={1: "主持人", 2: ""}) == {3: "王五"}
    assert infer_speaker_names(lines, manual_names={4: "张三"}) == {2: "李四", 3: "王五"}


@pytest.fixture
def naming(config, tmp_path):
    history = HistoryStore(db_path=tmp_path / "names.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    yield controller, history
    controller.shutdown()
    history.close(timeout=2)


def _meeting(controller, history, *, template_id="general", edited=False, raw=None, polished=None):
    record = controller.store.create_meeting(title="评审", participants="张三、李四、王五")
    for seq, (sid, text) in enumerate(raw or [(1, "我叫张三，今天汇报。"), (2, "李四出差了。"), (3, "我是王五。")]):
        history.enqueue(SegmentRecord(
            record.id, seq, record.started_at + seq * 3000, raw_text=text,
            polished_text=polished or "", speaker_id=sid, trigger_mode="meeting",
            captured_at=record.started_at + seq * 3000,
        ))
    controller.store.end_meeting(record.id, ended_at=record.started_at + 60_000)
    payload = ({"kind": "refine", "paragraphs": [{"source_ids": [1], "text": "说话人1负责。说话人2审核。说话人3补充。"}]}
               if template_id == "refine" else {"summary": "说话人1负责。说话人2审核。说话人3补充。"})
    for markdown in ("旧版说话人1。", "说话人1负责。说话人2审核。说话人3补充。"):
        controller.store.save_notes(record.id, template_id=template_id, model="local", markdown=markdown,
                                    json_payload=json.dumps(payload, ensure_ascii=False), duration_ms=12)
    if edited:
        controller.store.save_user_markdown(record.id, "手写补充：说话人1负责。说话人2审核。说话人3补充。说话人11另有安排。")
    assert controller.store.flush()
    return record


def test_stale_copy_can_review_first_or_mark_the_delivered_text(naming, config, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。"), (1, "我负责提交报价。")])
    assert controller.record_attribution_snapshot(record.id)
    quote = next(seg for seg in controller.store.get_segments(record.id) if "提交报价" in seg.raw_text)
    assert controller.correct_segment_speaker(record.id, quote.seq, 2)
    page = MeetingPage(config, controller)
    page.show_meeting(record.id)
    copied: list[str] = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)

    def choose(label):
        def _exec(box):
            next(button for button in box.buttons() if button.text() == label).click()
            return 0
        return _exec

    monkeypatch.setattr(QMessageBox, "exec", choose("先核对"))
    page._copy_notes()
    assert copied == []
    assert page._tab_transcript.isChecked()

    monkeypatch.setattr(QMessageBox, "exec", choose("仍复制并标明待核对"))
    page._tab_notes.click()
    page._copy_notes()
    assert copied and "待核对" in copied[-1] and "00:00:06" in copied[-1]
    page.deleteLater()


def test_stale_minutes_export_is_marked_and_transcript_export_is_not(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。"), (1, "我负责提交报价。")])
    assert controller.record_attribution_snapshot(record.id)
    quote = next(seg for seg in controller.store.get_segments(record.id) if "提交报价" in seg.raw_text)
    assert controller.correct_segment_speaker(record.id, quote.seq, 2)
    exported = controller.export_markdown(record.id)
    assert "待核对" in exported
    assert "00:00:06" in exported
    transcript = controller.export_transcript_markdown(record.id)
    assert "待核对：文字稿已更正" not in transcript
    assert "王芳：我负责提交报价" in transcript


def test_saved_minutes_reapply_uncertain_owners_when_exported(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (1, "我负责提交报价。")])
    quote = next(seg for seg in controller.store.get_segments(record.id) if "提交报价" in seg.raw_text)
    controller.store.write_segment_speaker_state(record.id, quote.seq, 1, False, "overlap")
    assert controller.store.flush()
    payload = {
        "summary": "李明负责提交报价。",
        "action_items": [{"task": "提交报价", "owner": "李明", "due": "未提及", "ts": "00:00:12"}],
    }
    controller.store.save_notes(
        record.id, template_id="general", model="local",
        markdown="# 旧纪要\n\n## 待办\n- [ ] 提交报价 — @李明 · 未提及 [00:00:12]\n",
        json_payload=json.dumps(payload, ensure_ascii=False), duration_ms=12,
    )
    assert controller.store.flush()
    exported = controller.export_markdown(record.id)
    assert "@待确认" in exported
    assert "归属待核对" in exported


def test_undo_without_a_snapshot_clears_the_only_speaker_change(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。"), (1, "我负责提交报价。")])
    quote = next(seg for seg in controller.store.get_segments(record.id) if "提交报价" in seg.raw_text)
    before = (int(quote.speaker_id), bool(quote.speaker_locked), str(quote.speaker_review or ""))
    assert controller.correct_segment_speaker(record.id, quote.seq, 2)
    assert controller.store.get_notes(record.id).transcript_changed
    assert controller.revert_segment_speaker(record.id, quote.seq, *before, restore_fresh_minutes=True)
    assert not controller.store.get_notes(record.id).transcript_changed


@pytest.mark.parametrize("edited_seq", [1, 2])
def test_legacy_undo_keeps_the_warning_if_text_also_changed(naming, edited_seq):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。"), (1, "我负责提交报价。")])
    quote = controller.store.get_segment(record.id, 2)
    before = (int(quote.speaker_id), bool(quote.speaker_locked), str(quote.speaker_review or ""))
    assert controller.correct_segment_speaker(record.id, 2, 2)
    assert controller.save_segment_text(record.id, edited_seq, "我不负责提交报价。")
    assert controller.revert_segment_speaker(record.id, 2, *before, restore_fresh_minutes=True)
    assert controller.store.get_segment(record.id, edited_seq).corrected_text == "我不负责提交报价。"
    assert controller.store.get_segment(record.id, 2).speaker_id == 1
    assert controller.store.get_notes(record.id).transcript_changed
    assert "待核对" in controller.stale_minutes_banner(record.id)


def test_legacy_undo_cannot_clear_a_different_handwritten_version(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。"), (1, "我负责提交报价。")])
    store = controller.store
    store.save_user_markdown(record.id, "李明提交报价。")
    assert store.flush()
    assert controller.correct_segment_speaker(record.id, 2, 2)
    store.save_user_markdown(record.id, "王芳提交报价。")
    assert store.flush()
    assert controller.revert_segment_speaker(record.id, 2, 1, False, restore_fresh_minutes=True)
    assert store.get_notes(record.id).markdown == "王芳提交报价。"
    assert store.get_notes(record.id).transcript_changed


def test_restoring_the_only_speaker_change_clears_the_stale_minutes_flag(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。"), (1, "我负责提交报价。")])
    assert controller.record_attribution_snapshot(record.id)
    quote = next(seg for seg in controller.store.get_segments(record.id) if "提交报价" in seg.raw_text)
    before = (int(quote.speaker_id), bool(quote.speaker_locked), str(quote.speaker_review or ""))
    assert controller.correct_segment_speaker(record.id, quote.seq, 2)
    assert controller.store.get_notes(record.id).transcript_changed
    assert controller.revert_segment_speaker(record.id, quote.seq, *before)
    assert not controller.store.get_notes(record.id).transcript_changed


def test_saving_a_corrected_introduction_refreshes_an_unlocked_name(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。")])
    assert controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id)[1] == "李明"
    assert controller.save_segment_text(record.id, 0, "我叫李铭。")
    assert controller.speaker_names(record.id).get(1) == "李铭"


def test_locked_name_keeps_the_user_choice_and_reports_the_new_introduction(naming):
    from sayink.speaker_naming import speaker_intro_conflict

    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。")])
    assert controller.auto_name_speakers(record.id)
    assert controller.rename_speaker(record.id, 1, "李明") is not None
    assert controller.save_segment_text(record.id, 0, "我叫李铭。")
    assert controller.speaker_names(record.id).get(1) == "李明"
    lines = transcript_lines(controller.store.get_segments(record.id), record.started_at, prefer_polished=False)
    assert speaker_intro_conflict(lines, 1, "李明") == "李铭"


def test_introduction_spelling_is_not_offered_as_a_glossary_term(naming, config):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我叫李明。"), (2, "我叫王芳。")])
    assert controller.auto_name_speakers(record.id)
    page = MeetingPage(config, controller)
    assert page.apply_segment_correction(record.id, 0, "我叫李铭。")
    assert page.pending_glossary_suggestion is None
    page.deleteLater()


@pytest.mark.parametrize("button_text,expected", [("确认姓名", "张三"), ("驳回并恢复编号", "")])
def test_verify_name_from_its_source(naming, config, monkeypatch, button_text, expected):
    from PyQt6.QtWidgets import QDialog, QLabel, QPushButton

    controller, history = naming
    record = _meeting(controller, history)
    assert controller.auto_name_speakers(record.id)
    page = MeetingPage(config, controller)

    def choose(dialog):
        assert any("我叫张三，今天汇报。" in label.text() for label in dialog.findChildren(QLabel))
        next(b for b in dialog.findChildren(QPushButton) if b.text() == button_text).click()
        return dialog.result()

    monkeypatch.setattr(QDialog, "exec", choose)
    page._prompt_rename_speaker(1, meeting_id=record.id)
    row = next(s for s in controller.store.get_speakers(record.id) if s.speaker_id == 1)
    assert row.name_locked and row.display_name == expected
    assert controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id).get(1, "") == expected
    page.deleteLater()


@pytest.mark.parametrize("template", BUILTIN_TEMPLATES + (get_template("custom", [{"id": "custom", "name": "自定义"}]),), ids=lambda t: t.id)
def test_all_templates_transcript_and_export_share_validated_names(naming, template):
    controller, history = naming
    record = _meeting(controller, history, template_id=template.id)
    raw_before = [(s.raw_text, s.polished_text, s.speaker_id) for s in controller.store.get_segments(record.id)]
    assert controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id) == {1: "张三", 3: "王五"}
    notes = controller.store.get_notes(record.id)
    assert "张三" in notes.markdown and "王五" in notes.markdown and "说话人2" in notes.markdown
    assert notes.previous_markdown == "旧版说话人1。"
    assert not notes.user_edited and notes.model == "local" and notes.duration_ms == 12
    for text in (controller.transcript_text(record.id), controller.export_transcript_markdown(record.id), controller.export_markdown(record.id)):
        assert "张三：我叫张三" in text and "王五：我是王五" in text
        assert "说话人2：李四出差了。" in text
    assert [(s.raw_text, s.polished_text, s.speaker_id) for s in controller.store.get_segments(record.id)] == raw_before
    assert controller.auto_name_speakers(record.id)  # Idempotent; preserve the genuine backup.
    assert controller.store.get_notes(record.id) == notes


def test_preserves_user_edits_backup_and_similar_speaker_numbers(naming):
    controller, history = naming
    record = _meeting(controller, history, edited=True)
    assert controller.auto_name_speakers(record.id)
    notes = controller.store.get_notes(record.id)
    assert notes.markdown == "手写补充：张三负责。说话人2审核。王五补充。说话人11另有安排。"
    assert notes.user_edited and notes.previous_markdown == "旧版说话人1。"
    controller.restore_previous_notes(record.id)
    assert controller.store.get_notes(record.id).markdown == "旧版张三。"


def test_invented_names_in_polishing_or_model_output_are_not_evidence(naming):
    controller, history = naming
    record = _meeting(controller, history, raw=[(1, "我来汇报。")], polished="我叫张三。")
    payload = {"summary": "说话人1汇报。", "speakers": [{"label": "说话人1", "suggested_name": "张三", "evidence_ts": "00:00:00"}]}
    controller._generating_for = record.id
    controller._on_generation_done(MinutesResult(json.dumps(payload), "说话人1汇报。", False, 1, "local", "general"))
    assert controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id) == {}


def test_manual_override_and_reset_survive_later_generation_and_restart(naming, config):
    controller, history = naming
    record = _meeting(controller, history)
    assert controller.auto_name_speakers(record.id)
    controller.rename_speaker(record.id, 1, "主持人")
    controller.rename_speaker(record.id, 3, "")
    assert controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id) == {1: "主持人"}
    assert "主持人负责" in controller.store.get_notes(record.id).markdown
    assert "说话人3补充" in controller.store.get_notes(record.id).markdown
    path = history.db_path
    controller.shutdown()
    history.close(timeout=2)
    reopened = HistoryStore(db_path=path)
    restored = MeetingController(config, reopened, pending_segments=lambda: 0)
    try:
        assert restored.auto_name_speakers(record.id)
        assert restored.speaker_names(record.id) == {1: "主持人"}
        assert next(s for s in restored.store.get_speakers(record.id) if s.speaker_id == 3).name_locked
    finally:
        restored.shutdown()
        reopened.close(timeout=2)


def test_manual_name_collision_withdraws_ambiguous_automatic_label(naming):
    controller, history = naming
    record = _meeting(controller, history)
    assert controller.auto_name_speakers(record.id)
    controller.rename_speaker(record.id, 2, "张三")
    assert controller.speaker_names(record.id) == {2: "张三", 3: "王五"}
    assert "说话人1负责" in controller.store.get_notes(record.id).markdown


def test_failed_notes_write_rolls_back_names_and_prevents_generation(naming, config, monkeypatch):
    controller, history = naming
    record = _meeting(controller, history)
    before = controller.store.get_notes(record.id)
    history.enqueue_write(lambda conn: conn.execute(
        "CREATE TRIGGER fail_names BEFORE UPDATE OF markdown ON meeting_notes "
        "BEGIN SELECT RAISE(ABORT, 'simulate disk failure'); END"
    ))
    assert history.flush()
    assert not controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id) == {}
    assert controller.store.get_notes(record.id) == before
    config.set("llm.api_url", "http://localhost:11434/v1")
    config.set("llm.model_name", "local")
    requests, errors = [], []
    monkeypatch.setattr(controller._generator, "generate", requests.append)
    controller.generation_failed.connect(lambda _mid, error: errors.append(error))
    assert not controller.generate(record.id)
    assert not requests and "名称保存失败" in errors[-1]
    history.enqueue_write(lambda conn: conn.execute("DROP TRIGGER fail_names"))
    assert history.flush()
    assert controller.auto_name_speakers(record.id)


def test_automatic_names_are_isolated_to_one_meeting(naming):
    controller, history = naming
    first = _meeting(controller, history)
    second = _meeting(controller, history, raw=[(1, "我来汇报。")])
    assert controller.auto_name_speakers(first.id)
    assert controller.auto_name_speakers(second.id)
    assert controller.speaker_names(first.id) == {1: "张三", 3: "王五"}
    assert controller.speaker_names(second.id) == {}


def test_correcting_source_turn_recomputes_names_without_rewriting_edited_text(naming):
    controller, history = naming
    record = _meeting(controller, history, edited=True)
    assert controller.auto_name_speakers(record.id)
    # Two introductions now belong to one group: withdraw both automatic names.
    assert controller.correct_segment_speaker(record.id, 2, 1)
    assert controller.speaker_names(record.id) == {}
    notes = controller.store.get_notes(record.id)
    assert notes.user_edited and notes.transcript_changed
    assert "手写补充" in notes.markdown and "说话人1负责" in notes.markdown


@pytest.mark.parametrize("template", BUILTIN_TEMPLATES, ids=lambda t: t.id)
def test_generation_receives_names_before_any_model_call(naming, config, monkeypatch, template):
    controller, history = naming
    record = _meeting(controller, history, template_id=template.id)
    config.set("llm.api_url", "http://localhost:11434/v1")
    config.set("llm.model_name", "local")
    requests = []
    monkeypatch.setattr(controller._generator, "generate", requests.append)
    assert controller.generate(record.id, template_id=template.id)
    assert len(requests) == 1 and requests[0].speaker_names == {1: "张三", 3: "王五"}
    assert controller.speaker_names(record.id) == requests[0].speaker_names


def test_finalize_names_only_after_reclustering(naming, config, monkeypatch):
    controller, history = naming
    options = MeetingOptions()
    caps = resolve_capabilities(config, options, dictation_model_id="funasr-nano")
    record = controller.begin(options, caps)
    history.enqueue(SegmentRecord(record.id, 0, record.started_at, raw_text="我叫张三。", speaker_id=2,
                                  trigger_mode="meeting", captured_at=record.started_at))
    assert history.flush()
    assert not controller.auto_name_speakers(record.id)  # Live groups can still change.
    def recluster(mid):
        controller.store.relabel_segments(mid, {2: 1})
    monkeypatch.setattr(controller, "_apply_recluster", recluster)
    controller.finalize()
    assert controller.speaker_names(record.id) == {1: "张三"}


def test_ui_labels_source_of_name_and_copy_uses_it(naming, config):
    controller, history = naming
    record = _meeting(controller, history)
    assert controller.auto_name_speakers(record.id)
    page = MeetingPage(config, controller)
    try:
        page.show_meeting(record.id)
        plain = page._transcript_view.toPlainText()
        assert "张三" in plain and "原文自报姓名" not in plain and "说话人2" in plain
        assert "姓名来自原文自报" in page._transcript_view.document().find("张三").charFormat().toolTip()
        assert "张三负责" in page._notes_view.toPlainText()
        page._tab_transcript.click()
        assert "点击姓名可命名" in page._content_hint.text()
        page._rename_speaker(1, "主持人")
        assert "主持人" in page._transcript_view.toPlainText() and "手动命名" not in page._transcript_view.toPlainText()
        assert "此姓名由你设置" in page._transcript_view.document().find("主持人").charFormat().toolTip()
    finally:
        page.deleteLater()


def test_reported_recording_updates_notes_transcript_and_visible_copy(naming, config, monkeypatch):
    controller, history = naming
    source = _reported_recording()
    record = controller.store.create_meeting(title="复现姓名释字")
    for seq, line in enumerate(source):
        history.enqueue(SegmentRecord(
            record.id, seq, record.started_at + line.offset_ms, raw_text=line.text,
            speaker_id=line.speaker_id, trigger_mode="meeting", captured_at=record.started_at + line.offset_ms,
        ))
    controller.store.end_meeting(record.id, ended_at=record.started_at + 61_000)
    payload = {"summary": "说话人1介绍产品，说话人2进行声音测试。",
               "speakers": [{"label": "说话人2", "summary": "进行声音测试。", "suggested_name": "赵一淳", "evidence_ts": "00:00:46"}]}
    controller.store.save_notes(record.id, template_id="general", model="offline", json_payload=json.dumps(payload), markdown="说话人2进行声音测试。")
    assert controller.store.flush()
    assert controller.auto_name_speakers(record.id)
    assert controller.speaker_names(record.id) == {2: "赵一纯"}
    notes = controller.store.get_notes(record.id)
    assert "赵一纯进行声音测试" in notes.markdown
    assert "可能是 赵一淳" not in notes.markdown
    copied = []
    monkeypatch.setattr("sayink.ui.meeting_page.copy_text", lambda text: copied.append(text) or True)
    page = MeetingPage(config, controller)
    try:
        page.show()
        page.show_meeting(record.id)
        page._tab_transcript.click()
        assert page._transcript_copy_btn.isVisible() and page._transcript_copy_btn.isEnabled()
        page._transcript_copy_btn.click()
        assert copied == [controller.transcript_text(record.id)]
        assert "[00:00:46] 赵一纯：我是刚刚是那个小明在讲话，我是赵一淳。" in copied[0]
        assert "[00:00:00] 说话人1：" in copied[0]
        assert [s.raw_text for s in controller.store.get_segments(record.id)] == [line.text for line in source]
        assert "赵一纯：" in controller.export_markdown(record.id)
    finally:
        page.deleteLater()


def test_legacy_speaker_table_migrates_without_losing_names(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE meeting_speakers (meeting_id TEXT, speaker_id INTEGER, display_name TEXT DEFAULT '', suggested_name TEXT DEFAULT '', PRIMARY KEY (meeting_id, speaker_id))")
    conn.execute("INSERT INTO meeting_speakers VALUES ('m', 1, '手工姓名', '')")
    conn.commit()
    conn.close()
    history = HistoryStore(db_path=path)
    try:
        row = MeetingStore(history).get_speakers("m")[0]
        assert row.display_name == "手工姓名" and row.name_locked
    finally:
        history.close(timeout=2)


def test_known_display_name_hides_conflicting_model_hint():
    markdown = render_markdown({"speakers": [{"label": "说话人1", "summary": "汇报", "suggested_name": "李四"}]},
                               template=get_template("standup"), speaker_names={1: "张三"})
    assert "张三" in markdown and "李四" not in markdown


@pytest.mark.parametrize("template_id", ["general", "standup", "refine"])
def test_literal_names_in_model_json_follow_later_manual_correction(naming, template_id):
    controller, history = naming
    record = _meeting(controller, history)
    assert controller.auto_name_speakers(record.id)
    payload = {"summary": "张三负责。王五审核。", "speakers": [{"label": "张三", "summary": "张三负责"}],
               "paragraphs": [{"source_ids": [1], "text": "张三负责。王五审核。"}],
               "_speaker_names": {"1": "张三", "3": "王五"}}
    controller.store.save_notes(record.id, template_id=template_id, model="m", json_payload=json.dumps(payload), markdown="张三负责。王五审核。")
    assert controller.store.flush()
    controller.rename_speaker(record.id, 1, "张晓明")
    notes = controller.store.get_notes(record.id)
    assert "张晓明负责" in notes.markdown and "张三负责" not in notes.markdown
    if template_id != "refine":
        assert "参会人：张三、李四、王五" in notes.markdown  # User-entered metadata is independent.
    controller.rename_speaker(record.id, 1, "")
    assert "说话人1负责" in controller.store.get_notes(record.id).markdown


def test_name_swap_is_simultaneous_and_render_does_not_modify_payload():
    payload = {"summary": "张三负责，李四审核。说话人1补充。",
               "_speaker_names": {"1": "张三", "2": "李四"}}
    before = json.dumps(payload)
    markdown = render_markdown(payload, template=get_template("general"), speaker_names={1: "李四", 2: "张三"})
    assert "李四负责，张三审核。李四补充。" in markdown
    assert json.dumps(payload) == before
