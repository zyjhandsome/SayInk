"""Truncation accounting, usage capture, merge bounds and checkpoint retention.

Covers the follow-up to docs/windows-log-analysis-20261202.md: a truncated
reply must report what actually arrived, usage must survive the finish event,
a merge cut off by the output budget must not be rebuilt at the same size, and
a retry with other settings must not erase earlier checkpoints.
"""
import asyncio
import json
import logging
from dataclasses import replace

import httpx
import pytest

from sayink.llm.errors import LLMTruncatedError
from sayink.llm.sse import SSEStreamAccumulator, collect_stream_text, usage_fields
from sayink.llm_transport import completion
from sayink.minutes_generator import MinutesRequest, MinutesWorker, _concat_partials, request_fingerprint
from sayink.minutes_prompts import MeetingContext, TranscriptLine, get_template


def _sse(*objects, done=True):
    body = "".join("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n" for obj in objects)
    return (body + ("data: [DONE]\n\n" if done else "")).encode()


def _delta(content=None, finish=None, **extra):
    delta = dict(extra)
    if content is not None:
        delta["content"] = content
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def _streaming(raw):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=raw)


def _run(handler, **kwargs):
    async def request():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await completion(client, httpx, api_url="https://example.test/v1", api_key="k", model_name="m",
                                    messages=[{"role": "user", "content": "meeting"}], max_tokens=4096,
                                    retry_delay_sec=0, **kwargs)
    return asyncio.run(request())


# -- truncation accounting -------------------------------------------------


@pytest.mark.parametrize("pieces,expected", [
    ([("12345", "length")], 5),
    ([("123", None), ("45", "length")], 5),
    ([("", "length")], 0),
])
def test_sync_truncation_counts_every_received_character(pieces, expected, caplog):
    acc = SSEStreamAccumulator(reject_truncated=True)
    *before, (last_content, last_reason) = pieces
    for content, reason in before:
        acc.feed_piece(content, "", reason)
    with caplog.at_level(logging.WARNING, logger="SayInk"), pytest.raises(LLMTruncatedError) as info:
        acc.feed_piece(last_content, "", last_reason)
    assert info.value.visible_chars == expected
    assert f"visible_chars={expected} " in caplog.text


def test_truncated_tail_is_counted_but_never_published():
    deltas = []
    acc = SSEStreamAccumulator(reject_truncated=True, on_delta=deltas.append)
    acc.feed_piece("123", "", None)
    with pytest.raises(LLMTruncatedError):
        acc.feed_piece("45", "", "length")
    assert deltas == ["123"] and acc.visible_chars == 5


def test_inline_think_is_counted_as_reasoning_when_cut():
    acc = SSEStreamAccumulator(reject_truncated=True)
    with pytest.raises(LLMTruncatedError) as info:
        acc.feed_piece("<think>still thinking", "", "length")
    assert info.value.visible_chars == 0 and info.value.reasoning_only


def test_sync_collector_counts_single_event_cut():
    with pytest.raises(LLMTruncatedError) as info:
        collect_stream_text(_sse(_delta("12345", "length")).decode().splitlines(),
                            is_cancelled=lambda: False, total_timeout=5, reject_truncated=True)
    assert info.value.visible_chars == 5


def test_async_reasoning_only_cut_reports_usage(caplog):
    raw = _sse(
        _delta(reasoning_content="思考" * 10),
        _delta(finish="length"),
        {"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 4096,
                                  "completion_tokens_details": {"reasoning_tokens": 4096}}},
    )
    with caplog.at_level(logging.WARNING, logger="SayInk"), pytest.raises(LLMTruncatedError) as info:
        _run(lambda request: _streaming(raw))
    assert info.value.reasoning_only and info.value.visible_chars == 0
    assert "visible_chars=0 reasoning_chars=20" in caplog.text
    assert "completion_tokens=4096 reasoning_tokens=4096" in caplog.text


