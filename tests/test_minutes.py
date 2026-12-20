"""Minutes pipeline: prompts, chunking, JSON extraction, Markdown rendering
guardrails and the generator's single / map-reduce / fallback flows."""

from __future__ import annotations

import json

import httpx
import pytest

from sayink.history_store import SegmentRecord
from sayink.minutes_generator import MinutesRequest, MinutesWorker, _concat_partials
from sayink.minutes_prompts import (
    ALL_SECTIONS,
    BUILTIN_TEMPLATES,
    GENERAL_TEMPLATE_ID,
    MeetingContext,
    TranscriptLine,
    build_markdown_system_prompt,
    build_system_prompt,
    build_user_prompt,
    chunk_transcript_with_spans,
    format_srt_timestamp,
    format_timestamp,
    render_srt,
    get_template,
    list_templates,
    parse_timestamp,
    render_transcript,
    segment_offset_ms,
    transcript_lines,
)
from sayink.minutes_render import (
    EMPTY_SECTION_TEXT,
    UNVERIFIED_MARK,
    apply_speaker_names,
    extract_json,
    flag_unverified,
    render_markdown,
    replace_names_in_markdown,
)
from sayink.transcript_refiner import (
    REFINE_SYSTEM_PROMPT, RefinementReadabilityError, RefinementValidationError, RefinementUnit, _CLAUSE_RESTART,
    refinement_chunks, refinement_user_prompt, render_refinement, restore_blank_paragraphs, validate_refinement,
)


def _seg(seq, text, *, created_at, duration_ms=2000, captured_at=0, speaker_id=1, polished=""):
    return SegmentRecord(
        session_id="m", seq=seq, created_at=created_at, raw_text=text, polished_text=polished,
        duration_ms=duration_ms, trigger_mode="meeting", speaker_id=speaker_id, captured_at=captured_at,
    )


class TestTimestamps:
    def test_format_and_parse_round_trip(self):
        assert format_timestamp(0) == "00:00:00"
        assert format_timestamp(3_723_000) == "01:02:03"
        assert parse_timestamp("01:02:03") == 3_723_000
        assert parse_timestamp("1:02:03") == 3_723_000
        assert parse_timestamp("01:62:03") is None
        assert parse_timestamp("abc") is None
        assert parse_timestamp(None) is None

    def test_segment_offset_prefers_captured_at(self):
        assert segment_offset_ms(_seg(0, "a", created_at=10_000, captured_at=7_500), 5_000) == 2_500

    def test_segment_offset_falls_back_for_old_rows(self):
        # created_at is when recognition finished: back off by the clip length.
        assert segment_offset_ms(_seg(0, "a", created_at=10_000, duration_ms=2_000), 5_000) == 3_000
        assert segment_offset_ms(_seg(0, "a", created_at=4_000, duration_ms=2_000), 5_000) == 0


class TestTranscript:
    def test_lines_prefer_polished_and_skip_empty(self):
        segs = [
            _seg(0, "原始", created_at=1000, captured_at=500, polished="润色"),
            _seg(1, "   ", created_at=2000),
            _seg(2, "第二句", created_at=3000, captured_at=2500, speaker_id=2),
        ]
        lines = transcript_lines(segs, 0)
        assert [l.text for l in lines] == ["润色", "第二句"]
        text = render_transcript(lines, {2: "李四"})
        assert text == "[00:00:00] 说话人1：润色\n[00:00:02] 李四：第二句"
        raw = render_transcript(transcript_lines(segs, 0, prefer_polished=False))
        assert raw.startswith("[00:00:00] 说话人1：原始\n")

    def test_srt_uses_duration_and_falls_back_to_the_next_cue(self):
        assert format_srt_timestamp(3_723_456) == "01:02:03,456"
        lines = transcript_lines(
            [
                _seg(0, "第一句", created_at=5_000, captured_at=1_000, duration_ms=1500),
                _seg(1, "第二句", created_at=8_000, captured_at=4_000, duration_ms=0),
                _seg(2, "第三句", created_at=12_000, captured_at=9_000, duration_ms=2000, speaker_id=2),
            ],
            0,
        )
        srt = render_srt(lines, {2: "李四"})
        assert "1\n00:00:01,000 --> 00:00:02,500\n说话人1：第一句" in srt
        assert "2\n00:00:04,000 --> 00:00:09,000\n说话人1：第二句" in srt
        assert "3\n00:00:09,000 --> 00:00:11,000\n李四：第三句" in srt
        assert render_srt([]) == ""

    def test_chunk_transcript_splits_at_lines(self):
        lines = [TranscriptLine(i * 1000, 1, "字" * 50) for i in range(10)]
        chunks = [c[0] for c in chunk_transcript_with_spans(lines, None, max_chars=200)]
        assert len(chunks) > 1
        assert all(len(c) <= 200 for c in chunks)
        assert "\n".join(chunks).count("\n") == 9
        pieces = [c[0] for c in chunk_transcript_with_spans([TranscriptLine(0, 1, "x" * 500)], None, max_chars=100)]
        assert len(pieces) > 1 and all(len(piece) <= 100 for piece in pieces)
        assert "".join(piece.split("：", 1)[1] for piece in pieces) == "x" * 500


class TestTemplatesAndPrompts:
    def test_builtin_templates(self):
        ids = [t.id for t in BUILTIN_TEMPLATES]
        assert ids[0] == GENERAL_TEMPLATE_ID
        assert len(ids) == 6
        assert get_template("nonexistent").id == GENERAL_TEMPLATE_ID
        assert get_template("standup").sections[0] == "summary"
        assert get_template(GENERAL_TEMPLATE_ID).sections == ALL_SECTIONS

    def test_custom_template(self):
        custom = [{"id": "mine", "name": "我的", "focus": "只要待办", "sections": ["action_items", "bogus"]}]
        t = get_template("mine", custom)
        assert t.name == "我的" and not t.builtin
        assert t.sections == ("action_items",)
        assert [t.id for t in list_templates(custom)][-1] == "mine"

    def test_system_prompt_mentions_rules_schema_and_focus(self):
        t = get_template(GENERAL_TEMPLATE_ID)
        prompt = build_system_prompt(t, output_language="zh")
        assert "不编造" in prompt
        assert '"action_items"' in prompt
        assert t.focus in prompt
        assert "用中文撰写" in prompt
        assert "write the minutes in English" in build_system_prompt(t, output_language="en")
        md = build_markdown_system_prompt(t)
        assert "## 待办" in md and "- [ ]" in md

    def test_user_prompt_includes_marks_notes_and_glossary(self):
        ctx = MeetingContext(
            title="周会", participants="张三, 李四", agenda="进度", notes_user="记得问预算",
            marks=[(65_000, "重点"), (120_000, "")], glossary_terms=["SayInk"],
        )
        prompt = build_user_prompt(ctx, "[00:00:01] 说话人1：你好", chunk_label="第 1/2 段")
        assert "标题：周会" in prompt
        assert "[00:01:05] 标记：重点" in prompt
        assert "[00:02:00] 标记" in prompt
        assert "记得问预算" in prompt
        assert "SayInk" in prompt
        assert "文字稿（第 1/2 段）：" in prompt
        assert prompt.endswith("[00:00:01] 说话人1：你好")
        assert "（无）" in build_user_prompt(MeetingContext(), "x")


class TestExtractJson:
    def test_plain_fenced_and_embedded(self):
        assert extract_json('{"a": 1}') == {"a": 1}
        assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
        assert extract_json('好的，这是结果：{"a": {"b": "}"}} 谢谢') == {"a": {"b": "}"}}
        assert extract_json("[1, 2]") is None
        assert extract_json("没有 JSON") is None
        assert extract_json("") is None
        assert extract_json("{broken") is None

    def test_absurdly_nested_brackets_are_treated_as_not_json(self):
        # json.loads raises RecursionError (not ValueError) here; a broken
        # endpoint must not take the minutes worker down.
        nested = '{"a":' + "[" * 5000 + "]" * 5000 + "}"
        assert extract_json(nested) is None
        assert extract_json("前言 " + nested + " 后记") is None


class TestValidateMinutes:
    def test_nulls_where_the_prompt_asked_for_empty_values_are_normalised(self):
        from sayink.minutes_validation import validate_minutes

        payload = {
            "title": None,
            "summary": "结论先行。",
            "decisions": [{"text": None}, {"text": "采用方案 B", "owner": None}],
            "action_items": None,
            "speakers": [{"label": "说话人1", "summary": ""}],
            "topics": [{"title": None, "points": None}, {"title": "进度", "points": [{"text": None}, {"text": "按期"}]}],
        }
        out = validate_minutes(payload)
        assert out["title"] == ""
        assert out["decisions"] == [{"text": "采用方案 B", "owner": ""}]
        assert out["action_items"] == []
        # A speaker without a summary is still a speaker.
        assert out["speakers"] == [{"label": "说话人1", "summary": ""}]
        assert out["topics"] == [{"title": "进度", "points": [{"text": "按期"}]}]

    def test_wrong_types_and_empty_documents_still_reject(self):
        from sayink.minutes_validation import validate_minutes
        from sayink.text_polisher import LLMResponseError

        with pytest.raises(LLMResponseError):
            validate_minutes({"summary": ["列表"]})
        with pytest.raises(LLMResponseError):
            validate_minutes({"decisions": "不是列表"})
        with pytest.raises(LLMResponseError):
            validate_minutes({"decisions": [{"text": 12}]})
        with pytest.raises(LLMResponseError, match="为空"):
            validate_minutes({"title": "x", "decisions": [{"text": None}]})


class TestSplitChunk:
    def test_mid_line_cut_keeps_the_prefix_of_the_line_being_cut(self):
        from sayink.minutes_generator import _split_chunk

        text = "[00:00:01] 说话人1：短句。\n[00:00:02] 说话人2：" + "甲" * 60 + "乙" * 60
        left, right = _split_chunk(text)
        assert left + right.replace("[00:00:02] 说话人2：", "", 1) == text
        assert right.startswith("[00:00:02] 说话人2：甲")
        assert "说话人1" not in right

    def test_newline_split_is_preferred(self):
        from sayink.minutes_generator import _split_chunk

        text = "\n".join(f"[00:00:0{i}] 说话人{i}：内容{i}" for i in range(1, 7))
        left, right = _split_chunk(text)
        assert left.endswith("内容2") and right.startswith("[00:00:03] 说话人3")
        assert left + "\n" + right == text


