"""Offline regression suite for the unified meeting organization pipeline.

Covers all unified optimization capabilities across ``minutes`` and ``refine``:
1. Unified thinking-mode switching, reasoning-cut limits, and split checkpoints.
2. Dynamic chunk sizing, semantic boundary detection, and budget-change checkpoint reuse.
3. Unified 1-based source numbering (``[#N]`` / ``source_ids``), timestamp backfill,
   uncertain attribution protection, and untimed transcript citation jumps.
4. Targeted local span repair in ``refine`` preserving already-valid paragraphs.
5. Bounded concurrency with cold-start capability warmup and 429 rate-limit throttling.
6. Cross-chunk consistency checks for both ``minutes`` and ``refine``.
7. Custom ``refine`` template focus, graded completion badges, and partial-draft preview/resume UX.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json

import httpx
from PyQt6.QtWidgets import QApplication

from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController
from sayink.minutes_generator import (
    MinutesRequest,
    MinutesWorker,
    reconstruct_partial_draft,
    request_fingerprint,
)
from sayink.minutes_pipeline import (
    QUALITY_COMPLETE,
    QUALITY_FALLBACK,
    plan_chunk_budget,
)
from sayink.minutes_prompts import (
    GENERAL_TEMPLATE_ID,
    REFINE_TEMPLATE_ID,
    MeetingContext,
    MinutesTemplate,
    TranscriptLine,
    build_system_prompt,
    get_template,
)
from sayink.transcript_import import IMPORT_SOURCE
from sayink.transcript_refiner import REFINE_SYSTEM_PROMPT, refinement_chunks
from sayink.ui.meeting_page import MeetingPage
from sayink.ui.minutes_templates import TemplateEditorDialog


def _sse_body(content: str, *, finish: str = "stop", reasoning: str = "") -> bytes:
    events: list[dict] = []
    if reasoning:
        events.append({"choices": [{"delta": {"reasoning_content": reasoning}, "finish_reason": None}]})
    if content:
        events.append({"choices": [{"delta": {"content": content}, "finish_reason": None}]})
    events.append({"choices": [{"delta": {}, "finish_reason": finish}]})
    raw = "".join("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n" for ev in events) + "data: [DONE]\n\n"
    return raw.encode("utf-8")


def _sse_response(content: str = "", *, finish: str = "stop", reasoning: str = "") -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=_sse_body(content, finish=finish, reasoning=reasoning),
    )


def _run_worker(worker: MinutesWorker) -> tuple[list, list[str], list[str]]:
    results: list = []
    errors: list[str] = []
    progress: list[str] = []
    worker.finished_ok.connect(results.append)
    worker.error.connect(errors.append)
    worker.progress.connect(progress.append)
    worker.run()
    return results, errors, progress


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _install_async_mock(monkeypatch, handler) -> list[dict]:
    calls: list[dict] = []

    async def async_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append(payload)
        res = handler(payload, len(calls))
        if asyncio.iscoroutine(res):
            return await res
        return res

    def _make_client(**kw):
        kw.pop("transport", None)
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(async_handler), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _make_client)
    monkeypatch.setattr("sayink.minutes_generator._RETRY_DELAY_SEC", 0.0)
    return calls


# -- 1. Unified thinking control & split checkpoints --------------------------


def test_minutes_summarize_switches_thinking_off_on_first_reasoning_cut_without_splitting(monkeypatch):
    lines = [
        TranscriptLine(1000, 1, "本周确定预算上限为83万元。"),
        TranscriptLine(3000, 2, "周五前由李明完成接口联调。"),
    ]

    def handler(payload: dict, _n: int) -> httpx.Response:
        if "thinking" not in payload:
            return _sse_response(finish="length", reasoning="思考" * 2000)
        return _sse_response(
            json.dumps(
                {
                    "title": "项目例会",
                    "summary": "确定预算上限83万元，周五前完成接口联调。",
                    "decisions": [{"text": "预算上限83万元", "ts": "00:00:01"}],
                    "action_items": [{"task": "完成接口联调", "owner": "李明", "due": "周五前", "ts": "00:00:03"}],
                },
                ensure_ascii=False,
            )
        )

    calls = _install_async_mock(monkeypatch, handler)
    req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="DeepSeek-V4-Flash-special",
        template=get_template(GENERAL_TEMPLATE_ID),
        context=MeetingContext(title="项目例会"),
        lines=lines,
        speaker_names={1: "王总", 2: "李明"},
    )
    results, errors, progress = _run_worker(MinutesWorker(req))
    assert errors == []
    assert len(results) == 1
    assert results[0].chunked is False
    assert len(calls) == 2
    assert "thinking" not in calls[0]
    assert calls[1]["thinking"] == {"type": "disabled"}
    assert any("尝试关闭思考" in p for p in progress)
    assert "83万元" in results[0].markdown


def test_minutes_continuous_reasoning_only_cuts_stop_cleanly_without_markdown_retry(monkeypatch):
    lines = [TranscriptLine(i * 1000, 1, "讨论核心交付排期与风险。" * 4) for i in range(6)]
    calls = _install_async_mock(
        monkeypatch,
        lambda _payload, _n: _sse_response(finish="length", reasoning="思考" * 1500),
    )
    req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="reasoning-model",
        template=get_template(GENERAL_TEMPLATE_ID),
        context=MeetingContext(title="排期会"),
        lines=lines,
    )
    results, errors, _progress = _run_worker(MinutesWorker(req))
    assert results == []
    assert len(errors) == 1
    assert "只返回思考内容" in errors[0]
    # First cut switches thinking=off and retries; next two cuts hit consecutive limit (3 total).
    assert len(calls) == 3
    assert ["thinking" in c for c in calls] == [False, True, True]


def test_minutes_split_checkpoint_skips_overlong_parent_on_resume(monkeypatch):
    checkpoints: dict[str, str] = {}
    lines = [
        TranscriptLine(1000, 1, "上半场重点讨论架构拆分方案。" * 8),
        TranscriptLine(5000, 2, "下半场重点确认压测与灰度安排。" * 8),
    ]
    state = {"phase": 1}

    def handler(payload: dict, call_no: int) -> httpx.Response:
        user_text = payload["messages"][1]["content"]
        has_both = "上半场" in user_text and "下半场" in user_text
        if state["phase"] == 1:
            if has_both:
                return _sse_response('{"summary": "未完', finish="length")
            if "上半场" in user_text:
                return _sse_response(json.dumps({"summary": "确认架构拆分方案"}, ensure_ascii=False))
            return httpx.Response(503, json={"error": {"message": "gateway overloaded"}})
        assert not has_both, "Resumed run must skip known-overlong parent chunk"
        if "下半场" in user_text:
            return _sse_response(json.dumps({"summary": "确认压测与灰度安排"}, ensure_ascii=False))
        return _sse_response(json.dumps({"summary": "架构拆分与压测灰度均已确认"}, ensure_ascii=False))

    calls = _install_async_mock(monkeypatch, handler)
    req1 = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(GENERAL_TEMPLATE_ID),
        context=MeetingContext(title="架构会"),
        lines=lines,
        save_checkpoint=checkpoints.__setitem__,
    )
    res1, err1, _ = _run_worker(MinutesWorker(req1))
    assert not res1 and err1
    assert any(v == '{"split":true}' for v in checkpoints.values())

    calls.clear()
    state["phase"] = 2
    req2 = replace(req1, checkpoints=dict(checkpoints))
    res2, err2, _ = _run_worker(MinutesWorker(req2))
    assert not err2 and len(res2) == 1
    # Left half reused from checkpoint; only right half + merge requested.
    assert len(calls) == 2
    assert "压测" in res2[0].markdown


# -- 2. Dynamic chunking, semantic boundaries & budget-change cache reuse -----


def test_dynamic_chunk_budget_scales_with_model_capacity_and_honors_user_lower_cap():
    # Default 32K / 4K stays at conservative baselines (8000 / 1600).
    assert (
        plan_chunk_budget(
            is_refinement=False,
            chunk_chars=8000,
            context_window_tokens=32768,
            max_output_tokens=4096,
            disable_thinking=False,
            dynamic_chunking=True,
        )
        == 8000
    )
    assert (
        plan_chunk_budget(
            is_refinement=True,
            chunk_chars=8000,
            context_window_tokens=32768,
            max_output_tokens=4096,
            disable_thinking=False,
            dynamic_chunking=True,
        )
        == 1600
    )
    # 200K / 16K scales up significantly for both strategies.
    minutes_200k = plan_chunk_budget(
        is_refinement=False,
        chunk_chars=8000,
        context_window_tokens=204800,
        max_output_tokens=16384,
        disable_thinking=True,
        dynamic_chunking=True,
    )
    refine_200k = plan_chunk_budget(
        is_refinement=True,
        chunk_chars=8000,
        context_window_tokens=204800,
        max_output_tokens=16384,
        disable_thinking=True,
        dynamic_chunking=True,
    )
    assert minutes_200k == 20_000
    assert 3000 <= refine_200k <= 3600
    # Explicit user lower cap (< default) is strictly respected.
    assert (
        plan_chunk_budget(
            is_refinement=False,
            chunk_chars=3000,
            context_window_tokens=204800,
            max_output_tokens=16384,
            disable_thinking=True,
            dynamic_chunking=True,
        )
        == 3000
    )


def test_semantic_breaks_split_at_topic_cues_and_resume_locks_onto_cached_chunk_size(monkeypatch):
    lines = [
        TranscriptLine(i * 1000, 1, "第一议题持续讨论接口兼容性与迁移成本细节。" * 4)
        for i in range(18)
    ] + [
        TranscriptLine(25_000, 2, "接下来我们讨论第二个议题，关于下季度的预算分配。"),
        *[
            TranscriptLine((26 + i) * 1000, 2, "第二议题核对各团队预算科目与投放节奏。" * 4)
            for i in range(12)
        ],
    ]
    sem_chunks = refinement_chunks(lines, max_chars=2000, allow_above_default=True, semantic_breaks=True)
    assert len(sem_chunks) >= 2
    assert sem_chunks[1][0].text.startswith("接下来我们讨论第二个议题")

    # Simulate an interrupted run saved at 4096 output tokens (1600-char chunks),
    # then resumed after the user raises max_output_tokens to 16384.
    checkpoints: dict[str, str] = {}

    def echo_refine(payload: dict, call_no: int) -> httpx.Response:
        data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
        if call_no >= 2 and not checkpoints_ready[0]:
            return httpx.Response(503, json={"error": {"message": "temporary down"}})
        paragraphs = [{"source_ids": [u["source_id"]], "text": u["text"]} for u in data["units"]]
        return _sse_response(json.dumps({"paragraphs": paragraphs}, ensure_ascii=False))

    checkpoints_ready = [False]
    calls = _install_async_mock(monkeypatch, echo_refine)
    req_4k = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(REFINE_TEMPLATE_ID),
        context=MeetingContext(),
        lines=lines,
        context_window_tokens=204800,
        max_output_tokens=4096,
        dynamic_chunking=True,
        save_checkpoint=checkpoints.__setitem__,
    )
    res_a, err_a, _ = _run_worker(MinutesWorker(req_4k))
    assert not res_a and err_a
    assert len(checkpoints) == 1

    calls.clear()
    checkpoints_ready[0] = True
    req_16k = replace(req_4k, max_output_tokens=16384, checkpoints=dict(checkpoints))
    assert request_fingerprint(req_4k) == request_fingerprint(req_16k)
    worker_16k = MinutesWorker(req_16k)
    res_b, err_b, _ = _run_worker(worker_16k)
    assert not err_b and len(res_b) == 1
    assert worker_16k._steps_reused == 1


# -- 3. Unified source IDs, attribution safety & untimed UI citation jump -----


def test_minutes_source_ids_backfill_timestamps_and_protect_disputed_owners(monkeypatch):
    lines = [
        TranscriptLine(12_000, 1, "下周三上线新网关。", time_known=True),
        TranscriptLine(35_000, 2, "由王敏负责补齐压测报告。", time_known=True, review="overlap"),
    ]

    def handler(payload: dict, _n: int) -> httpx.Response:
        user_prompt = payload["messages"][1]["content"]
        assert "[#1] [00:00:12]" in user_prompt
        assert "[#2] [00:00:35]" in user_prompt
        return _sse_response(
            json.dumps(
                {
                    "title": "网关评审",
                    "summary": "确认网关上线安排。",
                    "decisions": [{"text": "下周三上线新网关", "ts": "", "source_ids": [1]}],
                    "action_items": [
                        {"task": "补齐压测报告", "owner": "王敏", "due": "未提及", "ts": "", "source_ids": [2]}
                    ],
                },
                ensure_ascii=False,
            )
        )

    _install_async_mock(monkeypatch, handler)
    req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(GENERAL_TEMPLATE_ID),
        context=MeetingContext(title="网关评审"),
        lines=lines,
        speaker_names={1: "张工", 2: "王敏"},
        duration_ms=60_000,
        include_source_ids=True,
    )
    results, errors, _ = _run_worker(MinutesWorker(req))
    assert not errors and len(results) == 1
    md = results[0].markdown
    # Decision timestamp backfilled from source_id=1 (00:00:12).
    assert "[00:00:12]" in md
    # Disputed speaker review on source_id=2 forces owner to 待确认 even when model omitted ts.
    assert "@待确认" in md


def test_untimed_imported_transcript_renders_source_id_citations_and_jumps_in_page(config, tmp_path):
    config.set("llm.api_url", "http://localhost:11434/v1")
    config.set("llm.model_name", "local-m")
    history = HistoryStore(db_path=tmp_path / "untimed.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    page = MeetingPage(config, controller)
    try:
        record = controller.store.create_meeting(title="导入纪要测试", source=IMPORT_SOURCE)
        for idx, text in enumerate(("第一段讨论背景。", "第二段明确采用双活架构。", "第三段安排跟进。")):
            history.enqueue(
                SegmentRecord(
                    record.id,
                    idx,
                    record.started_at + idx * 1000,
                    raw_text=text,
                    speaker_id=0,
                    trigger_mode="meeting",
                    captured_at=-1,
                )
            )
        controller.store.end_meeting(record.id, ended_at=record.started_at + 5000)
        payload = {
            "title": "导入纪要测试",
            "summary": "明确采用双活架构。",
            "decisions": [{"text": "采用双活架构", "ts": "", "source_ids": [2]}],
        }
        controller.store.save_notes(
            record.id,
            template_id="general",
            model="local-m",
            json_payload=json.dumps(payload, ensure_ascii=False),
            markdown="# 导入纪要测试\n\n## 摘要\n明确采用双活架构。\n\n## 决策\n- 采用双活架构 [#2]\n",
        )
        assert controller.store.flush()
        page.resize(1020, 680)
        page.show()
        page.show_meeting(record.id)
        QApplication.processEvents()
        assert "[#2]" in page.displayed_notes_text()
        page.activate_notes_citation("src:2")
        QApplication.processEvents()
        assert page.highlighted_transcript_index() == 1
    finally:
        page.deleteLater()
        controller.shutdown()
        history.close(timeout=2)


# -- 4. Targeted local span repair in transcript refinement -------------------


def test_refinement_local_repair_preserves_valid_paragraphs_and_fixes_only_bad_span(monkeypatch):
    lines = [
        TranscriptLine(i * 1000, (i % 2) + 1, f"第{i + 1}条发言确认模块验收正常。")
        for i in range(6)
    ]
    lines[3] = TranscriptLine(3000, 2, "核心合同金额确定为83万元，不得改动。")

    def handler(payload: dict, call_no: int) -> httpx.Response:
        data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
        units = data["units"]
        # Full-chunk attempts (initial + 1st recheck) corrupt unit #4's number (83 -> 38),
        # while keeping the other 5 paragraphs completely valid.
        if len(units) == 6:
            paragraphs = []
            for u in units:
                txt = u["text"].replace("83万元", "38万元") if u["source_id"] == 4 else u["text"]
                paragraphs.append({"source_ids": [u["source_id"]], "text": txt})
            return _sse_response(json.dumps({"paragraphs": paragraphs}, ensure_ascii=False))
        # Targeted repair receives ONLY the failing unit [4] plus neighbor context!
        assert [u["source_id"] for u in units] == [4]
        assert data["before_context"] and data["after_context"]
        return _sse_response(
            json.dumps({"paragraphs": [{"source_ids": [4], "text": units[0]["text"]}]}, ensure_ascii=False)
        )

    calls = _install_async_mock(monkeypatch, handler)
    req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(REFINE_TEMPLATE_ID),
        context=MeetingContext(),
        lines=lines,
    )
    results, errors, progress = _run_worker(MinutesWorker(req))
    assert errors == []
    assert len(results) == 1
    # 1 initial + 1 recheck + 1 targeted 1-unit repair = 3 requests (instead of binary splitting all 6 units).
    assert len(calls) == 3
    assert any("局部修复" in p for p in progress)
    assert "83万元" in results[0].markdown and "38万元" not in results[0].markdown
    saved_ids = [sid for p in json.loads(results[0].json_payload)["paragraphs"] for sid in p["source_ids"]]
    assert saved_ids == [1, 2, 3, 4, 5, 6]


# -- 5. Bounded concurrency with warmup & 429 rate-limit throttling -----------


def test_bounded_concurrency_warms_first_chunk_then_runs_parallel_in_order(monkeypatch):
    lines = [TranscriptLine(i * 1000, 1, f"分段{i}业务细节描述。" * 8) for i in range(12)]
    in_flight = 0
    max_in_flight = 0
    first_wave_concurrency: list[int] = []

    async def handler(payload: dict, call_no: int) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if call_no == 1:
            first_wave_concurrency.append(in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
        paragraphs = [{"source_ids": [u["source_id"]], "text": u["text"]} for u in data["units"]]
        return _sse_response(json.dumps({"paragraphs": paragraphs}, ensure_ascii=False))

    _install_async_mock(monkeypatch, handler)
    req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(REFINE_TEMPLATE_ID),
        context=MeetingContext(),
        lines=lines,
        chunk_chars=300,
        max_concurrency=2,
    )
    results, errors, _ = _run_worker(MinutesWorker(req))
    assert not errors and len(results) == 1
    assert first_wave_concurrency == [1]  # Cold-start capability warmup ran alone
    assert max_in_flight == 2             # Subsequent chunks ran 2-way concurrently
    assert results[0].markdown == "\n\n".join(line.text for line in lines) + "\n"


def test_bounded_concurrency_throttles_to_serial_on_rate_limit(monkeypatch):
    lines = [TranscriptLine(i * 1000, 1, f"限流测试第{i}条。" * 8) for i in range(10)]
    hit_429 = [False]

    def handler(payload: dict, call_no: int) -> httpx.Response:
        if call_no == 2 and not hit_429[0]:
            hit_429[0] = True
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"error": {"message": "rate limit exceeded"}},
            )
        data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
        paragraphs = [{"source_ids": [u["source_id"]], "text": u["text"]} for u in data["units"]]
        return _sse_response(json.dumps({"paragraphs": paragraphs}, ensure_ascii=False))

    _install_async_mock(monkeypatch, handler)
    worker = MinutesWorker(
        MinutesRequest(
            api_url="https://api.example.com/v1",
            api_key="k",
            model_name="m",
            template=get_template(REFINE_TEMPLATE_ID),
            context=MeetingContext(),
            lines=lines,
            chunk_chars=260,
            max_concurrency=2,
        )
    )
    results, errors, _ = _run_worker(worker)
    assert not errors and len(results) == 1
    assert worker._scheduler.effective_concurrency == 1


# -- 6. Cross-chunk global consistency checks ---------------------------------


def test_cross_chunk_consistency_reconciles_topics_speakers_questions_and_refine_headings(monkeypatch):
    # A) Minutes consistency: duplicate topic titles, speaker alias + number, and resolved open question.
    m_lines = [
        TranscriptLine(1000, 1, "上半场讨论预算评估。" * 10),
        TranscriptLine(9000, 2, "下半场拍板预算评估。" * 10),
    ]
    script = [
        json.dumps(
            {
                "summary": "上半场讨论预算",
                "topics": [{"title": "预算评估", "points": [{"text": "初算30万元", "ts": "00:00:01"}]}],
                "open_questions": [{"text": "确认年度预算额度", "ts": "00:00:01"}],
                "speakers": [{"label": "说话人1", "summary": "提出初算方案"}],
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "summary": "下半场拍板预算",
                "topics": [{"title": "预算评估", "points": [{"text": "最终定为35万元", "ts": "00:00:09"}]}],
                "decisions": [{"text": "确认年度预算额度", "ts": "00:00:09"}],
                "speakers": [{"label": "张敏", "summary": "补充核算依据"}],
            },
            ensure_ascii=False,
        ),
        # Force merge fallback so _concat_partials feeds directly into enforce_minutes_consistency.
        "not valid json",
    ]
    _install_async_mock(monkeypatch, lambda _p, n: _sse_response(script[n - 1]))
    m_req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(GENERAL_TEMPLATE_ID),
        context=MeetingContext(title="预算会"),
        lines=m_lines,
        speaker_names={1: "张敏", 2: "李雷"},
        chunk_chars=120,
    )
    m_res, m_err, _ = _run_worker(MinutesWorker(m_req))
    assert not m_err and len(m_res) == 1
    m_payload = json.loads(m_res[0].json_payload)
    assert len(m_payload["topics"]) == 1
    assert len(m_payload["topics"][0]["points"]) == 2
    assert len(m_payload["speakers"]) == 1
    assert "初算方案" in m_payload["speakers"][0]["summary"] and "核算依据" in m_payload["speakers"][0]["summary"]
    assert m_payload["open_questions"] == []
    assert m_res[0].quality_grade == QUALITY_FALLBACK

    # B) Refinement consistency: boundary-echoed duplicate ### heading removed safely.
    r_lines = [
        TranscriptLine(1000, 1, "先看网关升级的整体安排与窗口。" * 8),
        TranscriptLine(9000, 2, "继续补充网关升级的回滚演练步骤。" * 8),
    ]

    def refine_echo_heading(payload: dict, _n: int) -> httpx.Response:
        data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
        units = data["units"]
        body = "### 网关升级\n\n" + "\n\n".join(u["text"] for u in units)
        ids = [u["source_id"] for u in units]
        return _sse_response(json.dumps({"paragraphs": [{"source_ids": ids, "text": body}]}, ensure_ascii=False))

    _install_async_mock(monkeypatch, refine_echo_heading)
    r_req = MinutesRequest(
        api_url="https://api.example.com/v1",
        api_key="k",
        model_name="m",
        template=get_template(REFINE_TEMPLATE_ID),
        context=MeetingContext(),
        lines=r_lines,
        chunk_chars=200,
    )
    r_res, r_err, _ = _run_worker(MinutesWorker(r_req))
    assert not r_err and len(r_res) == 1
    assert r_res[0].markdown.count("### 网关升级") == 1
    assert r_res[0].quality_grade == QUALITY_COMPLETE


# -- 7. Custom refine template focus & graded / partial-draft UI --------------


def test_custom_refine_template_exposes_focus_in_editor_and_system_prompt():
    builtin_refine = get_template(REFINE_TEMPLATE_ID)
    assert build_system_prompt(builtin_refine) == REFINE_SYSTEM_PROMPT

    editor = TemplateEditorDialog(replace(builtin_refine, id="custom-r", name="访谈精整", builtin=False))
    try:
        editor.show()
        QApplication.processEvents()
        custom_tpl = MinutesTemplate(
            id="custom-r",
            name="访谈精整",
            focus="按问答自然分段，长段多议题使用小标题区分。",
            sections=(),
            builtin=False,
            output_mode="refine",
        )
        custom_sys = build_system_prompt(custom_tpl)
        assert custom_sys.startswith(REFINE_SYSTEM_PROMPT)
        assert "按问答自然分段" in custom_sys
    finally:
        editor.deleteLater()


def test_partial_draft_preview_and_graded_fallback_badge_in_meeting_page(config, tmp_path):
    config.set("llm.api_url", "http://localhost:11434/v1")
    config.set("llm.model_name", "local-m")
    config.set("meeting.template_id", REFINE_TEMPLATE_ID)
    history = HistoryStore(db_path=tmp_path / "graded.db")
    controller = MeetingController(config, history, pending_segments=lambda: 0)
    page = MeetingPage(config, controller)
    try:
        record = controller.store.create_meeting(title="长访谈整理")
        for idx in range(45):
            history.enqueue(
                SegmentRecord(
                    record.id,
                    idx,
                    record.started_at + idx * 1000,
                    raw_text=f"第{idx + 1}段访谈原话，讨论产品路线与客户反馈细节。" * 2,
                    speaker_id=(idx % 2) + 1,
                    trigger_mode="meeting",
                    captured_at=record.started_at + idx * 1000,
                )
            )
        controller.store.end_meeting(record.id, ended_at=record.started_at + 90_000)
        assert controller.store.flush()

        # Seed a verified checkpoint for chunk 1 of 2 while chunk 2 is not yet completed.
        req = controller._compose_minutes_request(record, REFINE_TEMPLATE_ID, use_notes=False)
        assert req is not None
        fp = request_fingerprint(req)
        worker = MinutesWorker(req)
        chunks, refine_sys = worker._plan_refine_chunks(req.lines)
        assert len(chunks) >= 2
        first_prompt = worker._refine_prompt(chunks, 0)
        first_key = worker._step_key(refine_sys, first_prompt)
        first_payload = json.dumps(
            {"paragraphs": [{"source_ids": [u.source_id], "text": u.text} for u in chunks[0]]},
            ensure_ascii=False,
        )
        controller.store.save_generation_checkpoint(record.id, fp, first_key, first_payload)
        assert controller.store.flush()

        draft = reconstruct_partial_draft(replace(req, checkpoints={first_key: first_payload}))
        assert draft is not None
        assert draft.completed_chunks == 1 and draft.total_chunks == len(chunks)

        page.resize(1040, 700)
        page.show()
        page.show_meeting(record.id)
        QApplication.processEvents()

        assert "部分完成" in page.notes_state_text()
        assert f"1/{len(chunks)}" in page.notes_state_text()
        assert page.generate_action_text() == "继续整理"
        assert "第1段访谈原话" in page.displayed_notes_text()

        # Now save a completed document with verbatim fallback metadata and verify graded badge.
        final_payload = {
            "kind": "refine",
            "paragraphs": [{"source_ids": [1], "text": "最终完整精整稿。"}],
            "_quality_grade": QUALITY_FALLBACK,
            "_verbatim_fallbacks": 2,
        }
        controller.store.save_notes(
            record.id,
            template_id=REFINE_TEMPLATE_ID,
            model="local-m",
            json_payload=json.dumps(final_payload, ensure_ascii=False),
            markdown="最终完整精整稿。\n",
        )
        controller.store.clear_generation_checkpoints(record.id)
        assert controller.store.flush()
        page.refresh()
        QApplication.processEvents()

        assert "部分保留原话（2 处）" in page.notes_state_text()
        assert page.generate_action_text() == "重新整理"
    finally:
        page.deleteLater()
        controller.shutdown()
        history.close(timeout=2)