def test_reasoning_field_alias_counts_and_keeps_stream_alive():
    statuses = []
    raw = _sse(_delta(reasoning="hidden"), _delta("answer"), _delta(finish="stop"))
    assert _run(lambda request: _streaming(raw), on_status=statuses.append) == "answer"
    assert "模型正在思考…" in statuses


# -- usage -------------------------------------------------------------------


def test_stream_requests_usage_and_logs_it_after_finish(caplog):
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return _streaming(_sse(_delta("ok"), _delta(finish="stop"),
                               {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3}}))

    with caplog.at_level(logging.INFO, logger="SayInk"):
        assert _run(handler, task_tag="abc123") == "ok"
    assert payloads[0]["stream_options"] == {"include_usage": True}
    assert "prompt_tokens=12 completion_tokens=3" in caplog.text
    assert "task=abc123" in caplog.text and "max_tokens=4096 thinking=default" in caplog.text


@pytest.mark.parametrize("message", ["Unrecognized request argument: stream_options", "invalid request"])
def test_gateway_rejecting_usage_option_is_retried_without_it_and_remembered(message):
    payloads, caps = [], {}

    def handler(request):
        payload = json.loads(request.content)
        payloads.append(payload)
        if "stream_options" in payload:
            return httpx.Response(400, json={"error": {"message": message}})
        return _streaming(_sse(_delta("ok"), _delta(finish="stop")))

    assert _run(handler, capabilities=caps) == "ok"
    assert len(payloads) == 2 and caps["stream_usage"] is False and payloads[1]["stream"] is True
    assert _run(handler, capabilities=caps) == "ok" and len(payloads) == 3


def test_missing_trailing_events_do_not_delay_or_fail_the_answer():
    assert _run(lambda request: _streaming(_sse(_delta("ok"), _delta(finish="stop"), done=False))) == "ok"