class TestRender:
    def _payload(self):
        return {
            "title": "产品周会",
            "summary": "讨论了上线窗口。",
            "topics": [{"title": "上线", "points": [{"text": "说话人2 建议周三上线", "ts": "00:05:00"}]}],
            "decisions": [{"text": "周三上线", "ts": "00:06:00"}, {"text": "预算加 20万", "ts": "09:00:00"}],
            "action_items": [
                {"task": "写发布说明", "owner": "说话人2", "due": "周三", "ts": "00:07:00"},
                {"task": "", "owner": "x"},
                {"task": "订会议室", "owner": "", "due": "", "ts": "bad"},
            ],
            "open_questions": [{"text": "灰度比例未定", "ts": "00:08:00"}],
            "chapters": [{"start": "00:00:00", "end": "00:10:00", "title": "开场", "summary": "寒暄"}],
            "speakers": [
                {"label": "说话人1", "summary": "主持", "suggested_name": "张三", "evidence_ts": "00:00:10"},
                {"label": "说话人2", "summary": "汇报", "suggested_name": None},
            ],
        }

    def test_full_render_with_names_and_guardrails(self):
        transcript = "[00:05:00] 说话人2：建议周三上线\n[00:06:00] 说话人1：那就周三"
        md = render_markdown(
            self._payload(),
            template=get_template(GENERAL_TEMPLATE_ID),
            duration_ms=600_000,
            transcript_text=transcript,
            speaker_names={2: "李四"},
            meta_lines=["时间：2026-10-17 10:00", "时长：00:10:00"],
        )
        assert md.startswith("# 产品周会\n\n- 时间：2026-10-17 10:00\n- 时长：00:10:00\n")
        assert "## 摘要\n讨论了上线窗口。" in md
        assert "### 上线\n- 李四 建议周三上线 [00:05:00]" in md
        # Decision timestamp beyond meeting length dropped; 20万 not in transcript → 待核对.
        assert "- 周三上线 [00:06:00]" in md
        assert f"- 预算加 20万{UNVERIFIED_MARK}\n" in md
        assert "- [ ] 写发布说明 — @李四 · 周三 [00:07:00]" in md
        assert "- [ ] 订会议室 — @未指定 · 未提及\n" in md
        assert "- 灰度比例未定 [00:08:00]" in md
        assert "- [00:00:00] – [00:10:00] **开场**：寒暄" in md
        assert "- **说话人1**（可能是 张三 [00:00:10]）：主持" in md
        assert "- **李四**：汇报" in md
        assert md.endswith("\n")

    def test_missing_sections_render_placeholder_and_template_limits_sections(self):
        md = render_markdown({}, template=get_template(GENERAL_TEMPLATE_ID), title_fallback="备用标题")
        assert md.startswith("# 备用标题\n")
        assert md.count(EMPTY_SECTION_TEXT) == len(ALL_SECTIONS)
        md = render_markdown(None, template=get_template("standup"))
        assert "## 决策" not in md and "## 每人进展" in md

    def test_one_on_one_chapter_names_match_the_blurb(self):
        from sayink.minutes_prompts import describe_template, section_title

        template = get_template("one_on_one")
        described = describe_template(template)
        assert "话题与对方关切" in described
        assert "双方承诺" in described
        assert "下次跟进" in described
        assert "议题要点" not in described
        assert section_title(template, "action_items") == "双方承诺"
        assert "双方承诺" in build_system_prompt(template)

    def test_flag_unverified(self):
        assert flag_unverified("3月1日上线", "我们 3 月 1 日 上线") == "3月1日上线"
        assert flag_unverified("3月1日上线", "周三上线") == "3月1日上线" + UNVERIFIED_MARK
        assert flag_unverified("周三上线", "") == "周三上线"
        assert flag_unverified("没有数字", "任何") == "没有数字"

    def test_apply_speaker_names_and_replace(self):
        assert apply_speaker_names("说话人1 和 说话人 2 讨论", {1: "张三"}) == "张三 和 说话人 2 讨论"
        assert apply_speaker_names("x", None) == "x"
        text, n = replace_names_in_markdown("说话人1 说，说话人1 做", "说话人1", "张三")
        assert text == "张三 说，张三 做" and n == 2
        assert replace_names_in_markdown("a", "a", "a") == ("a", 0)

    def test_concat_partials(self):
        merged = _concat_partials([
            {"title": "T", "summary": "A", "decisions": [{"text": "d1"}]},
            {"summary": "B", "decisions": [{"text": "d2"}], "speakers": "bad"},
        ])
        assert merged["title"] == "T"
        assert merged["summary"] == "A\n\nB"
        assert [d["text"] for d in merged["decisions"]] == ["d1", "d2"]
        assert merged["speakers"] == []


# ── generator with real HTTPX and an offline transport ─────────────────────


class _Timeout(httpx.ReadTimeout):
    pass


@pytest.fixture
def fake_httpx(monkeypatch):
    calls: list[dict] = []
    script: list = []

    def respond(request):
        payload = json.loads(request.content)
        calls.append({"url": str(request.url), "headers": dict(request.headers), "payload": payload})
        # Preserve the existing assertions' canonical header spelling.
        if "authorization" in request.headers:
            calls[-1]["headers"]["Authorization"] = request.headers["authorization"]
        item = fake.responder(payload) if fake.responder else script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx.Response):
            return item
        status, content, finish = 200, item, "stop"
        if isinstance(item, tuple):
            status, content = item[:2]
            finish = item[2] if len(item) > 2 else "stop"
        if status >= 400:
            return httpx.Response(status, json={"error": {"message": content}})
        events = [
            {"choices": [{"delta": {"content": content}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": finish}]},
        ]
        body = "".join("data: " + json.dumps(event, ensure_ascii=False) + "\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr("sayink.minutes_generator._RETRY_DELAY_SEC", 0.0)
    from types import SimpleNamespace
    fake = SimpleNamespace(calls=calls, script=script, responder=None)
    return fake


def _request(lines=None, **overrides):
    lines = lines if lines is not None else [TranscriptLine(1000, 1, "大家好"), TranscriptLine(5000, 2, "开始吧")]
    kwargs = dict(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="gpt-x",
        template=get_template(GENERAL_TEMPLATE_ID),
        context=MeetingContext(title="周会"),
        lines=lines,
        duration_ms=60_000,
        title_fallback="周会",
    )
    kwargs.update(overrides)
    return MinutesRequest(**kwargs)


def _run(worker):
    results, errors, progress = [], [], []
    worker.finished_ok.connect(results.append)
    worker.error.connect(errors.append)
    worker.progress.connect(progress.append)
    worker.run()
    return results, errors, progress


class TestMinutesWorker:
    def test_direct_mode_reaches_the_async_http_client(self, monkeypatch):
        options = []

        class StopAfterConnect(Exception):
            pass

        class Client:
            async def __aenter__(self):
                raise StopAfterConnect()

            async def __aexit__(self, *_args):
                pass

        def capture(**kwargs):
            options.append(kwargs)
            return Client()

        monkeypatch.setattr(httpx, "AsyncClient", capture)
        worker = MinutesWorker(_request(proxy_mode="direct"))
        coroutine = worker._run_pipeline(httpx, 0)
        with pytest.raises(StopAfterConnect):
            coroutine.send(None)
        assert options[0]["trust_env"] is False

    def test_system_mode_private_host_does_not_trust_the_environment(self, monkeypatch):
        options = []

        class StopAfterConnect(Exception):
            pass

        class Client:
            async def __aenter__(self):
                raise StopAfterConnect()

            async def __aexit__(self, *_args):
                pass

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: options.append(kwargs) or Client())
        worker = MinutesWorker(_request(api_url="http://10.1.2.3/v1", proxy_mode="system"))
        coroutine = worker._run_pipeline(httpx, 0)
        with pytest.raises(StopAfterConnect):
            coroutine.send(None)
        assert options[0]["trust_env"] is False

    def test_system_mode_suffix_does_not_trust_the_environment(self, monkeypatch):
        options = []

        class StopAfterConnect(Exception):
            pass

        class Client:
            async def __aenter__(self):
                raise StopAfterConnect()

            async def __aexit__(self, *_args):
                pass

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: options.append(kwargs) or Client())
        worker = MinutesWorker(_request(
            api_url="https://llm.example.internal/v1",
            proxy_mode="system",
            proxy_bypass_suffixes=".example.internal",
        ))
        coroutine = worker._run_pipeline(httpx, 0)
        with pytest.raises(StopAfterConnect):
            coroutine.send(None)
        assert options[0]["trust_env"] is False

    def test_system_mode_public_host_trusts_the_environment(self, monkeypatch):
        options = []

        class StopAfterConnect(Exception):
            pass

        class Client:
            async def __aenter__(self):
                raise StopAfterConnect()

            async def __aexit__(self, *_args):
                pass

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: options.append(kwargs) or Client())
        worker = MinutesWorker(_request(proxy_mode="system"))
        coroutine = worker._run_pipeline(httpx, 0)
        with pytest.raises(StopAfterConnect):
            coroutine.send(None)
        assert options[0]["trust_env"] is True

    @pytest.mark.parametrize("script, transient", [
        ([(503, "busy"), (503, "busy")], True),
        ([(429, "rate limited"), (429, "rate limited")], True),
        ([httpx.ConnectError("down"), httpx.ConnectError("down")], True),
        ([(429, "insufficient balance")], False),
        ([(401, "invalid api key")], False),
        (["not JSON", "please retry later"], False),
    ])
    def test_failure_says_whether_a_later_retry_can_help(self, fake_httpx, script, transient):
        fake_httpx.script.extend(script)
        worker = MinutesWorker(_request())
        results, errors, _ = _run(worker)
        assert not results and errors
        assert worker.transient_failure is transient

    def test_total_deadline_is_a_transient_failure(self, fake_httpx, monkeypatch):
        from sayink.llm_transport import LLMDeadlineError

        async def deadline(*_args, **_kwargs):
            raise LLMDeadlineError("模型响应超时，已完成的分段可在重试时继续使用")

        monkeypatch.setattr("sayink.minutes_generator.completion", deadline)
        worker = MinutesWorker(_request())
        results, errors, _ = _run(worker)
        assert not results and "超时" in errors[0]
        assert worker.transient_failure is True

    def test_known_names_are_recorded_as_owned_metadata(self, fake_httpx):
        fake_httpx.script.append(json.dumps({"summary": "张三负责发布。", "_speaker_names": {"9": "猜测姓名"}}))
        results, errors, _ = _run(MinutesWorker(_request(speaker_names={1: "张三"})))
        assert errors == []
        payload = json.loads(results[0].json_payload)
        assert payload["_speaker_names"] == {"1": "张三"}
        assert "张三负责发布" in results[0].markdown

    def test_markdown_fallback_uses_the_same_known_names(self, fake_httpx):
        fake_httpx.script.extend(["not JSON", "# 周会\n\n## 摘要\n说话人1负责发布，稍后验证。"])
        results, errors, _ = _run(MinutesWorker(_request(speaker_names={1: "张三"})))
        assert errors == [] and not results[0].json_payload
        assert "张三负责发布" in results[0].markdown
        assert "说话人1" not in results[0].markdown

    def test_single_request_json(self, fake_httpx):
        fake_httpx.script.append(json.dumps({"title": "周会", "summary": "一切顺利", "decisions": [{"text": "继续", "ts": "00:00:05"}]}))
        results, errors, _ = _run(MinutesWorker(_request()))
        assert errors == []
        res = results[0]
        assert res.chunked is False
        assert json.loads(res.json_payload)["summary"] == "一切顺利"
        assert "## 摘要\n一切顺利" in res.markdown
        assert "- 继续 [00:00:05]" in res.markdown
        assert res.model == "gpt-x" and res.template_id == GENERAL_TEMPLATE_ID
        call = fake_httpx.calls[0]
        assert call["url"] == "https://api.example.com/v1/chat/completions"
        assert call["headers"]["Authorization"] == "Bearer k"
        assert call["payload"]["messages"][1]["content"].endswith("[00:00:05] 说话人2：开始吧")

    def test_non_json_falls_back_to_markdown_prompt(self, fake_httpx):
        fake_httpx.script.extend(["这不是 JSON", "# 周会\n\n## 摘要\n顺利"])
        results, errors, progress = _run(MinutesWorker(_request()))
        assert errors == []
        assert results[0].json_payload == ""
        assert results[0].markdown == "# 周会\n\n## 摘要\n顺利\n"
        assert any("Markdown" in p for p in progress)
        assert "## 摘要" in fake_httpx.calls[1]["payload"]["messages"][0]["content"]

    @staticmethod
    def _long_lines():
        lines = [TranscriptLine(i * 1000, 1 + i % 2, "内容" * 30) for i in range(40)]
        n_chunks = len(chunk_transcript_with_spans(lines, {}, max_chars=1000))
        assert n_chunks >= 3
        return lines, n_chunks

    def test_map_reduce_for_long_transcripts(self, fake_httpx):
        lines, n = self._long_lines()
        part = {"summary": "部分", "decisions": [{"text": "d", "ts": "00:00:01"}]}
        fake_httpx.script.extend([json.dumps(part)] * n)
        fake_httpx.script.append(json.dumps({"title": "合并", "summary": "总", "decisions": [{"text": "d", "ts": "00:00:01"}]}))
        results, errors, progress = _run(MinutesWorker(_request(lines, chunk_chars=1000)))
        assert errors == []
        res = results[0]
        assert res.chunked is True
        assert "# 合并" in res.markdown
        assert len(fake_httpx.calls) == n + 1
        assert f"中间纪要 1/{n}" in fake_httpx.calls[-1]["payload"]["messages"][1]["content"]
        assert f"第 1/{n} 段" in fake_httpx.calls[0]["payload"]["messages"][1]["content"]
        assert any("合并" in p for p in progress)

    def test_merge_without_json_concatenates_partials(self, fake_httpx):
        lines, n = self._long_lines()
        fake_httpx.script.extend([json.dumps({"summary": chr(ord("A") + i)}) for i in range(n)])
        fake_httpx.script.append("不是 JSON")
        results, errors, _ = _run(MinutesWorker(_request(lines, chunk_chars=1000)))
        assert errors == []
        assert "A\n\nB\n\nC" in results[0].markdown

    def test_chunk_returning_non_json_is_an_error(self, fake_httpx):
        lines = [TranscriptLine(i * 1000, 1, "内容" * 30) for i in range(40)]
        fake_httpx.script.extend([json.dumps({"summary": "A"}), "坏掉了", "坏掉了"])
        results, errors, _ = _run(MinutesWorker(_request(lines, chunk_chars=1000)))
        assert results == [] and "第 2/" in errors[0]

    def test_non_http_url_rejected_without_network(self, fake_httpx):
        results, errors, _ = _run(MinutesWorker(_request(api_url="ftp://api.example.com/v1")))
        assert results == [] and "http://" in errors[0]
        assert fake_httpx.calls == []

    def test_public_http_rejected_while_bypass_suffix_allows_intranet_http(self, fake_httpx):
        from sayink.text_polisher import PUBLIC_HTTP_ERROR

        results, errors, _ = _run(MinutesWorker(_request(api_url="http://api.example.com/v1")))
        assert results == [] and errors == [PUBLIC_HTTP_ERROR]
        assert fake_httpx.calls == []

        fake_httpx.script.append(json.dumps({"title": "内网纪要", "summary": "内网成功"}))
        results, errors, _ = _run(
            MinutesWorker(
                _request(
                    api_url="http://llm.corp.internal/v1",
                    proxy_bypass_suffixes=".corp.internal",
                )
            )
        )
        assert errors == []
        assert len(results) == 1 and "内网成功" in results[0].markdown
        assert len(fake_httpx.calls) == 1

    def test_empty_transcript(self, fake_httpx):
        results, errors, _ = _run(MinutesWorker(_request(lines=[])))
        assert results == [] and "文字稿为空" in errors[0]

    def test_timeout_and_http_errors(self, fake_httpx):
        fake_httpx.script.extend([_Timeout("timeout"), _Timeout("timeout")])
        _, errors, _ = _run(MinutesWorker(_request()))
        assert "超时" in errors[0]
        fake_httpx.script.append((401, ""))
        _, errors, _ = _run(MinutesWorker(_request()))
        assert "HTTP 401" in errors[0]

    def test_gateway_error_is_retried_once(self, fake_httpx):
        fake_httpx.script.extend([(503, ""), json.dumps({"summary": "ok"})])
        results, errors, _ = _run(MinutesWorker(_request()))
        assert errors == [] and len(fake_httpx.calls) == 2
        assert "ok" in results[0].markdown

    @pytest.mark.parametrize("template", BUILTIN_TEMPLATES, ids=lambda template: template.id)
    def test_recovered_retry_status_is_cleared_before_preview(self, fake_httpx, template):
        lines = [TranscriptLine(0, 1, "本周已经确认完成验收。")]
        body = (_refined(refinement_chunks(lines)[0]) if template.is_refinement
                else json.dumps({"summary": "本周已经确认完成验收。"}))
        fake_httpx.script.extend([_Timeout("timeout"), body])
        worker = MinutesWorker(_request(lines, template=template))
        latest, preview_statuses = [""], []
        worker.progress.connect(lambda text: latest.__setitem__(0, text))
        worker.preview.connect(lambda text: preview_statuses.append(latest[0]) if text else None)

        results, errors, progress = _run(worker)

        assert not errors and len(results) == 1 and len(fake_httpx.calls) == 2
        assert any("重试" in text for text in progress)
        assert preview_statuses and all("重试" not in text for text in preview_statuses)
        assert "重试" not in progress[-1]

    def test_cancel_suppresses_output(self, fake_httpx):
        fake_httpx.script.append(json.dumps({"summary": "ok"}))
        worker = MinutesWorker(_request())
        worker.cancel()
        results, errors, _ = _run(worker)
        assert results == [] and errors == []


def _refined(units, text=None):
    if text is not None:
        paragraphs = [{"source_ids": [u.source_id for u in units], "text": text}]
    else:
        paragraphs = [{"source_ids": [u.source_id], "text": u.text} for u in units]
    return json.dumps({"paragraphs": paragraphs}, ensure_ascii=False)


class TestRefinement:
    def test_template_uses_dedicated_prompt_and_keeps_original_language(self):
        from sayink.minutes_prompts import describe_template

        template = get_template("refine")
        assert template.is_refinement and template.sections == ()
        assert "原文" in template.name
        assert "生成章节" not in describe_template(template)
        assert build_system_prompt(template, output_language="en") == REFINE_SYSTEM_PROMPT
        assert "不额外翻译" in REFINE_SYSTEM_PROMPT
        assert "高度保留风格与原意" in REFINE_SYSTEM_PROMPT
        assert "防总结机制" in REFINE_SYSTEM_PROMPT
        assert '"action_items"' not in REFINE_SYSTEM_PROMPT

    def test_single_request_renders_only_prose(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "嗯，上个月回款83万元。"), TranscriptLine(1000, 2, "我不满意，可能还要核对 API。")]
        units = refinement_chunks(lines)[0]
        body = "上个月回款83万元。我不满意，可能还要核对 API。"
        fake_httpx.script.append(_refined(units, body))
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"), output_language="en")))
        assert errors == []
        assert results[0].markdown == body + "\n"
        assert results[0].template_id == "refine" and not results[0].chunked
        assert json.loads(results[0].json_payload)["kind"] == "refine"
        assert len(fake_httpx.calls) == 1
        prompt = fake_httpx.calls[0]["payload"]["messages"][1]["content"]
        assert "用户标记与笔记" not in prompt

    def test_multiple_speakers_form_written_paragraphs_with_personal_voice(self, fake_httpx):
        lines = [
            TranscriptLine(0, 1, "嗯，张强这个月做得真不行，回款才38万。"),
            TranscriptLine(1000, 2, "上个月是83万。这个月少了两家客户，合同审批还卡着。"),
            TranscriptLine(2000, 1, "所以我现在真不想再扩招。如果审批下周还没过，就先别加人。"),
            TranscriptLine(3000, 1, "再说李芳，她这次把3个老客户都稳住了，这一点我挺认可。"),
        ]
        paragraphs = [
            {"source_ids": [1, 2], "text": "张强这个月做得真不行，回款才38万。上个月是83万，这个月少了两家客户，合同审批还卡着。"},
            {"source_ids": [3], "text": "所以我现在真不想再扩招。如果审批下周还没过，就先别加人。"},
            {"source_ids": [4], "text": "再说李芳，她这次把3个老客户都稳住了，这一点我挺认可。"},
        ]
        fake_httpx.script.append(json.dumps({"paragraphs": paragraphs}, ensure_ascii=False))
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert errors == [] and len(fake_httpx.calls) == 1
        body = results[0].markdown
        assert body == "\n\n".join(p["text"] for p in paragraphs) + "\n"
        assert body.count("\n\n") == 2
        assert "真不想再扩招" in body and "我挺认可" in body
        assert "说话人" not in body and "一方认为" not in body
        assert json.loads(results[0].json_payload)["paragraphs"][0]["source_ids"] == [1, 2]

    def test_one_source_can_cover_multiple_topics_without_speaker_labels(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "张强回款38万，我不满意。再说李芳，她稳住了3个老客户，这点我挺认可。")]
        body = "张强回款38万，我不满意。\n\n再说李芳，她稳住了3个老客户，这点我挺认可。"
        fake_httpx.script.append(_refined(refinement_chunks(lines)[0], body))
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert errors == [] and results[0].markdown == body + "\n"

    def test_narrative_retains_disagreement_without_dialogue_script(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "直接上线，我坚决不同意。"), TranscriptLine(1000, 2, "我倒觉得值得试试，但只做小规模验证。")]
        body = "直接上线，我坚决不同意。也有不同意见：“我倒觉得值得试试，但只做小规模验证。”"
        fake_httpx.script.append(_refined(refinement_chunks(lines)[0], body))
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert errors == [] and results[0].markdown == body + "\n"

    @pytest.mark.parametrize("source,edited", [
        ("我不支持直接上线，先做验证。", "我不支持直接上线，不过先做验证。"),
        ("不但要修登录，还要修导出。", "除了修登录，还要修导出。"),
        ("两组的看法有差异，我不同意直接上线。", "两组有不同意见，我不同意直接上线。"),
    ])
    def test_written_transitions_do_not_trigger_negation_guard(self, source, edited):
        paragraphs = validate_refinement(
            {"paragraphs": [{"source_ids": [1], "text": edited}]}, [RefinementUnit(1, 1, source)]
        )
        assert render_refinement({"paragraphs": paragraphs}) == edited + "\n"

    def test_long_transcript_has_no_summary_merge_or_duplicated_context(self, fake_httpx):
        lines = [TranscriptLine(i * 1000, 1 + i % 2, f"第{i}项。" + "保留这个讨论的具体细节。" * 5) for i in range(60)]
        chunks = refinement_chunks(lines, max_chars=1000)
        fake_httpx.script.extend(_refined(chunk) for chunk in chunks)
        results, errors, progress = _run(MinutesWorker(_request(lines, template=get_template("refine"), chunk_chars=1000)))
        assert errors == [] and results[0].chunked
        assert len(fake_httpx.calls) == len(chunks)
        assert results[0].markdown == "\n\n".join(line.text for line in lines) + "\n"
        assert all("合并" not in p for p in progress)
        middle = json.loads(fake_httpx.calls[1]["payload"]["messages"][1]["content"].split("\n", 1)[1])
        assert middle["before_context"] and middle["after_context"]
        assert "source_id" not in middle["before_context"][0]

    def test_one_overlong_line_is_split_without_losing_characters(self):
        original = ("这段没有标点的发言必须完整保留" * 250) + "最后一句。"
        chunks = refinement_chunks([TranscriptLine(0, 2, original)])
        assert len(chunks) > 1
        assert all(sum(len(u.text) for u in chunk) <= 1600 for chunk in chunks)
        assert "".join(u.text for chunk in chunks for u in chunk) == original
        assert [u.source_id for chunk in chunks for u in chunk] == list(range(1, sum(map(len, chunks)) + 1))

    def test_hard_boundary_keeps_an_english_name_intact(self):
        original = "讨论" * 249 + "SayInk 123456 的完整行为。"
        chunks = refinement_chunks([TranscriptLine(0, 1, original)])
        units = chunks[0]
        assert units[0].text == "讨论" * 249
        assert units[1].text.startswith("SayInk 123456")
        validate_refinement({"paragraphs": [{"source_ids": [u.source_id for u in units], "text": original}]}, units)

    @pytest.mark.parametrize("ids", [[1], [1, 1, 2], [2, 1], [True, 2], [1, 3]])
    def test_missing_repeated_reordered_or_invalid_sources_are_rejected(self, ids):
        units = [RefinementUnit(1, 1, "先讨论预算。"), RefinementUnit(2, 2, "再讨论进度。")]
        with pytest.raises(RefinementValidationError):
            validate_refinement({"paragraphs": [{"source_ids": ids, "text": "先讨论预算，再讨论进度。"}]}, units)

    @pytest.mark.parametrize("source,edited,reason", [
        ("回款83万元。", "回款38万元。", "数字"),
        ("回款83万元。", "回款83亿元。", "单位"),
        ("甲组83万元，乙组83万元。", "甲组和乙组合计83万元。", "数字"),
        ("增长-10%。", "增长10%。", "数字"),
        ("不同意，现在没准备好。", "不同意，现在准备好了。", "否定"),
        ("现在准备好了。", "现在没准备好。", "否定"),
        ("如果下周通过，可能采用 API。", "下周通过，采用 API。", "条件"),
        ("采用 API。", "可能采用 API。", "条件"),
        ("采用 SayInk API。", "采用 SayInk。", "英文"),
        ("讨论预算。", "## 讨论预算。", "标题"),
        ("讨论预算。", "说话人1：讨论预算。", "对话"),
        ("讨论预算。", "", "清空"),
        ("讨论具体细节和原因。" * 20, "讨论细节。", "压缩"),
    ])
    def test_obvious_fidelity_failures_are_rejected(self, source, edited, reason):
        with pytest.raises(RefinementValidationError, match=reason):
            validate_refinement({"paragraphs": [{"source_ids": [1], "text": edited}]}, [RefinementUnit(1, 1, source)])

    def test_chinese_and_arabic_numbers_with_the_same_value_pass(self):
        source = "这个项目预算二十万。"
        edited = "这个项目预算20万。"
        validate_refinement(
            {"paragraphs": [{"source_ids": [1], "text": edited}]},
            [RefinementUnit(1, 1, source)],
        )

    def test_stuck_asr_phrase_loop_can_be_cleaned_during_refinement_without_compression_rejection(self):
        source = "所有可以解" + "都已" * 45
        edited = "所有可以解决的问题都已经闭环。"
        paragraphs = validate_refinement(
            {"paragraphs": [{"source_ids": [1], "text": edited}]},
            [RefinementUnit(1, 1, source)],
        )
        assert paragraphs == [{"source_ids": [1], "text": edited}]

    def test_structured_refinement_preserves_markdown_through_generation(self, fake_httpx):
        lines = [
            TranscriptLine(0, 1, "API 试点只看登录和导出。如果用旧设备，导出限时15秒。"),
            TranscriptLine(1000, 1, "先测登录，再测导出。"),
        ]
        units = refinement_chunks(lines)[0]
        body = ("### API 试点\n\nAPI 试点只看以下内容。\n\n"
                "- 登录。\n- 导出。如果用旧设备，导出限时15秒。\n\n"
                "1. 先测登录。\n2. 再测导出。")
        fake_httpx.script.append(_refined(units, body))
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert errors == [] and results[0].markdown == body + "\n"
        assert len(fake_httpx.calls) == 1

    @pytest.mark.parametrize("body,reason", [
        ("### 15秒\n\n1. 登录。\n2. 导出。", "数字"),
        ("### 30秒\n\n- 登录。\n- 导出限时15秒。", "数字"),
        ("### 验收条件", "正文"),
        ("- 登录。\n- 说话人2：导出限时15秒。", "对话"),
    ])
    def test_headings_and_list_markers_cannot_supply_missing_facts(self, body, reason):
        units = [RefinementUnit(1, 1, "登录。导出限时15秒。")]
        with pytest.raises(RefinementValidationError, match=reason):
            validate_refinement({"paragraphs": [{"source_ids": [1], "text": body}]}, units)

    def test_spoken_list_labels_can_become_bullets(self):
        units = [RefinementUnit(1, 1, "第一，登录。第二，导出限时15秒。")]
        body = "- 登录。\n- 导出限时15秒。"
        validate_refinement({"paragraphs": [{"source_ids": [1], "text": body}]}, units)

    def test_list_number_cannot_replace_business_number(self):
        units = [RefinementUnit(1, 1, "先记录缺陷数量2，再分配。")]
        body = "1. 先记录缺陷数量。\n2. 再分配。"
        with pytest.raises(RefinementValidationError, match="数字"):
            validate_refinement({"paragraphs": [{"source_ids": [1], "text": body}]}, units)

    def test_repeated_qualifier_cannot_be_dropped(self):
        source = "可能下周评审，也可能再议。"
        edited = "可能下周评审，再议。"
        with pytest.raises(RefinementValidationError, match="条件") as caught:
            validate_refinement(
                {"paragraphs": [{"source_ids": [1], "text": edited}]},
                [RefinementUnit(1, 1, source)],
            )
        assert "可能" in caught.value.retry_hint

    def test_greetings_can_be_removed_but_not_business_details(self):
        units = [RefinementUnit(1, 1, "嗯，大家好。"), RefinementUnit(2, 2, "今天讨论预算。")]
        payload = {"paragraphs": [{"source_ids": [1], "text": ""}, {"source_ids": [2], "text": "今天讨论预算。"}]}
        assert render_refinement({"paragraphs": validate_refinement(payload, units)}) == "今天讨论预算。\n"
        with pytest.raises(RefinementValidationError):
            validate_refinement({"paragraphs": [{"source_ids": [1], "text": ""}]}, [RefinementUnit(1, 1, "你好，周五交付。")])

    def test_blank_answer_retry_identifies_the_source_and_uses_the_corrected_reply(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "嗯，大家好。"), TranscriptLine(1, 2, "嗯，先别发布。")]
        reply = {"paragraphs": [{"source_ids": [1], "text": ""}, {"source_ids": [2], "text": "  "}]}
        fake_httpx.script.append(json.dumps(reply))
        reply["paragraphs"][1]["text"] = "先别发布。"
        fake_httpx.script.append(json.dumps(reply))
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown == "先别发布。\n"
        retry = fake_httpx.calls[1]["payload"]["messages"][1]["content"].split("\n", 1)[0]
        assert "source_ids=[2]" in retry and "保留原话" in retry

    def test_repeated_blank_opening_recovers_without_recursive_splits(self, fake_httpx, caplog):
        lines = [TranscriptLine(0, 1, "喂，大家能听到吗？"), TranscriptLine(1, 2, "暂时不发 API。")]
        lines += [TranscriptLine(i, 1, "嗯，讨论本周计划。" * 3) for i in range(2, 342)]
        chunks = refinement_chunks(lines)
        assert len(chunks) == 6
        checkpoints = {}

        def respond(payload):
            data, raw = _echo_refinement_request(payload)
            paragraphs = json.loads(raw)["paragraphs"]
            if data["units"][0]["source_id"] == 1:
                paragraphs = [{"source_ids": [u["source_id"] for u in data["units"][:2]], "text": ""}, *paragraphs[2:]]
            for paragraph in paragraphs[1:]:
                paragraph["text"] = paragraph["text"].replace("嗯，", "")
            return json.dumps({"paragraphs": paragraphs}, ensure_ascii=False)

        fake_httpx.responder = respond
        request = _request(lines, template=get_template("refine"), context_window_tokens=200_000,
                           save_checkpoint=checkpoints.__setitem__)
        with caplog.at_level("INFO", logger="SayInk"):
            results, errors, progress = _run(MinutesWorker(request))
        assert not errors and results
        assert len(fake_httpx.calls) == len(chunks) + 1
        assert all("自动拆小" not in text for text in progress)
        assert any("保留原话" in text for text in progress)
        paragraphs = json.loads(results[0].json_payload)["paragraphs"]
        assert [i for p in paragraphs for i in p["source_ids"]] == list(range(1, len(lines) + 1))
        assert results[0].markdown.startswith("喂，大家能听到吗？\n\n暂时不发 API。\n\n讨论本周计划。")
        assert "大家能听到吗" not in caplog.text and "暂时不发" not in caplog.text
        assert len(checkpoints) == len(chunks)
        for raw, units in zip(checkpoints.values(), chunks, strict=True):
            validate_refinement(json.loads(raw), units)
        resumed, errors, _ = _run(MinutesWorker(_request(
            lines, template=get_template("refine"), context_window_tokens=200_000, checkpoints=dict(checkpoints),
        )))
        assert not errors and resumed[0].markdown == results[0].markdown
        assert len(fake_httpx.calls) == len(chunks) + 1

    def test_blank_entire_group_stops_after_recheck_without_publishing(self, fake_httpx):
        lines = [TranscriptLine(i, 1, "请保留本次讨论的内容。") for i in range(64)]

        def empty_reply(payload):
            data, _ = _echo_refinement_request(payload)
            ids = [u["source_id"] for u in data["units"]]
            return json.dumps({"paragraphs": [{"source_ids": ids, "text": " "}]})

        fake_httpx.responder = empty_reply
        request = _request(lines, template=get_template("refine"), context_window_tokens=200_000)
        results, errors, progress = _run(MinutesWorker(request))
        assert not results and "未保存" in errors[0]
        assert len(fake_httpx.calls) == 2 and not request.checkpoints
        assert all("自动拆小" not in text for text in progress)

    @pytest.mark.parametrize("ids", [[1, 1], [2, 1], [True, 2], [1, 3], [1]])
    def test_blank_recovery_requires_exact_source_coverage(self, ids):
        units = [RefinementUnit(1, 1, "请等一下。"), RefinementUnit(2, 2, "继续。")]
        paragraphs = [{"source_ids": [i], "text": "继续。" if i == 2 else ""} for i in ids]
        with pytest.raises(RefinementValidationError):
            restore_blank_paragraphs({"paragraphs": paragraphs}, units)

    def test_blank_recovery_still_rejects_changed_facts_in_the_other_paragraph(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "能听到吗？"), TranscriptLine(1, 2, "回款83万元。")]
        units = refinement_chunks(lines)[0]
        bad = json.dumps({"paragraphs": [{"source_ids": [1], "text": ""},
                                         {"source_ids": [2], "text": "回款38万元。"}]})
        changed = _refined(units[1:], "回款38万元。")
        fake_httpx.script.extend([bad, bad, _refined(units[:1]), changed, changed])
        request = _request(lines, template=get_template("refine"))
        results, errors, _ = _run(MinutesWorker(request))
        assert not results and "数字或单位被改动" in errors[0]
        assert all("38" not in raw for raw in request.checkpoints.values())

    def test_retry_keeps_original_sources_and_discards_bad_attempt(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "本月83万元，下月可能调整。")]
        units = refinement_chunks(lines)[0]
        fake_httpx.script.extend([_refined(units, "本月38万元，下月调整。"), _refined(units)])
        results, errors, progress = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert errors == [] and results[0].markdown == lines[0].text + "\n"
        assert len(fake_httpx.calls) == 2 and any("重新核对" in p for p in progress)
        retry_prompt = fake_httpx.calls[1]["payload"]["messages"][1]["content"]
        assert "上次结果未通过检查" in retry_prompt and "本月83万元" in retry_prompt

    def test_fragmented_interview_answer_is_retried_with_context(self, fake_httpx):
        fragments = [
            "我我又你看这个什么是什么情况的？后现代怎么样？这个很多时候我我自己拍电影呢，我都是很很。",
            "很感觉的去，我的感觉是这样子。然后我就朋就是很简单的感觉，然后我就觉得啊，应该是这样子。我可能我的对这个很多东西没有。",
            "这呃要把它分分分析分施啊，还有就是很多理论呢，说真的我我真的是不懂，嗯，但是呃他们都把它全都。",
            "嗯，理论理论化出来，呃，还有分分开来分得很清楚很清楚的。这个是他们的能力，这这个是他们也是非常，我觉得他们他们。",
            "都比我厉害的，应该是这样，应该是这样子说。",
        ]
        lines = [TranscriptLine(i * 1000, 2, text) for i, text in enumerate(fragments)]
        units = refinement_chunks(lines)[0]
        quoted_copy = "“" + "".join(fragments) + "”"
        edited = (
            "说到后现代，我自己拍电影，很多时候是凭感觉。我的感觉很简单：我觉得应该是这样，就这样拍了。"
            "很多东西，我可能没有去分析。还有很多理论，说真的，我真的不懂。"
            "但他们能把这些东西都理论化，分开来分析，分得很清楚、很清楚。我觉得这是他们的能力。他们都比我厉害，应该这么说。"
        )
        fake_httpx.script.extend([_refined(units, quoted_copy), _refined(units, edited)])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown == edited + "\n"
        assert len(fake_httpx.calls) == 2
        retry = fake_httpx.calls[1]["payload"]["messages"][1]["content"]
        assert "原样照录的口吃" in retry and "我我又" in retry
        assert [u["text"] for u in json.loads(retry.split("\n", 1)[1])["units"]] == fragments
        for old, new, reason in [("可能", "", "条件"), ("不懂", "懂", "否定")]:
            with pytest.raises(RefinementValidationError, match=reason):
                validate_refinement(json.loads(_refined(units, edited.replace(old, new))), units)

    @pytest.mark.parametrize("malformed", [1, True, "不是数组", {}, None])
    def test_malformed_paragraphs_retry_from_original(self, fake_httpx, malformed):
        lines = [TranscriptLine(0, 1, "先确认是否交付。")]
        units = refinement_chunks(lines)[0]
        fake_httpx.script.extend([json.dumps({"paragraphs": malformed}), _refined(units)])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown.strip() == lines[0].text
        first, second = [c["payload"]["messages"][1]["content"] for c in fake_httpx.calls]
        assert "未返回正文段落" in second and "上一版如下" not in second
        assert json.loads(first.split("\n", 1)[1]) == json.loads(second.split("\n", 1)[1])

    def test_failed_fact_check_keeps_draft_and_fact_values_out_of_logs(self, fake_httpx, caplog):
        lines = [TranscriptLine(0, 1, "内部样例合同预算18万元。")]
        units = refinement_chunks(lines)[0]
        bad = _refined(units, "内部样例合同预算19万元。")
        fake_httpx.script.extend([bad, bad])
        with caplog.at_level("INFO", logger="SayInk"):
            results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not results and len(errors) == 1 and len(fake_httpx.calls) == 2
        retry = fake_httpx.calls[1]["payload"]["messages"][1]["content"]
        assert "上一版如下" in retry and "内部样例合同预算19万元" in retry
        assert "数字或单位被改动" in errors[0] and "数字或单位被改动" in caplog.text
        for private in ("内部样例合同", "180000", "190000", "上一版如下"):
            assert private not in errors[0] and private not in caplog.text

    def test_repeated_unedited_answer_cleans_only_clause_restarts_without_splitting(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "我我觉得要先听。"), TranscriptLine(1000, 1, "这这个问题很重要。")]
        raw = _refined(refinement_chunks(lines)[0])
        fake_httpx.script.extend([raw, raw])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown == "我觉得要先听。\n\n这个问题很重要。\n"
        assert len(fake_httpx.calls) == 2 and not results[0].chunked

    def test_repeated_readability_failure_separates_speakers_and_preserves_good_edits(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "我我想说，还是先别。"), TranscriptLine(1, 2, "着急，我没有同意。"),
                 TranscriptLine(2, 2, "嗯，预算83万元。")]
        bad = json.dumps({"paragraphs": [
            {"source_ids": [1, 2], "text": "我想说，还是先别着急，我没有同意。"},
            {"source_ids": [3], "text": "预算83万元。"},
        ]}, ensure_ascii=False)
        fake_httpx.script.extend([bad, bad])
        req = _request(lines, template=get_template("refine"))
        results, errors, _ = _run(MinutesWorker(req))
        assert not errors and results[0].markdown == "我想说，还是先别。\n\n着急，我没有同意。\n\n预算83万元。\n"
        assert len(fake_httpx.calls) == 2
        assert [p["source_ids"] for p in json.loads(results[0].json_payload)["paragraphs"]] == [[1], [2], [3]]

    def test_readability_repair_cannot_hide_changed_amount(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "我我觉得预算是83万元。")]
        units = refinement_chunks(lines)[0]
        fake_httpx.script.extend([_refined(units), _refined(units, "我我觉得预算是38万元。")])
        req = _request(lines, template=get_template("refine"))
        results, errors, _ = _run(MinutesWorker(req))
        assert not results and "数字或单位被改动" in errors[0] and not req.checkpoints

    def test_saved_interview_fragment_is_rejected_and_a_joined_answer_passes(self):
        raw = [
            "呃，内地啊，无论是这个电影的评论家，还是一般的学生呢，都喜欢把你的电影呢理解得比较高深一点啊。比如我看过一些文章啊，那就写的说是你的这个电影呢代表了什么？",
            "什么什么结构啦，什么后现代主义啦，都是上升到很理论性的高度啊。啊，你是不是会觉得很很惊讶？因为你拍的时候可能都没有想到过这些词。",
            "从来都是很多事情，我我都。",
            "不知道的，他们这么说你是不是也挺高兴？",
            "哈哈，我觉得啊。",
            "我我又你看这个什么是什么情况的？后现代怎么样？这个很多时候我我自己拍电影呢，我都是很很。",
            "很感觉的去，我的感觉是这样子。然后我就朋就是很简单的感觉，然后我就觉得啊，应该是这样子。我可能我的对这个很多东西没有。",
            "这呃要把它分分分析分施啊，还有就是很多理论呢，说真的我我真的是不懂，嗯，但是呃他们都把它全都。",
            "嗯，理论理论化出来，呃，还有分分开来分得很清楚很清楚的。这个是他们的能力，这这个是他们也是非常，我觉得他们他们。",
            "都比我厉害的，应该是这样，应该是这样子说。",
        ]
        units = [RefinementUnit(i, 1 if i in (1, 2, 4) else 2, text) for i, text in enumerate(raw, 1)]
        saved = [
            ([1, 2], "内地无论是电影的评论家，还是一般的学生，都喜欢把你的电影理解得比较高深一点。比如我看过一些文章，说你的这个电影代表了什么什么结构，什么后现代主义，都是上升到很理论性的高度。你是不是会觉得很惊讶？因为你拍的时候可能都没有想到过这些词。"),
            ([3, 4, 5, 6], "“从来都是很多事情，我我都不知道的。”\n\n“他们这么说你是不是也挺高兴？”\n\n“哈哈，我觉得啊。我又……你看这个什么是什么情况的？后现代怎么样？很多时候我自己拍电影呢，我都是很很……”"),
            ([7], "很凭感觉地去，我的感觉是这样子。然后就是很简单地感觉，然后我就觉得啊，应该是这样子。我可能对我的很多东西没有……"),
            ([8], "这要把它分析、分析、分施啊，还有就是很多理论，说真的我真的是不懂。嗯，但是他们都把它全都……"),
            ([9], "嗯，理论化出来，还有分开来，分得很清楚、很清楚的。这个是他们的能力，这个是他们也非常，我觉得他们……"),
            ([10], "都比我厉害的，应该是这样，应该是这样子说。"),
        ]
        with pytest.raises(RefinementReadabilityError) as caught:
            validate_refinement(
                {"paragraphs": [{"source_ids": ids, "text": text} for ids, text in saved]},
                units,
            )
        message = caught.value.retry_hint
        assert "我我都" in message and "分施" in message and "省略号" in message and "下一位" in message
        assert "分施" not in str(caught.value)

        joined = [
            ([1, 2], "内地无论是电影的评论家，还是一般的学生，都喜欢把你的电影理解得比较高深一点。比如我看过一些文章，说你的电影代表了什么什么结构、什么后现代主义，都上升到很理论性的高度。你是不是会觉得很惊讶？因为你拍的时候可能都没有想到过这些词。"),
            ([3], "“从来都是很多事情，我都……”"),
            ([4], "“不知道的，他们这么说你是不是也挺高兴？”"),
            ([5], "“哈哈，我觉得……”"),
            ([6, 7, 8, 9, 10], "说到后现代怎么样，我自己拍电影，很多时候是凭感觉去的。我的感觉是这样，很简单，我觉得应该是这样，就这样拍了。很多东西，我可能没有拿来分析。还有很多理论，说真的，我真的不懂。但是他们都把它理论化出来，还能分开来，分得很清楚、很清楚。这个是他们的能力。我觉得他们都比我厉害，应该是这样，应该是这样子说。"),
        ]
        validate_refinement({"paragraphs": [{"source_ids": ids, "text": text} for ids, text in joined]}, units)
        validate_refinement(
            {"paragraphs": [{"source_ids": [1], "text": "她说得很清楚，很清楚。"}]},
            [RefinementUnit(1, 1, "她说得很清楚很清楚。")],
        )
        with pytest.raises(RefinementReadabilityError, match="说话人"):
            validate_refinement(
                {"paragraphs": [{"source_ids": [1], "text": "说话人2说：先讨论预算。"}]},
                [RefinementUnit(1, 1, "先讨论预算。")],
            )
        # Preserving the continuation's words doesn't make “都是很……” a readable sentence.
        continued = [
            ([1, 2], joined[0][1]),
            ([3], joined[1][1]),
            ([4], joined[2][1]),
            ([5, 6], "我觉得啊。我又，你看这个什么是什么情况的？后现代怎么样？很多时候我自己拍电影，我都是很……"),
            ([7, 8, 9, 10], "很凭感觉地去，我的感觉是这样子。然后就是很简单的感觉，我觉得应该是这样子。我可能对很多东西没有。这要把它分析啊，还有很多理论，说真的我真的不懂。但是他们都把它理论化出来，分开来，分得很清楚、很清楚。这个是他们的能力。我觉得他们都比我厉害，应该是这样，应该是这样子说。"),
        ]
        with pytest.raises(RefinementReadabilityError, match="连续发言"):
            validate_refinement(
                {"paragraphs": [{"source_ids": ids, "text": text} for ids, text in continued]},
                units,
            )
        with pytest.raises(RefinementReadabilityError, match="省略号"):
            validate_refinement(
                {"paragraphs": [
                    {"source_ids": [1], "text": "我自己拍电影，我都是很……"},
                    {"source_ids": [2], "text": "然后就换了一个话题。"},
                ]},
                [
                    RefinementUnit(1, 2, "我自己拍电影呢，我都是很很。"),
                    RefinementUnit(2, 2, "很感觉的去，我的感觉是这样子。"),
                ],
            )

    def test_emphasis_and_interrupted_laughter_can_be_preserved(self):
        source = "哈哈，我觉得……她说得很清楚，很清楚。我还是想再听听。"
        units = [RefinementUnit(1, 2, source)]
        validate_refinement(json.loads(_refined(units, source)), units)

    @pytest.mark.parametrize("ending", ["……", "。"])
    def test_same_speaker_continuation_gets_a_joined_retry(self, fake_httpx, ending):
        lines = [TranscriptLine(0, 2, "拍电影的时候，我都是很很。"), TranscriptLine(1, 2, "很凭感觉的。")]
        units = refinement_chunks(lines)[0]
        broken = [{"source_ids": [1], "text": "拍电影，我都是很" + ending},
                  {"source_ids": [2], "text": "很凭感觉的。"}]
        joined = "我拍电影的时候都是凭感觉。"
        fake_httpx.script.extend([json.dumps({"paragraphs": broken}, ensure_ascii=False), _refined(units, joined)])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown.strip() == joined
        assert len(fake_httpx.calls) == 2 and "连续发言" in fake_httpx.calls[1]["payload"]["messages"][1]["content"]

    def test_local_repair_rejoins_only_same_speaker_restarts(self, fake_httpx):
        lines = [TranscriptLine(0, 2, "拍电影的时候，我都是很很。"), TranscriptLine(1, 2, "很凭感觉的。"),
                 TranscriptLine(2, 1, "嗯，接着说。")]
        broken = [{"source_ids": [1], "text": "拍电影，我都是很……"},
                  {"source_ids": [2], "text": "很凭感觉的。"}, {"source_ids": [3], "text": "接着说。"}]
        fake_httpx.script.extend([json.dumps({"paragraphs": broken}, ensure_ascii=False)] * 2)
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown == "拍电影的时候，我都是很凭感觉的。\n\n接着说。\n"
        assert len(fake_httpx.calls) == 2

    def test_local_repair_does_not_copy_context_across_a_chunk_boundary(self, fake_httpx):
        first = "新的议题开始了。" * 22 + "拍电影的时候，我都是很很。"
        second = "很凭感觉的。" + "我自己的感受是这样的。" * 5
        lines = [TranscriptLine(0, 2, first), TranscriptLine(1, 2, second)]
        left, _ = refinement_chunks(lines, max_chars=200)
        fake_httpx.script.extend([_refined(left, first.replace("很很。", "很……"))] * 2)
        req = _request(lines, template=get_template("refine"), chunk_chars=200)
        results, errors, _ = _run(MinutesWorker(req))
        assert not results and "连续发言" in errors[0] and "凭感觉" not in errors[0]
        assert not req.checkpoints and len(fake_httpx.calls) == 2

    def test_chunking_keeps_a_restarted_phrase_together_when_it_fits(self):
        lines = [TranscriptLine(0, 1, "这是前一个话题。" * 22), TranscriptLine(1, 2, "谈到自己拍电影，我都是很很。"),
                 TranscriptLine(2, 2, "很凭感觉的。" + "接着讨论镜头怎么拍。" * 5)]
        chunks = refinement_chunks(lines, max_chars=200)
        assert [[u.source_id for u in chunk] for chunk in chunks] == [[1], [2, 3]]

    @pytest.mark.parametrize("first,second", [
        ("先做比较。", "比较完再决定。"), ("这个方案很特别。", "特别之处是成本低。"),
    ])
    def test_complete_sentences_can_repeat_a_word_at_the_boundary(self, first, second):
        units = [RefinementUnit(1, 2, first), RefinementUnit(2, 2, second)]
        validate_refinement(json.loads(_refined(units)), units)

    def test_unavoidable_chunk_boundary_still_checks_the_dangling_phrase(self, fake_httpx):
        first = "新的议题开始了。" * 22 + "拍电影的时候，我都是很很。"
        second = "很凭感觉的。" + "我自己的感受是这样的。" * 5
        lines = [TranscriptLine(0, 2, first), TranscriptLine(1, 2, second)]
        left, right = refinement_chunks(lines, max_chars=200)
        corrected = first.replace("我都是很很。", "说说我的感受。")
        fake_httpx.script.extend([_refined(left, first.replace("很很。", "很……")),
                                  _refined(left, corrected), _refined(right, second)])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"), chunk_chars=200)))
        assert not errors and results[0].markdown == corrected + "\n\n" + second + "\n"
        assert len(fake_httpx.calls) == 3

    def test_truncated_request_splits_before_the_unfinished_sentence(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "你怎么看？"), TranscriptLine(1, 2, "我自己拍电影呢，我都是很很。"),
                 TranscriptLine(2, 2, "很凭感觉的。")]
        units = refinement_chunks(lines)[0]
        joined = "我自己拍电影，就是凭感觉。"
        fake_httpx.script.extend([(200, "", "length"), _refined(units[:1]), _refined(units[1:], joined)])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert not errors and results[0].markdown == lines[0].text + "\n\n" + joined + "\n"
        inputs = [json.loads(c["payload"]["messages"][1]["content"].split("\n", 1)[1])["units"]
                  for c in fake_httpx.calls]
        assert [[u["source_id"] for u in group] for group in inputs] == [[1, 2, 3], [1], [2, 3]]

    def test_truncated_reply_is_retried_even_if_it_is_valid_json(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "不能改变原意。")]
        raw = _refined(refinement_chunks(lines)[0])
        fake_httpx.script.extend([(200, raw, "length"), raw])
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
        assert errors == [] and results
        assert len(fake_httpx.calls) == 2

    def test_failed_later_chunk_does_not_publish_partial_document(self, fake_httpx):
        lines = [TranscriptLine(0, 1, "第一段具体内容。" * 60), TranscriptLine(1, 1, "第二段具体内容。" * 60)]
        chunks = refinement_chunks(lines, max_chars=600)
        fake_httpx.script.extend([_refined(chunks[0])] + ['{"paragraphs": []}'] * 25)
        results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"), chunk_chars=600)))
        assert results == [] and "本次结果未保存" in errors[0] and "第 2 段" in errors[0]

    def test_context_and_user_notes_are_not_treated_as_content(self):
        chunks = refinement_chunks([TranscriptLine(0, 1, "前文。" * 100), TranscriptLine(1, 2, "当前正文。" * 100)], max_chars=300)
        prompt = refinement_user_prompt(chunks, 1, {2: "手动姓名"}, ["SayInk"])
        data = json.loads(prompt.split("\n", 1)[1])
        assert data["glossary"] == ["SayInk"]
        assert set(data) == {"glossary", "before_context", "units", "after_context"}