def test_non_stream_cut_is_logged_with_counts(caplog):
    body = {"choices": [{"message": {"content": "abc", "reasoning_content": "xy"}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 7}}
    with caplog.at_level(logging.WARNING, logger="SayInk"), pytest.raises(LLMTruncatedError) as info:
        _run(lambda request: httpx.Response(200, json=body))
    assert info.value.visible_chars == 3 and info.value.reasoning_chars == 2
    assert "stream=false completion_tokens=7" in caplog.text


def test_usage_fields_ignores_non_numeric_values():
    assert usage_fields({"prompt_tokens": "1", "completion_tokens": True, "total_tokens": 4}) == "total_tokens=4"
    assert usage_fields(None) == ""


# -- minutes merge -------------------------------------------------------------


def _merge_worker(**kwargs):
    request = MinutesRequest(api_url="https://example.test/v1", api_key="", model_name="m",
                             template=get_template("general"), context=MeetingContext(**kwargs),
                             lines=[TranscriptLine(0, 1, "x")], max_output_tokens=1024)
    return MinutesWorker(request)


def _partial(index):
    return {"summary": f"第{index}段" + "内容" * 300, "decisions": [{"text": f"决定{index}", "ts": ""}]}


@pytest.mark.parametrize("limit,expected", [
    # Two-part merges fit: the cut 4-part merge is split once, then the halves merge.
    (600, [1200, 600, 600, 0]),
    # Two-part merges are cut too: keep the sections locally and never resend
    # the concatenated halves as one request of the size that already failed.
    (300, [1200, 600]),
])
def test_truncated_merge_shrinks_groups_instead_of_resending_the_same_size(monkeypatch, limit, expected):
    worker = _merge_worker()
    sizes = []

    async def fake_chat(client, httpx_mod, system, prompt):
        size = prompt.count("内容")
        sizes.append(size)
        if size > limit:
            raise LLMTruncatedError("模型输出被截断", visible_chars=0, reasoning_chars=10)
        return json.dumps({"summary": "合并", "decisions": []})

    monkeypatch.setattr(worker, "_chat", fake_chat)
    worker._merge_cap = 10**9  # Start as permissive as the input-only grouping did.
    result = asyncio.run(worker._merge(None, httpx, [_partial(i) for i in range(4)]))
    assert sizes == expected
    assert result["summary"] and worker._merge_cap < 10**9
    if limit == 300:
        assert {d["text"] for d in result["decisions"]} == {f"决定{i}" for i in range(4)}


def test_merge_fallback_marks_unmerged_private_notes_for_review(monkeypatch):
    worker = _merge_worker(notes_user="补充预算口径")

    async def always_cut(*_args):
        raise LLMTruncatedError("模型输出被截断")

    monkeypatch.setattr(worker, "_chat", always_cut)
    result = asyncio.run(worker._merge(None, httpx, [_partial(1), _partial(2)]))
    assert "补充预算口径（待核对）" in json.dumps(result, ensure_ascii=False)
    assert worker._merge_fallbacks == 1
    assert "（待核对）" in json.dumps(
        _concat_partials([_partial(1)], context=MeetingContext(notes_user="补充预算口径"),
                         template=get_template("general"), mark_unverified=True),
        ensure_ascii=False,
    )


def test_fingerprint_ignores_token_budgets_but_not_model():
    request = _merge_worker().__dict__["_req"]
    baseline = request_fingerprint(request)
    assert request_fingerprint(replace(request, max_output_tokens=8192)) == baseline
    assert request_fingerprint(replace(request, context_window_tokens=65536)) == baseline
    assert request_fingerprint(replace(request, model_name="other")) != baseline


# -- checkpoint retention ------------------------------------------------------


def test_new_settings_keep_earlier_checkpoints_up_to_a_bound(tmp_path):
    from sayink.history_store import HistoryStore
    from sayink.meeting_store import MeetingStore

    history = HistoryStore(db_path=tmp_path / "history.db")
    try:
        store = MeetingStore(history)
        meeting = store.create_meeting()
        assert store.flush()
        for index in range(5):
            store.save_generation_checkpoint(meeting.id, f"fp{index}", "step", f"payload{index}")
        assert store.generation_checkpoints(meeting.id, "fp0") == {}
        assert store.generation_checkpoints(meeting.id, "fp1") == {}
        for index in (2, 3, 4):
            assert store.generation_checkpoints(meeting.id, f"fp{index}") == {"step": f"payload{index}"}
        store.save_generation_checkpoint(meeting.id, "fp2", "step2", "again")
        store.save_generation_checkpoint(meeting.id, "fp5", "step", "newest")
        assert store.generation_checkpoints(meeting.id, "fp3") == {}
        assert store.generation_checkpoints(meeting.id, "fp2") == {"step": "payload2", "step2": "again"}
        store.clear_generation_checkpoints(meeting.id)
        assert store.flush()
        assert store.generation_checkpoints(meeting.id, "fp5") == {}
    finally:
        history.close(timeout=2)


# -- recursive sub-merge user notes & endpoint probe ---------------------------


def test_recursive_submerge_fallback_does_not_duplicate_user_notes_topic(monkeypatch):
    worker = _merge_worker(notes_user="补充预算口径", marks=[(1000, "重点一"), (2000, "重点二")])

    async def always_cut(*_args):
        raise LLMTruncatedError("模型输出被截断")

    monkeypatch.setattr(worker, "_chat", always_cut)
    worker._merge_cap = 10**9
    p0 = {"summary": "第0段" + "内容" * 300, "topics": [{"title": "T0", "points": [{"text": "重点一", "ts": "00:00:01"}]}]}
    p1 = _partial(1)
    p2 = {"summary": "第2段" + "内容" * 300, "topics": [{"title": "T2", "points": [{"text": "重点二", "ts": "00:00:02"}]}]}
    p3 = _partial(3)
    result = asyncio.run(worker._merge(None, httpx, [p0, p1, p2, p3]))
    user_topics = [t for t in result.get("topics", []) if t.get("title") == "用户笔记与标记"]
    assert len(user_topics) == 1
    texts = [p["text"] for p in user_topics[0]["points"]]
    assert texts == ["补充预算口径（待核对）"]


def test_min_unit_refinement_failure_reports_same_model_resume_when_checkpoints_exist():
    from sayink.transcript_refiner import RefinementUnit, RefinementValidationError

    request = MinutesRequest(
        api_url="https://example.test/v1",
        api_key="",
        model_name="m",
        template=get_template("refine"),
        context=MeetingContext(),
        lines=[TranscriptLine(0, 1, "很短的一句话。")],
        checkpoints={"k1": '{"paragraphs":[]}', "k2": '{"split":true}'},
    )
    worker = MinutesWorker(request)
    chunks = [[RefinementUnit(1, 1, "很短的一句话。")]]
    with pytest.raises(RefinementValidationError, match="同模型直接重试可复用") as info:
        asyncio.run(worker._refine_split(
            None, httpx, chunks, 0, "第 1 段", "第 1/1 段", 0, "sp",
            cause=LLMTruncatedError("模型输出被截断", visible_chars=0, reasoning_chars=4096),
        ))
    assert "思考过程" in str(info.value)


@pytest.mark.parametrize("stream_supported", [True, False])
def test_endpoint_probe_accepts_reasoning_only_with_advisory_on_both_paths(monkeypatch, stream_supported):
    from sayink.llm.transport import test_endpoint_connection

    def handler(request):
        body = json.loads(request.content)
        if body.get("stream"):
            if not stream_supported:
                return httpx.Response(400, json={"error": {"message": "stream is not supported"}})
            return _streaming(_sse(_delta(reasoning_content="thinking only"), _delta(finish="length")))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "", "reasoning_content": "thinking only"}, "finish_reason": "length"}],
        })

    orig_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw))
    ok, msg = test_endpoint_connection("https://example.test/v1", "k", "reasoning-m")
    assert ok is True
    assert "连接成功" in msg and "思考" in msg