def test_minutes_generator_retains_cancelled_worker_until_finished(monkeypatch):
    import threading
    from PyQt6.QtCore import QCoreApplication
    from sayink.minutes_generator import MinutesGenerator

    release = threading.Event()
    monkeypatch.setattr(MinutesWorker, "run", lambda self: release.wait(2.0))

    gen = MinutesGenerator()
    gen.generate(_request([TranscriptLine(0, 1, "讨论预算。")]))
    worker = gen._worker
    assert worker is not None

    gen.cancel()
    assert gen._worker is None
    assert worker in gen._workers

    release.set()
    assert worker.wait(2000)
    QCoreApplication.processEvents()
    assert worker not in gen._workers


def test_failed_job_resumes_validated_chunks(fake_httpx):
    lines, count = TestMinutesWorker._long_lines()
    checkpoints = {}
    save = lambda key, raw: checkpoints.update({key: raw})
    fake_httpx.script.extend([json.dumps({"summary": "first"}), (401, "invalid key")])
    _, errors, _ = _run(MinutesWorker(_request(lines, chunk_chars=1000, save_checkpoint=save)))
    assert errors and len(checkpoints) == 1
    initial_calls = len(fake_httpx.calls)
    fake_httpx.script.extend([json.dumps({"summary": "other"})] * (count - 1))
    fake_httpx.script.append(json.dumps({"summary": "merged"}))
    results, errors, progress = _run(MinutesWorker(_request(
        lines, chunk_chars=1000, checkpoints=dict(checkpoints), save_checkpoint=save,
    )))
    assert results and not errors
    assert len(fake_httpx.calls) - initial_calls == count  # Remaining chunks + merge.
    assert any("复用" in text for text in progress)


def test_fingerprint_covers_source_provider_model_template_and_language():
    from dataclasses import replace
    from sayink.minutes_generator import request_fingerprint
    request = _request()
    baseline = request_fingerprint(request)
    for key, value in dict(api_url="https://other.test", api_key="other", model_name="other", output_language="en",
                           template=get_template("standup"), context=MeetingContext(notes_user="changed"),
                           lines=[TranscriptLine(0, 1, "different")]).items():
        assert request_fingerprint(replace(request, **{key: value})) != baseline
    assert request_fingerprint(replace(request, checkpoints={"ignored": "ignored"})) == baseline
    # Steps are keyed by their exact prompt, so a larger budget may reuse them.
    assert request_fingerprint(replace(request, max_output_tokens=2048)) == baseline


def test_empty_and_malformed_minutes_never_publish(fake_httpx):
    for payload in ({}, {"title": "only title"}, {"summary": 12}, {"summary": "x", "decisions": "wrong"}):
        fake_httpx.script.append(json.dumps(payload))
        results, errors, _ = _run(MinutesWorker(_request()))
        assert not results and errors


def test_truncated_summary_is_split_instead_of_being_saved(fake_httpx):
    text = "继续讨论预算。" * 50
    fake_httpx.script.extend([
        (200, json.dumps({"summary": "must not save"}), "length"),
        json.dumps({"summary": "left"}), json.dumps({"summary": "right"}), json.dumps({"summary": "whole"}),
    ])
    results, errors, _ = _run(MinutesWorker(_request([TranscriptLine(0, 1, text)])))
    assert not errors and results[0].chunked
    assert "must not save" not in results[0].markdown and len(fake_httpx.calls) == 4
    for call in fake_httpx.calls[1:3]:
        assert "[00:00:00] 说话人1：" in call["payload"]["messages"][1]["content"]