# -- user-opted disable_thinking with 400/422 auto-fallback -------------------


@pytest.mark.parametrize("err_msg", ["unknown field: thinking", "invalid request"])
def test_force_disabled_thinking_targets_custom_endpoints_and_falls_back_on_400(err_msg, caplog):
    payloads, caps = [], {}

    def handler(request):
        body = json.loads(request.content)
        payloads.append(body)
        if "thinking" in body:
            return httpx.Response(400, json={"error": {"message": err_msg}})
        return _streaming(_sse(_delta("ok"), _delta(finish="stop")))

    with caplog.at_level(logging.INFO, logger="SayInk"):
        assert _run(handler, capabilities=caps, thinking_mode="force_disabled") == "ok"
    assert payloads[0]["thinking"] == {"type": "disabled"}
    assert "thinking" not in payloads[-1]
    assert "thinking=off" in caplog.text
    assert "status=200 request_id= max_tokens=4096 thinking=default" in caplog.text
    assert caps["thinking"] is False
    # Subsequent requests remember the fallback without sending thinking again.
    count_before = len(payloads)
    assert _run(handler, capabilities=caps, thinking_mode="force_disabled") == "ok"
    assert len(payloads) == count_before + 1
    assert "thinking" not in payloads[-1]


def test_disable_thinking_keeps_fingerprint_compatible_for_resume():
    req = _merge_worker().__dict__["_req"]
    assert request_fingerprint(req) == request_fingerprint(replace(req, disable_thinking=True))


def test_audio_overflow_gap_notice_is_distinct_from_asr_failure():
    from sayink.meeting_session import format_asr_gap_notice

    assert "输入溢出" in format_asr_gap_notice(12_000, "audio_overflow")
    assert "识别失败" in format_asr_gap_notice(12_000, "decode timeout")