def test_input_plan_counts_context_and_leaves_output_room(fake_httpx):
    from sayink.minutes_generator import estimate_prompt_tokens
    request = _request([TranscriptLine(i * 1000, 1, "中文内容" * 100) for i in range(20)],
                       context_window_tokens=14000, chunk_chars=20000)
    worker = MinutesWorker(request)
    system = build_system_prompt(request.template)
    chunks = worker._plan_chunks(system)
    assert len(chunks) > 1
    assert all(estimate_prompt_tokens(system, worker._chunk_prompt(chunks, i)) <= 14000 - 4096 - 1024
               for i in range(len(chunks)))
    request.context.notes_user = "备注" * 20000
    results, errors, _ = _run(MinutesWorker(request))
    assert not results and errors and not fake_httpx.calls


def test_merge_inherits_language_template_notes_and_preserves_tasks(fake_httpx):
    from sayink.minutes_generator import _preserve_facts
    from sayink.minutes_prompts import build_merge_prompt, build_merge_system_prompt
    template = get_template("standup")
    system = build_merge_system_prompt(template, output_language="en")
    assert "write the minutes in English" in system and template.focus in system
    context = MeetingContext(notes_user="watch budget", glossary_terms=["SayInk"])
    assert "watch budget" in build_merge_prompt(context, [{"summary": "x"}])
    assert "SayInk" in build_merge_prompt(context, [{"summary": "x"}])
    task = {"task": "ship", "owner": "A", "due": "Friday", "ts": "00:00:01"}
    merged = _preserve_facts({"summary": "merged", "action_items": []}, [{"action_items": [task]}])
    assert merged["action_items"] == []
    omitted = _preserve_facts({"summary": "merged"}, [{"action_items": [task]}])
    assert omitted["action_items"] == [task]


def test_hierarchical_merge_never_sends_oversized_requests(fake_httpx):
    from sayink.llm_transport import Cancellation
    from sayink.minutes_prompts import build_merge_prompt, build_merge_system_prompt
    request = _request(context_window_tokens=18000)
    worker = MinutesWorker(request)
    parts = [{"summary": f"section{i}:" + "细节" * 600} for i in range(9)]
    system = build_merge_system_prompt(request.template)
    assert not worker._fits(system, build_merge_prompt(request.context, parts))
    fake_httpx.script.extend([json.dumps({"summary": "merged"})] * 20)
    async def merge():
        async with httpx.AsyncClient() as client:
            return await worker._merge(client, httpx, parts)
    assert Cancellation().run(merge())["summary"] == "merged"
    assert len(fake_httpx.calls) > 1
    for call in fake_httpx.calls:
        messages = call["payload"]["messages"]
        assert worker._fits(messages[0]["content"], messages[1]["content"])


def test_queued_result_from_cancelled_worker_cannot_complete_new_job(monkeypatch):
    import threading
    from PyQt6.QtCore import QCoreApplication
    from sayink.minutes_generator import MinutesGenerator
    emitted, release = threading.Event(), threading.Event()
    old = []
    def work(self):
        if not old:
            old.append(self)
            self.finished_ok.emit("old result")
            emitted.set()
        release.wait(2)
    monkeypatch.setattr(MinutesWorker, "run", work)
    generator = MinutesGenerator()
    results = []
    generator.finished_ok.connect(results.append)
    generator.generate(_request())
    assert emitted.wait(1)
    generator.cancel()
    generator.generate(_request())
    new = generator._worker
    QCoreApplication.processEvents()
    assert not results and generator._worker is new
    release.set()
    for worker in list(generator._workers):
        assert worker.wait(2000)
    QCoreApplication.processEvents()
    generator.shutdown()


@pytest.mark.parametrize("transient", [True, False])
def test_generator_reports_whether_the_failure_was_transient(monkeypatch, transient):
    from PyQt6.QtCore import QCoreApplication

    from sayink.minutes_generator import MinutesGenerator

    def work(self):
        self.transient_failure = transient
        self.error.emit("纪要生成失败")

    monkeypatch.setattr(MinutesWorker, "run", work)
    generator = MinutesGenerator()
    seen = []
    generator.error.connect(lambda message: seen.append((message, generator.last_error_transient)))
    import time

    generator.generate(_request())
    deadline = time.monotonic() + 2
    while not seen and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    assert seen == [("纪要生成失败", transient)]
    generator.shutdown()


def test_idle_generation_callbacks_with_a_deleted_sender_are_ignored():
    from sayink.minutes_generator import MinutesGenerator

    generator = MinutesGenerator()
    events = []
    generator.finished_ok.connect(events.append)
    generator.error.connect(events.append)
    generator.progress.connect(events.append)
    generator.preview.connect(events.append)
    generator._on_done("stale result")
    generator._on_error("stale error")
    generator._on_progress("stale progress")
    generator._on_preview("stale preview")
    assert events == []


def test_embedded_json_preview_never_exposes_protocol(fake_httpx):
    worker = MinutesWorker(_request())
    previews = []
    worker.preview.connect(previews.append)
    worker._on_delta('Here is the result: {"summary":"readable text"}')
    assert previews and "readable text" in previews[-1]
    assert '"summary"' not in previews[-1] and "Here is the result" not in previews[-1]


@pytest.mark.parametrize("fallback", ["# Empty\n\n## Summary", "please retry later", '{"summary":"wrong format"}'])
def test_markdown_fallback_needs_actual_document_body(fake_httpx, fallback):
    fake_httpx.script.extend(["not JSON", fallback])
    results, errors, _ = _run(MinutesWorker(_request()))
    assert not results and errors and "Markdown" in errors[0]


def _echo_refinement_request(payload):
    data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
    paragraphs = [{"source_ids": [unit["source_id"]], "text": unit["text"]} for unit in data["units"]]
    return data, json.dumps({"paragraphs": paragraphs}, ensure_ascii=False)


def _without_clause_restarts(text):
    """Remove a clause-initial false start while keeping the syllable it leads into."""
    return _CLAUSE_RESTART.sub(lambda match: (match.group(1) or match.group(2)) + match.group(0)[-1], text)


def _reasoning_cut(chars, tokens=4096):
    event = {"choices": [{"delta": {"reasoning_content": "想" * chars}, "finish_reason": "length"}],
             "usage": {"completion_tokens": tokens, "completion_tokens_details": {"reasoning_tokens": tokens}}}
    body = "data: " + json.dumps(event, ensure_ascii=False) + "\n\ndata: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def test_reasoning_only_retries_same_group_without_thinking_for_this_run_only(fake_httpx):
    lines = [TranscriptLine(i, 1, "我们需要核对交付安排和测试计划。" * 3) for i in range(319)]
    chunks = refinement_chunks(lines)
    assert len(chunks) == 10
    req = _request(lines, template=get_template("refine"), model_name="DeepSeek-V4-Flash-special",
                   max_output_tokens=16384, context_window_tokens=204800)

    def respond(payload):
        if "thinking" not in payload:
            return _reasoning_cut(29679, 16384)
        return _echo_refinement_request(payload)[1]

    fake_httpx.responder = respond
    results, errors, progress = _run(MinutesWorker(req))
    assert not errors and len(results) == 1
    calls = [c["payload"] for c in fake_httpx.calls]
    assert len(calls) == len(chunks) + 1
    assert calls[0] == {k: v for k, v in calls[1].items() if k != "thinking"}
    assert all(c["thinking"] == {"type": "disabled"} and c["max_tokens"] == 16384 for c in calls[1:])
    assert any("尝试关闭" in p for p in progress) and not any("自动拆小" in p for p in progress)
    assert not req.disable_thinking and len(req.checkpoints) == len(chunks)
    paragraphs = json.loads(results[0].json_payload)["paragraphs"]
    assert [i for p in paragraphs for i in p["source_ids"]] == list(range(1, 320))
    assert results[0].markdown == "\n\n".join(line.text for line in lines) + "\n"


def test_rejected_automatic_thinking_parameter_is_not_sent_again(fake_httpx):
    lines = [TranscriptLine(i, 1, "我们下周继续讨论交付安排。" * 12) for i in range(2)]
    req = _request(lines, template=get_template("refine"), chunk_chars=200)

    def respond(payload):
        if len(fake_httpx.calls) == 1:
            return _reasoning_cut(2500)
        if "thinking" in payload:
            return 422, "unknown field: thinking"
        return _echo_refinement_request(payload)[1]

    fake_httpx.responder = respond
    results, errors, _ = _run(MinutesWorker(req))
    assert not errors and results[0].markdown == "\n\n".join(line.text for line in lines) + "\n"
    assert ["thinking" in c["payload"] for c in fake_httpx.calls] == [False, True, False, False]


def test_reasoning_cut_on_recheck_keeps_only_a_fully_revalidated_draft(fake_httpx, caplog):
    lines = [TranscriptLine(0, 1, "我我认为，如果预算是83万元，就暂时不发 API。"),
             TranscriptLine(1, 2, "嗯，我很清楚很清楚。")]
    units = refinement_chunks(lines)[0]
    draft = _refined(units).replace("嗯，我很清楚很清楚。", "我很清楚、很清楚。")
    fake_httpx.script.extend([draft, _reasoning_cut(21695)])
    req = _request(lines, template=get_template("refine"))
    results, errors, progress = _run(MinutesWorker(req))
    assert not errors and results[0].markdown == "我认为，如果预算是83万元，就暂时不发 API。\n\n我很清楚、很清楚。\n"
    assert len(fake_httpx.calls) == 2 and any("本地" in p for p in progress)
    assert "想想想" not in caplog.text and "我我认" not in caplog.text
    assert len(req.checkpoints) == 1
    resumed, errors, _ = _run(MinutesWorker(req))
    assert not errors and resumed[0].markdown == results[0].markdown and len(fake_httpx.calls) == 2


def test_minimal_reasoning_cut_after_valid_sibling_preserves_source_and_resume(fake_httpx):
    lines = [TranscriptLine(0, 1, "嗯，我们已经核对过当月的全部交付计划和项目进度，还需要跟进验收。"),
             TranscriptLine(1, 2, "我同意继续核对。"),
             TranscriptLine(2, 2, "如果是83万元，不能发 API。")]
    units = refinement_chunks(lines)[0]
    left = _refined(units[:1], lines[0].text[2:])
    wrong = _refined(units[2:], "如果是38万元，不能发 API。")
    fake_httpx.script.extend([_reasoning_cut(29679, 16384), _reasoning_cut(21843, 16384), left,
                              _reasoning_cut(21695, 16384), _refined(units[1:2]), wrong, _reasoning_cut(23605, 16384)])
    req = _request(lines, template=get_template("refine"), model_name="DeepSeek-V4-Flash-special",
                   max_output_tokens=16384, context_window_tokens=204800)
    results, errors, progress = _run(MinutesWorker(req))
    assert not errors and results[0].markdown == "\n\n".join([lines[0].text[2:], lines[1].text, lines[2].text]) + "\n"
    assert any("保留原话" in p for p in progress)
    assert all("38万元" not in v and "想想" not in v for v in req.checkpoints.values())
    assert [p["source_ids"] for p in json.loads(results[0].json_payload)["paragraphs"]] == [[1], [2], [3]]
    resumed, errors, _ = _run(MinutesWorker(req))
    assert not errors and resumed[0].markdown == results[0].markdown and len(fake_httpx.calls) == 7


def test_intermittent_reasoning_cuts_are_bounded_per_original_chunk(fake_httpx):
    lines = [TranscriptLine(i, 2, "必须核对这一条发言的全部细节。") for i in range(32)]
    req = _request(lines, template=get_template("refine"), disable_thinking=True)

    def respond(payload):
        data, reply = _echo_refinement_request(payload)
        return _reasoning_cut(23605) if data["units"][-1]["source_id"] == 32 else reply

    fake_httpx.responder = respond
    results, errors, _ = _run(MinutesWorker(req))
    assert not results and "累计" in errors[0] and "同模型" in errors[0]
    assert "开启" not in errors[0] and len(fake_httpx.calls) == 7
    assert any("paragraphs" in v for v in req.checkpoints.values())


def test_no_valid_body_cannot_publish_original_or_bad_draft_on_reasoning_cut(fake_httpx):
    lines = [TranscriptLine(0, 1, "如果预算是83万元，不能发 API。")]
    wrong = _refined(refinement_chunks(lines)[0], "如果预算是38万元，不能发 API。")
    fake_httpx.script.extend([wrong, _reasoning_cut(21843)])
    req = _request(lines, template=get_template("refine"), disable_thinking=True)
    results, errors, _ = _run(MinutesWorker(req))
    assert not results and "思考" in errors[0] and not req.checkpoints
    assert len(fake_httpx.calls) == 2


def test_official_thinking_already_disabled_does_not_retry_the_same_prompt(fake_httpx):
    lines = [TranscriptLine(0, 1, "请核对这一条发言。")]
    req = _request(lines, template=get_template("refine"), api_url="https://api.deepseek.com/v1",
                   model_name="deepseek-flash")
    fake_httpx.responder = lambda payload: _reasoning_cut(6000)
    results, errors, _ = _run(MinutesWorker(req))
    assert not results and "服务端" in errors[0] and not req.checkpoints
    assert len(fake_httpx.calls) == 1 and fake_httpx.calls[0]["payload"]["thinking"] == {"type": "disabled"}


def test_reasoning_fallback_cannot_replace_an_entire_later_chunk(fake_httpx):
    lines = [TranscriptLine(0, 1, "先把上一段的发言核对清楚。" * 15), TranscriptLine(1, 2, "再确认后面的工作安排。")]
    first, _ = refinement_chunks(lines, max_chars=200)
    fake_httpx.script.extend([_refined(first), _reasoning_cut(6000), _reasoning_cut(6000)])
    req = _request(lines, template=get_template("refine"), chunk_chars=200)
    results, errors, _ = _run(MinutesWorker(req))
    assert not results and "第 2 段" in errors[0] and "同模型" in errors[0]
    assert len(req.checkpoints) == 1 and len(fake_httpx.calls) == 3


def test_two_reasoning_cuts_then_repeated_readability_issue_recovers_and_resumes(fake_httpx, caplog):
    lines = [TranscriptLine(0, 1, "我我认为，如果预算是83万元，就暂时不发 API。"),
             TranscriptLine(1, 2, "嗯，我很清楚很清楚。")]
    lines += [TranscriptLine(i, 2, "这次讨论涉及交付计划和验收安排。" * 4 + "所有人都需要核对进度。")
              for i in range(2, 126)]
    chunks = refinement_chunks(lines)
    assert len(chunks) == 6
    checkpoints = {}

    def respond(payload):
        if len(fake_httpx.calls) <= 2:
            return _reasoning_cut([6470, 7507][len(fake_httpx.calls) - 1])
        _, reply = _echo_refinement_request(payload)
        return reply.replace("嗯，我很清楚很清楚。", "我很清楚、很清楚。")

    fake_httpx.responder = respond
    req = _request(lines, template=get_template("refine"), model_name="DeepSeek-V4-Flash-special",
                   save_checkpoint=checkpoints.__setitem__)
    with caplog.at_level("INFO", logger="SayInk"):
        results, errors, progress = _run(MinutesWorker(req))
    assert not errors and len(results) == 1
    assert results[0].markdown.startswith("我认为，如果预算是83万元，就暂时不发 API。\n\n我很清楚、很清楚。")
    paragraphs = json.loads(results[0].json_payload)["paragraphs"]
    assert [i for p in paragraphs for i in p["source_ids"]] == list(range(1, 127))
    assert "原样照录的口吃" in caplog.text and "我我认" not in caplog.text and "想想想" not in caplog.text
    assert any("只返回思考" in p for p in progress)
    assert any("本地" in p for p in progress)
    assert len(fake_httpx.calls) == 10  # two cuts, two checks, one sibling, five remaining groups
    req.checkpoints = dict(checkpoints)
    resumed, errors, _ = _run(MinutesWorker(req))
    assert not errors and resumed[0].markdown == results[0].markdown and len(fake_httpx.calls) == 10


def test_continuous_reasoning_only_cuts_stop_before_repeated_splitting(fake_httpx):
    lines = [TranscriptLine(i, 2, "重要的业务内容。") for i in range(64)]
    fake_httpx.responder = lambda payload: _reasoning_cut(6470)
    req = _request(lines, template=get_template("refine"), model_name="deepseek-v4.1-flash")
    results, errors, _ = _run(MinutesWorker(req))
    assert not results and "思考" in errors[0] and "单次输出上限" in errors[0]
    assert len(fake_httpx.calls) == 3
    assert not req.checkpoints
    assert all(c["payload"]["max_tokens"] == 4096 for c in fake_httpx.calls)
    assert ["thinking" in c["payload"] for c in fake_httpx.calls] == [False, True, True]


def test_reasoning_limit_resets_after_body_and_respects_custom_disable_thinking(fake_httpx):
    lines = [TranscriptLine(i, 2, "重要的业务内容。" * 6) for i in range(8)]
    req = _request(lines, template=get_template("refine"), model_name="DeepSeek-V4-Flash-special",
                   chunk_chars=200, disable_thinking=True)

    def respond(payload):
        data, reply = _echo_refinement_request(payload)
        assert payload["thinking"] == {"type": "disabled"}
        return _reasoning_cut(6500) if len(data["units"]) > 1 else reply

    fake_httpx.responder = respond
    results, errors, _ = _run(MinutesWorker(req))
    assert not errors and results[0].markdown == "\n\n".join(line.text for line in lines) + "\n"


def test_real_transcript_recovers_from_repeated_truncation_without_losing_sources(fake_httpx):
    import re
    from pathlib import Path
    from sayink.minutes_prompts import parse_timestamp
    text = (Path(__file__).parent / "fixtures" / "refinement_20261019.txt").read_text(encoding="utf-8")
    lines = []
    for row in text.splitlines():
        match = re.fullmatch(r"\[([^]]+)\] 说话人(\d+)：(.*)", row)
        lines.append(TranscriptLine(parse_timestamp(match[1]), int(match[2]), match[3]))
    sizes = []
    def responder(payload):
        data, reply = _echo_refinement_request(payload)
        size = sum(len(unit["text"]) for unit in data["units"])
        sizes.append(size)
        if size <= 250:
            # A fitting slice of this recording still contains several false starts.
            # Return them cleaned so the reply can be saved; truncation itself still splits.
            cleaned = [{"source_ids": [unit["source_id"]], "text": _without_clause_restarts(unit["text"])}
                       for unit in data["units"]]
            reply = json.dumps({"paragraphs": cleaned}, ensure_ascii=False)
        return (200, reply, "length" if size > 250 else "stop")
    fake_httpx.responder = responder
    result, errors, progress = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
    assert not errors and result and result[0].chunked
    original = refinement_chunks(lines, max_chars=4096 // 3)
    units = [unit for chunk in original for unit in chunk]
    paragraphs = json.loads(result[0].json_payload)["paragraphs"]
    assert [source for paragraph in paragraphs for source in paragraph["source_ids"]] == [unit.source_id for unit in units]
    assert [paragraph["text"].replace("\n", "") for paragraph in paragraphs] == [
        _without_clause_restarts(unit.text) for unit in units
    ]
    assert sizes[0] > 250 and any(size <= 250 for size in sizes)
    assert any("自动拆小" in line for line in progress)
    assert any("子段 1.1" in line for line in progress)
    assert all(line.count("子段") <= 1 for line in progress)


def test_single_source_can_be_split_and_reassembled_with_its_original_id(fake_httpx):
    lines = [TranscriptLine(0, 1, "讨论 API 的完整行为。如果下周通过，可能交付83万元的方案。" * 4)]
    count = []
    def responder(payload):
        data, reply = _echo_refinement_request(payload)
        size = sum(len(unit["text"]) for unit in data["units"])
        count.append(size)
        return (200, reply, "length" if size > 80 else "stop")
    fake_httpx.responder = responder
    results, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
    assert not errors and results and len(count) > 2
    paragraphs = json.loads(results[0].json_payload)["paragraphs"]
    assert [p["source_ids"] for p in paragraphs] == [[1]]
    assert paragraphs[0]["text"].replace("\n", "") == lines[0].text


def test_split_children_resume_without_resending_the_truncated_parent(fake_httpx):
    checkpoints = {}
    lines = [TranscriptLine(0, 1, "先讨论预算，回款83万元。" * 12), TranscriptLine(1000, 1, "再讨论计划，下周可能交付。" * 12)]
    count = [0]
    def failing(payload):
        _data, reply = _echo_refinement_request(payload)
        count[0] += 1
        if count[0] == 1:
            return 200, reply, "length"
        if count[0] == 3:
            return 401, "auth failure"
        return reply
    fake_httpx.responder = failing
    save = lambda key, raw: checkpoints.update({key: raw})
    result, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"), save_checkpoint=save)))
    assert not result and errors and count[0] == 3
    initial_calls = len(fake_httpx.calls)
    fake_httpx.responder = lambda payload: _echo_refinement_request(payload)[1]
    result, errors, _ = _run(MinutesWorker(_request(lines, template=get_template("refine"),
                                                 checkpoints=dict(checkpoints), save_checkpoint=save)))
    assert result and not errors and len(fake_httpx.calls) - initial_calls == 1


def test_perpetual_truncation_is_bounded_and_does_not_publish(fake_httpx):
    count = []
    def responder(payload):
        data, reply = _echo_refinement_request(payload)
        count.append(sum(len(unit["text"]) for unit in data["units"]))
        return 200, reply, "length"
    fake_httpx.responder = responder
    results, errors, _ = _run(MinutesWorker(_request([TranscriptLine(0, 1, "不得遗漏有效信息。" * 45)], template=get_template("refine"))))
    assert not results and errors and "最小处理片段" in errors[0]
    assert len(count) <= 10


def test_repeated_fidelity_failure_is_split_without_relaxing_checks(fake_httpx):
    lines = [TranscriptLine(0, 1, "本月回款83万元。" * 6), TranscriptLine(1000, 1, "下月预算38万元。" * 6)]
    prompts = []
    def responder(payload):
        data, reply = _echo_refinement_request(payload)
        prompts.append(payload["messages"][1]["content"])
        if len(data["units"]) > 1:
            return reply.replace("83", "38")
        return reply
    fake_httpx.responder = responder
    results, errors, progress = _run(MinutesWorker(_request(lines, template=get_template("refine"))))
    assert not errors and results and results[0].chunked
    assert "必须恢复" in prompts[1] and "83万元" in prompts[1]
    assert any("未通过核对" in text for text in progress)
    assert results[0].markdown.count("83万元") == 6 and results[0].markdown.count("38万元") == 6


@pytest.mark.parametrize("sections", [None, 1, False])
def test_custom_template_with_a_bad_sections_field_still_lists(sections):
    from sayink.minutes_prompts import list_templates

    templates = list_templates([{"id": "broken", "name": "坏模板", "sections": sections}])
    assert any(item.id == "broken" for item in templates)


def test_connection_loss_explains_that_the_transcript_is_saved():
    from sayink.minutes_generator import user_failure_message

    message = user_failure_message("纪要生成", httpx.RemoteProtocolError("Server disconnected"))
    assert "纪要服务连接中断" in message
    assert "文字稿和姓名已保存" in message
    assert "Server disconnected" not in message
