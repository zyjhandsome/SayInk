"""Stream, validate and checkpoint bounded meeting-summary requests.

Long meetings use bounded hierarchical merges. Completed, validated steps
can be resumed; partial streams never become saved meeting documents.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Callable, Sequence

from PyQt6.QtCore import QObject, QThread, pyqtSignal

from sayink.minutes_prompts import (
    DEFAULT_CHUNK_CHARS,
    SECTION_ACTION_ITEMS,
    SECTION_CHAPTERS,
    SECTION_DECISIONS,
    SECTION_OPEN_QUESTIONS,
    SECTION_SPEAKERS,
    SECTION_SUMMARY,
    SECTION_TITLES,
    SECTION_TOPICS,
    MeetingContext,
    MinutesTemplate,
    TranscriptLine,
    build_markdown_system_prompt,
    build_merge_prompt,
    build_merge_system_prompt,
    build_system_prompt,
    build_user_prompt,
    chunk_transcript_with_spans,
    format_timestamp,
    match_chunk_note_hints,
    parse_timestamp,
    render_transcript,
    section_title,
)
from sayink.minutes_render import (
    apply_speaker_names, canonicalize_speaker_payload, clear_timeline, extract_json, render_markdown,
    strip_clock_citations,
)
from sayink.text_polisher import (
    LLMCancelled,
    LLMResponseError,
    LLMTruncatedError,
    api_url_error,
    http_client_options,
    redact_url_query_secrets,
    strip_model_thinking,
)
from sayink.llm_transport import (
    Cancellation, LLMBrokenStream, LLMContextError, LLMDeadlineError, completion, is_billing_error,
    normalize_model_name,
)
from sayink.minutes_pipeline import (
    BoundedChunkScheduler,
    PartialDraft,
    PreparedTranscript,
    ThinkingRetryController,
    annotate_quality_metadata,
    enforce_minutes_consistency,
    enforce_refinement_consistency,
    plan_chunk_budget,
    prepare_transcript,
)
from sayink.minutes_validation import validate_markdown, validate_minutes
from sayink.transcript_refiner import (
    REFINE_CHUNK_CHARS,
    REFINE_SYSTEM_PROMPT,
    RefinementEmptyError,
    RefinementReadabilityError,
    RefinementUnit,
    RefinementValidationError,
    partition_refinement_paragraphs,
    refinement_chunks,
    refinement_gap_anchors,
    refinement_retry_reason,
    refinement_user_prompt,
    render_refinement,
    repair_refinement_readability,
    restore_blank_paragraphs,
    split_refinement_units,
    validate_refinement,
)

log = logging.getLogger("SayInk")

REQUEST_TIMEOUT_SEC = 120.0
MAX_OUTPUT_TOKENS = 4096
# Minutes requests are long; give a gateway a full second before the one retry.
_RETRY_DELAY_SEC = 1.0
# A good sibling interrupts a streak, but must not give the same chunk unlimited retries.
_MAX_REASONING_ONLY_CUTS = 3
_MAX_CHUNK_REASONING_CUTS = 4
_TASK_STAGE: contextvars.ContextVar[str] = contextvars.ContextVar("minutes_task_stage", default="")


@dataclass
class MinutesRequest:
    api_url: str
    api_key: str
    model_name: str
    template: MinutesTemplate
    context: MeetingContext
    lines: Sequence[TranscriptLine]
    speaker_names: dict[int, str] = field(default_factory=dict)
    duration_ms: int = 0
    title_fallback: str = "会议纪要"
    output_language: str = "auto"
    chunk_chars: int = DEFAULT_CHUNK_CHARS
    timeout_sec: float = REQUEST_TIMEOUT_SEC
    meta_lines: tuple[str, ...] = ()
    context_window_tokens: int = 32768
    max_output_tokens: int = MAX_OUTPUT_TOKENS
    idle_timeout_sec: float = 45.0
    total_timeout_sec: float = 600.0
    checkpoints: dict[str, str] = field(default_factory=dict)
    save_checkpoint: Callable[[str, str], None] | None = None
    proxy_mode: str = "system"
    proxy_bypass_suffixes: str = ""
    speakers_distinguished: bool = True
    timestamps_available: bool = True
    label_unknown: bool = True
    include_user_notes: bool = True
    disable_thinking: bool = False
    include_source_ids: bool = False
    dynamic_chunking: bool = False
    max_concurrency: int = 1


def _effective_context(request: MinutesRequest) -> MeetingContext:
    if request.include_user_notes or not request.context.notes_user:
        return request.context
    return replace(request.context, notes_user="")


def request_fingerprint(request: MinutesRequest) -> str:
    """Invalidate checkpoints whenever any generation input or contract changes.

    Token budgets are deliberately left out: every checkpoint is keyed by the
    exact prompt it answers, so a validated step stays valid when the user
    raises the output budget and retries.
    """
    eff_context = _effective_context(request)
    refine_prompt = (
        build_system_prompt(request.template)
        if request.template.is_refinement
        else REFINE_SYSTEM_PROMPT
    )
    data = {
        "version": 5, "api_url": request.api_url.rstrip("/"),
        "credential": hashlib.sha256(request.api_key.encode()).hexdigest(),
        "model": request.model_name, "template": asdict(request.template),
        "context": asdict(eff_context), "lines": [asdict(line) for line in request.lines],
        "language": "" if request.template.is_refinement else request.output_language,
        "chunk_chars": request.chunk_chars,
        "prompts": [
            build_system_prompt(
                request.template, output_language=request.output_language,
                speakers_distinguished=request.speakers_distinguished,
                timestamps_available=request.timestamps_available,
                include_source_ids=request.include_source_ids,
            ),
            build_merge_system_prompt(
                request.template, output_language=request.output_language,
                speakers_distinguished=request.speakers_distinguished,
                timestamps_available=request.timestamps_available,
                include_source_ids=request.include_source_ids,
            ),
            refine_prompt,
        ],
    }
    if not request.include_user_notes:
        data["include_user_notes"] = False
    if request.include_source_ids and not request.template.is_refinement:
        data["include_source_ids"] = True
    if (
        not request.speakers_distinguished
        or not request.timestamps_available
        or (request.speakers_distinguished and not request.label_unknown)
    ):
        shape = [request.speakers_distinguished, request.timestamps_available]
        if request.speakers_distinguished and not request.label_unknown:
            shape.append(False)
        data["transcript_shape"] = shape
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def user_failure_message(action: str, exc: BaseException) -> str:
    """Chinese status for a failed minutes request. Network drops stay non-technical."""
    import httpx

    from sayink.llm.errors import http_status_message

    if isinstance(exc, httpx.TimeoutException):
        return f"{action}超时，已完成的分段可在重试时继续使用"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (400, 404):
            hint = http_status_message(status) + "已完成的分段会保留。"
            return f"{action}失败: {hint}"
        hint = {
            401: "请检查接口密钥",
            403: "请检查模型访问权限",
            429: "请检查限流、余额或配额",
        }.get(status, "请稍后重试，已完成的分段会保留")
        return f"{action}失败: HTTP {status}；{hint}"
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return f"{action}失败：纪要服务连接中断，文字稿和姓名已保存。请重试。"
    return f"{action}失败: {redact_url_query_secrets(str(exc))}"


def is_transient_failure(exc: BaseException) -> bool:
    """Network, timeout, overload and rate-limit failures: the same request
    may succeed later. Credentials, quota, budget and validation do not."""
    import httpx

    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError,
                        LLMBrokenStream, LLMDeadlineError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            return not is_billing_error(exc.response)
        return status in (408, 500, 502, 503, 504)
    return False


_PREVIEW_FIELD_RE = re.compile(r'"(?:summary|text|task)"\s*:\s*"((?:\\.|[^"\\])*)(?:"|$)')


def _estimate_text_tokens(text: str) -> float:
    if not text:
        return 0.0
    chars = len(text)
    utf8_bytes = len(text.encode("utf-8"))
    # ASCII (1B) ≈ 1 / 3.5 tok/char; 3-byte BMP/CJK ≈ 1.2 tok/char;
    # 2-byte / 4-byte UTF-8 interpolate smoothly without per-character loops.
    non_ascii_units = (utf8_bytes - chars) / 2.0
    ascii_equiv = max(0.0, chars - non_ascii_units)
    return non_ascii_units * 1.2 + ascii_equiv / 3.5


def estimate_prompt_tokens(system: str, user: str) -> int:
    # CJK-aware, tokenizer-independent upper bound plus message framing overhead.
    return int(math.ceil(_estimate_text_tokens(system) + _estimate_text_tokens(user))) + 64


@dataclass(frozen=True)
class MinutesResult:
    json_payload: str
    markdown: str
    chunked: bool
    duration_ms: int
    model: str
    template_id: str
    quality_grade: str = "complete"
    verbatim_fallbacks: int = 0
    merge_fallbacks: int = 0


class _CallPreviewBuffer:
    """Per-request streaming preview accumulator isolating concurrent chunk streams."""

    def __init__(self, worker: MinutesWorker, stage: str, *, publish: bool, token: int = 0) -> None:
        self._worker = worker
        self._stage = stage
        self._publish_enabled = publish
        self._token = token
        self.raw = ""
        self._scan_pos = 0
        self._anchor = ""
        self._completed: list[str] = []
        self._emitted = ""
        self._last_at = 0.0

    def reset(self) -> None:
        self.raw = ""
        self._scan_pos = 0
        self._anchor = ""
        self._completed = []
        self._emitted = ""
        self._last_at = 0.0
        if self._publish_enabled:
            self._worker._reset_preview()

    def on_delta(self, delta: str) -> None:
        if (
            not self._publish_enabled
            and self._token
            and self._worker._active_preview_owner is None
            and not self._worker._cancelled
        ):
            # The stream that owned the preview has finished; a parallel chunk that is
            # still writing takes over. Replay what it buffered so the JSON scan starts clean.
            self._worker._active_preview_owner = self._token
            self._publish_enabled = True
            self._worker._reset_preview()
            self._worker._stage = self._stage
            buffered, self.raw = self.raw, ""
            if buffered:
                self._worker._on_delta(buffered)
        if self._publish_enabled:
            self._worker._stage = self._stage
            self._worker._on_delta(delta)
            return
        self.raw += delta
        if len(self.raw) > self._worker._req.max_output_tokens * 32:
            raise LLMResponseError("模型输出异常过长，本次结果未保存")

    def publish(self) -> None:
        if self._publish_enabled:
            self._worker._stage = self._stage
            self._worker._publish_preview()


class MinutesWorker(QThread):
    progress = pyqtSignal(str)
    preview = pyqtSignal(str)
    finished_ok = pyqtSignal(object)  # MinutesResult
    error = pyqtSignal(str)

    def __init__(self, request: MinutesRequest, parent=None):
        super().__init__(parent)
        self._req = request
        self._cancelled = False
        self._cancellation = Cancellation()
        self._checkpoint_lock = threading.Lock()
        self._save_checkpoint = request.save_checkpoint
        self._preview_raw = ""
        self._preview_scan_pos = 0
        self._preview_anchor = ""
        self._preview_completed: list[str] = []
        self._preview_emitted = ""
        self._last_preview_at = 0.0
        self._stage = ""
        self._split_occurred = False
        self._refine_gap_anchors: list[tuple[int, str]] = []
        self._preview_markdown = False
        self._chunk_spans: list[tuple[int, int]] = []
        self._canonical_chunks: list[str] = []
        self._capabilities = {}
        # Correlates this run's request, fallback and outcome log lines.
        self.task_id = secrets.token_hex(3)
        self._requests_sent = 0
        self._steps_reused = 0
        self._merge_fallbacks = 0
        self._verbatim_fallbacks = 0
        self._thinking = ThinkingRetryController(
            disable_thinking=request.disable_thinking,
            is_refinement=request.template.is_refinement,
        )
        self._scheduler = BoundedChunkScheduler(request.max_concurrency)
        self._active_preview_owner: int | None = None
        # Upper bound, in estimated tokens, for the partials of one merge request.
        # Starts from the output budget and shrinks whenever a merge is cut off.
        self._merge_cap = max(1024, int(getattr(request, "max_output_tokens", MAX_OUTPUT_TOKENS)) * 2)
        # Set before ``error`` is emitted: whether retrying later can help.
        self.transient_failure = False

    @property
    def _thinking_mode(self) -> str | None:
        return self._thinking.thinking_mode

    @_thinking_mode.setter
    def _thinking_mode(self, value: str | None) -> None:
        self._thinking.thinking_mode = value

    def cancel(self) -> None:
        with self._checkpoint_lock:
            self._cancelled = True
            self._save_checkpoint = None
        self._cancellation.cancel()

    # -- HTTP ------------------------------------------------------------

    def _fits(self, system_prompt: str, user_prompt: str) -> bool:
        return estimate_prompt_tokens(system_prompt, user_prompt) <= (
            self._req.context_window_tokens - self._req.max_output_tokens - 1024
        )

    @staticmethod
    def _step_key(system_prompt, user_prompt):
        return hashlib.sha256((system_prompt + "\0" + user_prompt).encode()).hexdigest()

    def _lookup_checkpoint(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        step_prompt: str | None = None,
    ) -> str | None:
        direct = self._step_key(system_prompt, user_prompt)
        if direct in self._req.checkpoints:
            return self._req.checkpoints[direct]
        if step_prompt is not None and step_prompt != user_prompt:
            canonical = self._step_key(system_prompt, step_prompt)
            if canonical in self._req.checkpoints:
                return self._req.checkpoints[canonical]
        return None

    def _remember(self, system_prompt, user_prompt, raw, *, step_prompt: str | None = None):
        if self._cancelled or getattr(self._cancellation, "cancelled", False):
            raise LLMCancelled()
        target_prompt = step_prompt if step_prompt is not None else user_prompt
        key = self._step_key(system_prompt, target_prompt)
        direct_key = self._step_key(system_prompt, user_prompt)
        with self._checkpoint_lock:
            if self._cancelled or getattr(self._cancellation, "cancelled", False):
                raise LLMCancelled()
            saver = self._save_checkpoint
            if saver is not None and key not in self._req.checkpoints and direct_key not in self._req.checkpoints:
                try:
                    saver(key, raw)
                except Exception as exc:
                    # The answer is valid; only its resume point is lost. Keep it
                    # in memory and let the run finish instead of failing it.
                    log.warning("分段进度未能保存，本次结果仅保留在内存中: %s", exc)
            if self._cancelled or getattr(self._cancellation, "cancelled", False):
                raise LLMCancelled()
        self._req.checkpoints[key] = raw
        if direct_key != key:
            self._req.checkpoints[direct_key] = raw

    def _reset_preview(self):
        self._preview_raw = ""
        self._preview_scan_pos = 0
        self._preview_anchor = ""
        self._preview_completed = []
        self._preview_emitted = ""
        self._last_preview_at = 0
        self.preview.emit("")

    def _on_delta(self, delta):
        self._preview_raw += delta
        raw_len = len(self._preview_raw)
        if raw_len > self._req.max_output_tokens * 32:
            raise LLMResponseError("模型输出异常过长，本次结果未保存")
        interval = 0.15 if raw_len < 4096 else (0.30 if raw_len < 16384 else 0.50)
        if time.monotonic() - self._last_preview_at >= interval:
            self._publish_preview()

    def _publish_preview(self):
        raw = strip_model_thinking(self._preview_raw).lstrip()
        pos = self._preview_scan_pos
        if pos > len(raw) or (pos and raw[max(0, pos - 16):pos] != self._preview_anchor):
            pos = 0
            self._preview_completed = []
        tail_readable: list[str] = []
        for match in _PREVIEW_FIELD_RE.finditer(raw, pos):
            value = match.group(1)
            try:
                decoded = json.loads('"' + value + '"')
            except ValueError:
                continue  # A split escape sequence is completed in the next event.
            if match.group(0).endswith('"'):
                self._preview_completed.append(decoded)
                pos = match.end()
            else:
                tail_readable.append(decoded)
        self._preview_scan_pos = pos
        self._preview_anchor = raw[max(0, pos - 16):pos] if pos else ""
        readable = self._preview_completed + tail_readable
        if not readable and self._preview_markdown and not raw.startswith(("{", "[", "```")):
            readable = [raw]
        if readable:
            # Stage and “not saved yet” are already in the status row and hint; show only the draft.
            text = "\n\n".join(readable)[-24000:]
            if text != self._preview_emitted:
                self._preview_emitted = text
                self.preview.emit(text)
        self._last_preview_at = time.monotonic()

    def _active_stage(self) -> str:
        return _TASK_STAGE.get() or self._stage

    def _set_active_stage(self, stage: str) -> None:
        self._stage = stage
        _TASK_STAGE.set(stage)

    async def _chat(
        self,
        client,
        httpx,
        system_prompt: str,
        user_prompt: str,
        *,
        step_prompt: str | None = None,
    ) -> str:
        if self._cancelled:
            raise LLMCancelled()
        active_stage = self._active_stage()
        if not self._fits(system_prompt, user_prompt):
            raise LLMContextError("提示词与笔记超过当前输入预算，请缩短笔记或调整模型上下文设置")
        cached = self._lookup_checkpoint(system_prompt, user_prompt, step_prompt=step_prompt)
        if cached is not None:
            self._steps_reused += 1
            self.progress.emit(active_stage + " · 复用已完成结果")
            if self._scheduler.effective_concurrency <= 1:
                self._reset_preview()
                self._on_delta(cached)
            return cached
        self._requests_sent += 1
        call_token = self._requests_sent
        publish_preview = self._scheduler.effective_concurrency <= 1 or self._active_preview_owner is None
        if publish_preview and self._active_preview_owner is None:
            self._active_preview_owner = call_token
        buf = _CallPreviewBuffer(self, active_stage, publish=publish_preview, token=call_token)

        def _on_retry(text: str) -> None:
            if "限流" in text:
                self._scheduler.throttle("rate_limit", task_id=self.task_id)
            self.progress.emit(active_stage + " · " + text)

        try:
            raw = await completion(
                client, httpx,
                api_url=self._req.api_url,
                api_key=self._req.api_key,
                model_name=self._req.model_name,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=self._req.max_output_tokens,
                timeout_sec=self._req.timeout_sec,
                idle_timeout_sec=self._req.idle_timeout_sec,
                total_timeout_sec=self._req.total_timeout_sec,
                retry_delay_sec=_RETRY_DELAY_SEC,
                on_delta=buf.on_delta,
                on_reset=buf.reset,
                on_retry=_on_retry,
                on_status=lambda text: self.progress.emit(active_stage + " · " + text),
                capabilities=self._capabilities,
                thinking_mode=self._thinking.thinking_mode,
                action_label="原文精整" if self._req.template.is_refinement else "纪要",
                task_tag=self.task_id,
            )
        finally:
            if self._active_preview_owner == call_token:
                self._active_preview_owner = None
        buf.publish()
        return raw

    def _refine_prompt(
        self,
        chunks,
        index,
        *,
        retry_reason: str = "",
        canonical_speakers: bool = False,
    ):
        names = {} if canonical_speakers else self._req.speaker_names
        return refinement_user_prompt(
            chunks, index, names, self._req.context.glossary_terms,
            retry_reason=retry_reason, anonymous_speakers=not self._req.speakers_distinguished,
        )

    def _reasoning_hint(self) -> str:
        return self._thinking.reasoning_hint(self._capabilities)

    def _resume_note(self) -> str:
        if any(v != '{"split":true}' for v in self._req.checkpoints.values()):
            return "；已完成的分段进度已保留，同模型直接重试可复用"
        return ""

    def _note_reasoning_cut(self, *, stage: str | None = None, chunk_cuts: list[int] | None = None) -> bool:
        """Switch modes at most once per job, including across all sibling requests."""
        req = self._req
        self._scheduler.throttle("reasoning_cut", task_id=self.task_id)
        if chunk_cuts is not None:
            chunk_cuts[0] += 1
            self._thinking.chunk_cuts = chunk_cuts[0] - 1
        action = "原文精整" if req.template.is_refinement else "纪要"
        return self._thinking.note_reasoning_cut(
            api_url=req.api_url,
            model_name=req.model_name,
            capabilities=self._capabilities,
            action_label=action,
            task_id=self.task_id,
            stage=stage or self._stage,
            max_tokens=req.max_output_tokens,
        )

    def _check_reasoning_limit(
        self,
        label: str,
        exc: LLMTruncatedError,
        *,
        chunk_cuts: list[int] | None = None,
    ) -> None:
        if chunk_cuts is not None:
            self._thinking.chunk_cuts = chunk_cuts[0]
        self._thinking.check_limit(
            label,
            exc,
            capabilities=self._capabilities,
            resume_note=self._resume_note(),
        )

    def _validate_refine_reply(self, parsed, units, next_unit, *, rechecked: bool, stage: str | None = None):
        active_stage = stage or self._stage
        restored = 0
        if rechecked:
            parsed, restored = restore_blank_paragraphs(parsed, units)
        try:
            paragraphs = validate_refinement(parsed, units, next_unit=next_unit)
        except RefinementReadabilityError as exc:
            # Only the category is public. The correction hint also contains transcript excerpts.
            log.warning(
                "原文精整可读性检查 task=%s stage=%s rechecked=%s affected=%d reason=%s",
                self.task_id, active_stage, rechecked, len(exc.affected_ids), exc,
            )
            if not rechecked:
                raise
            paragraphs = repair_refinement_readability(parsed, units, exc, next_unit=next_unit)
            if exc.restore_ids:
                self._verbatim_fallbacks += len(exc.restore_ids)
            self.progress.emit(active_stage + " · 已在本地修正并重新核对")
            log.info("原文精整本地修正通过 task=%s affected=%d restored=%d",
                     self.task_id, len(exc.affected_ids), len(exc.restore_ids))
        if restored:
            self._verbatim_fallbacks += restored
            self.progress.emit(active_stage + f" · {restored} 条发言保留原话")
            log.info("原文精整空段保留原话 task=%s units=%d", self.task_id, restored)
        return paragraphs

    def _recover_reasoning_cut(
        self,
        draft,
        units,
        next_unit,
        *,
        retry_off: bool,
        stage: str | None = None,
        chunk_cuts: int | None = None,
        chunk_has_body: bool | None = None,
    ):
        active_stage = stage or self._stage
        if draft is not None:
            # Only a normally finished earlier reply is eligible for local repairs.
            try:
                return self._validate_refine_reply(draft, units, next_unit, rechecked=True, stage=active_stage)
            except RefinementValidationError:
                pass
        # Never substitute the transcript for the whole job. A verified sibling
        # in this same chunk is required, and the fragment must be indivisible.
        cuts = self._thinking.chunk_cuts if chunk_cuts is None else chunk_cuts
        has_body = self._thinking.chunk_has_body if chunk_has_body is None else chunk_has_body
        if (retry_off or not has_body or cuts > _MAX_CHUNK_REASONING_CUTS
                or split_refinement_units(units) is not None):
            return None
        unit, = units
        original = {"paragraphs": [{"source_ids": [unit.source_id], "text": unit.text}]}
        try:
            paragraphs = self._validate_refine_reply(original, units, next_unit, rechecked=True, stage=active_stage)
        except RefinementValidationError:
            return None
        self._verbatim_fallbacks += 1
        self.progress.emit(active_stage + " · 模型未返回正文，本条保留原话")
        log.warning("原文精整最小片段保留原话 task=%s stage=%s", self.task_id, active_stage)
        return paragraphs

    def _plan_refine_chunks(self, spoken: Sequence[TranscriptLine]) -> tuple[list[list[RefinementUnit]], str]:
        req = self._req
        refine_sys = build_system_prompt(req.template)
        planned = plan_chunk_budget(
            is_refinement=True,
            chunk_chars=req.chunk_chars,
            context_window_tokens=req.context_window_tokens,
            max_output_tokens=req.max_output_tokens,
            disable_thinking=req.disable_thinking,
            dynamic_chunking=req.dynamic_chunking,
        )
        fallback_default = min(req.chunk_chars, REFINE_CHUNK_CHARS, max(200, req.max_output_tokens * 2 // 3))
        candidates: list[tuple[int, bool, bool]] = [(planned, req.dynamic_chunking, req.dynamic_chunking)]
        if req.checkpoints:
            for cand_tuple in (
                (fallback_default, req.dynamic_chunking, True),
                (fallback_default, False, False),
            ):
                if cand_tuple not in candidates:
                    candidates.append(cand_tuple)

        selected_chunks: list[list[RefinementUnit]] | None = None
        for cand_size, allow_above, semantic in candidates:
            size = cand_size
            while True:
                chunks = refinement_chunks(
                    spoken,
                    max_chars=size,
                    allow_above_default=allow_above,
                    semantic_breaks=semantic,
                )
                if all(self._fits(refine_sys, self._refine_prompt(chunks, i)) for i in range(len(chunks))):
                    break
                if size <= 200:
                    raise LLMContextError("原文精整内容超过模型一次能读入的长度，请换用上下文更长的模型")
                size = max(200, size // 2)
            if selected_chunks is None:
                selected_chunks = chunks
                if not req.checkpoints or self._refine_plan_hits_cache(refine_sys, chunks):
                    return chunks, refine_sys
            elif self._refine_plan_hits_cache(refine_sys, chunks):
                return chunks, refine_sys
        assert selected_chunks is not None
        return selected_chunks, refine_sys

    def _refine_plan_hits_cache(self, refine_sys: str, chunks: Sequence[Sequence[RefinementUnit]]) -> bool:
        for i in range(len(chunks)):
            base = self._refine_prompt(chunks, i)
            canon = self._refine_prompt(chunks, i, canonical_speakers=True)
            if self._lookup_checkpoint(refine_sys, base, step_prompt=canon) is not None:
                return True
            if self._lookup_checkpoint(
                refine_sys,
                "refinement-split-v1\n" + base,
                step_prompt="refinement-split-v1\n" + canon,
            ) is not None:
                return True
        return False

    async def _refine(self, client, httpx, *, prepared: PreparedTranscript | None = None) -> tuple[dict, bool]:
        req = self._req
        spoken = list(prepared.spoken_lines) if prepared is not None else [
            line for line in req.lines if getattr(line, "route", "") != "asr_gap"
        ]
        chunks, refine_sys = self._plan_refine_chunks(spoken)
        if prepared is not None and prepared.gap_anchors:
            self._refine_gap_anchors = refinement_gap_anchors(prepared.gap_anchors, spoken, chunks)

        def _is_chunk_cached(idx: int) -> bool:
            base = self._refine_prompt(chunks, idx)
            canon = self._refine_prompt(chunks, idx, canonical_speakers=True)
            return self._lookup_checkpoint(refine_sys, base, step_prompt=canon) is not None

        async def _run_chunk(index: int) -> list[dict]:
            chunk_cuts = [0]
            chunk_body = [False]
            return await self._refine_group(
                client,
                httpx,
                chunks,
                index,
                f"第 {index + 1} 段",
                f"第 {index + 1}/{len(chunks)} 段",
                refine_sys=refine_sys,
                chunk_cuts=chunk_cuts,
                chunk_body=chunk_body,
            )

        chunk_groups = await self._scheduler.run_ordered(
            len(chunks),
            _run_chunk,
            is_cached=_is_chunk_cached,
        )
        paragraphs = enforce_refinement_consistency(chunk_groups, chunks)
        payload = {"kind": "refine", "paragraphs": paragraphs}
        if not render_refinement(payload).strip():
            raise RefinementValidationError("文字稿中没有可整理的有效内容，本次结果未保存")
        return payload, len(chunks) > 1 or self._split_occurred

    async def _repair_refine_spans(
        self,
        client,
        httpx,
        chunks,
        index: int,
        label: str,
        progress_label: str,
        depth: int,
        *,
        parsed: dict | None,
        next_unit: RefinementUnit | None,
        refine_sys: str,
        chunk_cuts: list[int],
        chunk_body: list[bool],
    ) -> list[dict] | None:
        """Keep already-valid paragraphs and send targeted requests only for failing unit spans."""
        if depth >= 8:
            return None
        units = chunks[index]
        plan = partition_refinement_paragraphs(parsed, units, next_unit=next_unit)
        if plan is None:
            return None
        slots, failed_spans = plan
        self._split_occurred = True
        stage = "正在整理原文… " + progress_label
        self.progress.emit(stage + f" · 保留已通过段落，局部修复 {len(failed_spans)} 处片段…")
        by_pos = {u.source_id: pos for pos, u in enumerate(units)}
        prev_chunk_tail = list(chunks[index - 1][-1:]) if index > 0 and chunks[index - 1] else []
        next_chunk_head = [next_unit] if next_unit is not None else []

        for span_no, (slot_idx, span_units, span_err) in enumerate(failed_spans, start=1):
            first_pos = by_pos[span_units[0].source_id]
            last_pos = by_pos[span_units[-1].source_id]
            before_units = [units[first_pos - 1]] if first_pos > 0 else prev_chunk_tail
            after_units = [units[last_pos + 1]] if last_pos + 1 < len(units) else next_chunk_head
            local_chunks: list[Sequence[RefinementUnit]] = []
            if before_units:
                local_chunks.append(before_units)
            target_idx = len(local_chunks)
            local_chunks.append(span_units)
            if after_units:
                local_chunks.append(after_units)
            repair_label = f"{progress_label} · 局部修复 {span_no}/{len(failed_spans)}"
            repaired_part = await self._refine_group(
                client,
                httpx,
                local_chunks,
                target_idx,
                label,
                repair_label,
                depth + 1,
                refine_sys=refine_sys,
                chunk_cuts=chunk_cuts,
                chunk_body=chunk_body,
                initial_reason=span_err.retry_hint,
            )
            slots[slot_idx] = repaired_part

        assembled = [p for slot in slots if slot for p in slot]
        return validate_refinement({"paragraphs": assembled}, units, next_unit=next_unit)

    async def _refine_group(
        self,
        client,
        httpx,
        chunks,
        index,
        label,
        progress_label,
        depth=0,
        *,
        refine_sys: str | None = None,
        chunk_cuts: list[int] | None = None,
        chunk_body: list[bool] | None = None,
        initial_reason: str = "",
    ):
        req, units = self._req, chunks[index]
        sys_prompt = refine_sys or build_system_prompt(req.template)
        cuts_box = chunk_cuts if chunk_cuts is not None else [self._thinking.chunk_cuts]
        body_box = chunk_body if chunk_body is not None else [self._thinking.chunk_has_body]
        base_prompt = self._refine_prompt(chunks, index)
        canon_base_prompt = self._refine_prompt(chunks, index, canonical_speakers=True)
        split_prompt = "refinement-split-v1\n" + base_prompt
        canon_split_prompt = "refinement-split-v1\n" + canon_base_prompt
        # A failed parent should not be sent again when resuming its children.
        if (
            self._lookup_checkpoint(sys_prompt, base_prompt, step_prompt=canon_base_prompt) is None
            and self._lookup_checkpoint(sys_prompt, split_prompt, step_prompt=canon_split_prompt) == '{"split":true}'
        ):
            return await self._refine_split(
                client, httpx, chunks, index, label, progress_label, depth, split_prompt,
                refine_sys=sys_prompt, chunk_cuts=cuts_box, chunk_body=body_box,
                canon_split_prompt=canon_split_prompt,
            )
        next_unit = chunks[index + 1][0] if index + 1 < len(chunks) else None
        reason = initial_reason
        recheck_sent = False
        parsed = None
        was_cached = False
        stage = "正在整理原文… " + progress_label
        # One correction with feedback, independent of the job's one mode change.
        while True:
            if self._cancelled:
                raise LLMCancelled()
            self._set_active_stage(stage)
            self.progress.emit(stage + (" · 正在重新核对" if recheck_sent else ""))
            try:
                prompt = self._refine_prompt(chunks, index, retry_reason=reason)
                canon_prompt = self._refine_prompt(chunks, index, retry_reason=reason, canonical_speakers=True)
                was_cached = self._lookup_checkpoint(sys_prompt, prompt, step_prompt=canon_prompt) is not None
                raw = await self._chat(client, httpx, sys_prompt, prompt, step_prompt=canon_prompt)
                self._thinking.note_body_progress()
                parsed = extract_json(raw)
                paragraphs = self._validate_refine_reply(
                    parsed, units, next_unit, rechecked=recheck_sent, stage=stage,
                )
                break
            except (LLMTruncatedError, LLMContextError) as exc:
                if isinstance(exc, LLMTruncatedError) and exc.reasoning_only:
                    retry_off = self._note_reasoning_cut(stage=stage, chunk_cuts=cuts_box)
                    paragraphs = self._recover_reasoning_cut(
                        parsed, units, next_unit, retry_off=retry_off, stage=stage,
                        chunk_cuts=cuts_box[0], chunk_has_body=body_box[0],
                    )
                    if paragraphs is not None:
                        break
                    self._check_reasoning_limit(label, exc, chunk_cuts=cuts_box)
                    if retry_off:
                        self.progress.emit(stage + " · 模型只返回思考内容，尝试关闭思考并重试本段…")
                        continue
                elif isinstance(exc, LLMTruncatedError):
                    self._thinking.note_body_progress()
                    if split_refinement_units(units) is None and not recheck_sent:
                        reason = str(exc)
                        recheck_sent = True
                        continue
                return await self._refine_split(
                    client, httpx, chunks, index, label, progress_label, depth, split_prompt,
                    cause=exc, refine_sys=sys_prompt, chunk_cuts=cuts_box, chunk_body=body_box,
                    canon_split_prompt=canon_split_prompt,
                )
            except RefinementValidationError as exc:
                if not recheck_sent:
                    # An excerpt drops blank paragraphs and their ids, reinforcing the omission.
                    reason = (exc.retry_hint if isinstance(exc, RefinementEmptyError)
                              else refinement_retry_reason(exc.retry_hint, parsed))
                    recheck_sent = True
                    continue
                if isinstance(exc, RefinementEmptyError):
                    raise RefinementEmptyError(
                        f"{label}重新核对后仍缺少正文。本次结果未保存，请检查模型输出或更换模型"
                    ) from exc
                locally_repaired = await self._repair_refine_spans(
                    client, httpx, chunks, index, label, progress_label, depth,
                    parsed=parsed, next_unit=next_unit, refine_sys=sys_prompt,
                    chunk_cuts=cuts_box, chunk_body=body_box,
                )
                if locally_repaired is not None:
                    paragraphs = locally_repaired
                    break
                if isinstance(exc, RefinementReadabilityError):
                    raise RefinementReadabilityError(f"{label}重新整理后仍未理顺（{exc}）。本次结果未保存") from exc
                if depth < 8 and split_refinement_units(units) is not None:
                    return await self._refine_split(
                        client, httpx, chunks, index, label, progress_label, depth, split_prompt,
                        cause=exc, refine_sys=sys_prompt, chunk_cuts=cuts_box, chunk_body=body_box,
                        canon_split_prompt=canon_split_prompt,
                    )
                raise RefinementValidationError(
                    f"{label}未通过完整性检查（{exc}）。本次结果未保存，请重试或更换模型"
                ) from exc
        has_text = any(p["text"] for p in paragraphs)
        body_box[0] |= has_text
        self._thinking.chunk_has_body = body_box[0]
        if was_cached and isinstance(parsed, dict):
            chunk_snap = parsed.get("_speaker_names") if isinstance(parsed.get("_speaker_names"), dict) else {}
        else:
            chunk_snap = _speaker_snapshot(self._req.speaker_names)
        checked_payload: dict[str, Any] = {"paragraphs": paragraphs}
        if chunk_snap:
            checked_payload["_speaker_names"] = chunk_snap
        checked = json.dumps(checked_payload, ensure_ascii=False)
        self._remember(sys_prompt, base_prompt, checked, step_prompt=canon_base_prompt)
        return _remap_cached_refine_paragraphs(paragraphs, chunk_snap, self._req.speaker_names)

    async def _refine_split(
        self,
        client,
        httpx,
        chunks,
        index,
        label,
        progress_label,
        depth,
        split_prompt,
        cause=None,
        *,
        refine_sys: str | None = None,
        chunk_cuts: list[int] | None = None,
        chunk_body: list[bool] | None = None,
        canon_split_prompt: str | None = None,
    ):
        sys_prompt = refine_sys or build_system_prompt(self._req.template)
        cuts_box = chunk_cuts if chunk_cuts is not None else [self._thinking.chunk_cuts]
        body_box = chunk_body if chunk_body is not None else [self._thinking.chunk_has_body]
        units = chunks[index]
        parts = split_refinement_units(units) if depth < 8 else None
        if parts is None:
            log.warning(
                "原文精整达到拆分下限 depth=%d units=%d cause=%s requests=%d task=%s",
                depth, len(units), type(cause).__name__ if cause is not None else "", self._requests_sent, self.task_id,
            )
            resume_note = self._resume_note()
            if isinstance(cause, LLMTruncatedError) and cause.reasoning_only:
                raise RefinementValidationError(
                    f"{label}已缩小至最小处理片段，模型仍只输出思考过程、没有正文。本次结果未保存"
                    f"{resume_note}。{self._reasoning_hint()}"
                ) from cause
            raise RefinementValidationError(
                f"{label}已缩小至最小处理片段，模型仍未完整输出。本次结果未保存"
                f"{resume_note}；请换用支持更长输出的模型，或缩短文字稿后再试"
            ) from cause
        self._split_occurred = True
        detail = "未通过核对" if isinstance(cause, RefinementValidationError) else "输出空间不足"
        reasoning_only = isinstance(cause, LLMTruncatedError) and cause.reasoning_only
        if reasoning_only:
            detail = "模型只返回思考内容，未生成正文"
        self.progress.emit("正在整理原文… " + progress_label + f" · {detail}，自动拆小继续…")
        # Without a usable child, a reasoning-only cut is no evidence that the input is too long.
        eff_canon_split = canon_split_prompt or (
            "refinement-split-v1\n" + self._refine_prompt(chunks, index, canonical_speakers=True)
        )
        if not reasoning_only:
            self._remember(sys_prompt, split_prompt, '{"split":true}', step_prompt=eff_canon_split)
        children = list(chunks[:index]) + list(parts) + list(chunks[index + 1:])
        paragraphs = []
        for child in range(2):
            child_label = progress_label + (" · 子段 " if depth == 0 else ".") + str(child + 1)
            paragraphs.extend(await self._refine_group(
                client, httpx, children, index + child, label, child_label, depth + 1,
                refine_sys=sys_prompt, chunk_cuts=cuts_box, chunk_body=body_box,
            ))
            if reasoning_only and child == 0:
                self._remember(sys_prompt, split_prompt, '{"split":true}', step_prompt=eff_canon_split)
        if len(units) == 1:
            # Temporary child ids never leak into the saved source coverage.
            paragraphs = [{"source_ids": [units[0].source_id],
                           "text": "\n\n".join(p["text"] for p in paragraphs if p["text"])}]
        paragraphs = validate_refinement({"paragraphs": paragraphs}, units)
        base_prompt = self._refine_prompt(chunks, index)
        canon_base = self._refine_prompt(chunks, index, canonical_speakers=True)
        self._remember(
            sys_prompt,
            base_prompt,
            json.dumps({"paragraphs": paragraphs}, ensure_ascii=False),
            step_prompt=canon_base,
        )
        return paragraphs

    # -- pipeline ----------------------------------------------------------

    def _chunk_context(self, index: int, total: int, *, spans: list[tuple[int, int]] | None = None) -> MeetingContext:
        eff_ctx = _effective_context(self._req)
        if total <= 1:
            return eff_ctx
        span_list = spans if spans is not None else self._chunk_spans
        if index < len(span_list):
            start_ms, end_ms = span_list[index]
        else:
            start_ms, end_ms = 0, 10**12
        return _slice_context_for_span(eff_ctx, start_ms, end_ms, chunked=True)

    def _chunk_prompt(
        self,
        chunks,
        index,
        *,
        spans: list[tuple[int, int]] | None = None,
        canonical_chunks: Sequence[str] | None = None,
    ):
        source = canonical_chunks if canonical_chunks is not None and len(canonical_chunks) == len(chunks) else chunks
        context = ""
        if index:
            context += "前文（仅供理解，不重复整理）：\n" + source[index - 1][-200:] + "\n"
        if index + 1 < len(source):
            context += "后文（仅供理解，不提前整理）：\n" + source[index + 1][:200] + "\n"
        chunk_ctx = self._chunk_context(index, len(source), spans=spans)
        hints = (
            match_chunk_note_hints(self._req.context.notes_user, source[index])
            if len(source) > 1 and self._req.include_user_notes and self._req.context.notes_user.strip()
            else ()
        )
        return context + build_user_prompt(
            chunk_ctx,
            source[index],
            chunk_label=f"第 {index + 1}/{len(source)} 段" if len(source) > 1 else "",
            include_user_notes=self._req.include_user_notes,
            focus_hints=hints,
        )

    def _minutes_plan_hits_cache(
        self,
        system: str,
        chunks: Sequence[str],
        spans: list[tuple[int, int]],
        *,
        canonical_chunks: Sequence[str] | None = None,
    ) -> bool:
        for i in range(len(chunks)):
            prompt = self._chunk_prompt(chunks, i, spans=spans)
            canon = self._chunk_prompt(chunks, i, spans=spans, canonical_chunks=canonical_chunks)
            if self._lookup_checkpoint(system, prompt, step_prompt=canon) is not None:
                return True
            if self._lookup_checkpoint(
                system,
                "minutes-split-v1\n" + prompt,
                step_prompt="minutes-split-v1\n" + canon,
            ) is not None:
                return True
        return False

    def _plan_chunks(self, system):
        req = self._req
        planned = plan_chunk_budget(
            is_refinement=False,
            chunk_chars=req.chunk_chars,
            context_window_tokens=req.context_window_tokens,
            max_output_tokens=req.max_output_tokens,
            disable_thinking=req.disable_thinking,
            dynamic_chunking=req.dynamic_chunking,
        )
        fallback_default = max(64, int(req.chunk_chars))
        candidates: list[tuple[int, bool]] = [(planned, req.dynamic_chunking)]
        if req.checkpoints:
            for cand_tuple in ((fallback_default, True), (fallback_default, False)):
                if cand_tuple not in candidates:
                    candidates.append(cand_tuple)

        merge_system: str | None = None
        eff_ctx = _effective_context(req)
        chosen: tuple[list[str], list[tuple[int, int]], list[str]] | None = None

        for cand_size, semantic in candidates:
            size = cand_size
            while True:
                try:
                    chunk_items = chunk_transcript_with_spans(
                        req.lines, req.speaker_names, max_chars=size,
                        show_speakers=req.speakers_distinguished, show_times=req.timestamps_available,
                        label_unknown=req.label_unknown,
                        show_source_ids=req.include_source_ids,
                        semantic_breaks=semantic,
                    )
                except ValueError as exc:
                    raise LLMContextError(str(exc)) from exc
                chunks = [item[0] for item in chunk_items]
                spans = [(item[1], item[2]) for item in chunk_items]
                canon_chunks = (
                    [
                        item[0]
                        for item in chunk_transcript_with_spans(
                            req.lines, {}, max_chars=size,
                            show_speakers=req.speakers_distinguished, show_times=req.timestamps_available,
                            label_unknown=req.label_unknown,
                            show_source_ids=req.include_source_ids,
                            semantic_breaks=semantic,
                        )
                    ]
                    if req.speaker_names
                    else chunks
                )
                if len(chunks) > 1:
                    if merge_system is None:
                        merge_system = build_merge_system_prompt(
                            req.template,
                            output_language=req.output_language,
                            speakers_distinguished=req.speakers_distinguished,
                            timestamps_available=req.timestamps_available,
                            include_source_ids=req.include_source_ids,
                        )
                    if not self._fits(
                        merge_system,
                        build_merge_prompt(eff_ctx, [{"summary": ""}], include_user_notes=req.include_user_notes),
                    ):
                        raise LLMContextError("提示词、笔记或术语表过长，请缩短内容或调整模型上下文设置")
                if all(self._fits(system, self._chunk_prompt(chunks, i, spans=spans)) for i in range(len(chunks))):
                    break
                if size <= 64:
                    raise LLMContextError("提示词、笔记或术语表过长，请缩短内容或调整模型上下文设置")
                size = max(64, size // 2)
            if chosen is None:
                chosen = (chunks, spans, canon_chunks)
                if not req.checkpoints or self._minutes_plan_hits_cache(
                    system, chunks, spans, canonical_chunks=canon_chunks
                ):
                    self._chunk_spans = spans
                    self._canonical_chunks = canon_chunks
                    return chunks
            elif self._minutes_plan_hits_cache(system, chunks, spans, canonical_chunks=canon_chunks):
                self._chunk_spans = spans
                self._canonical_chunks = canon_chunks
                return chunks

        assert chosen is not None
        self._chunk_spans = chosen[1]
        self._canonical_chunks = chosen[2]
        return chosen[0]

    async def _split_summarize(
        self,
        client,
        httpx,
        system: str,
        text: str,
        prompt: str,
        depth: int,
        *,
        active_ctx: MeetingContext,
        eff_ctx: MeetingContext,
        chunk_context: MeetingContext | None,
        stage: str,
        chunk_cuts: list[int],
        split_prompt: str,
        reasoning_only: bool,
        step_prompt: str | None = None,
    ) -> dict[str, Any]:
        self._split_occurred = True
        self.progress.emit(stage + " · 内容较长，正在细分处理…")
        eff_step_prompt = step_prompt if step_prompt is not None else prompt
        canon_split_prompt = "minutes-split-v1\n" + eff_step_prompt
        if not reasoning_only:
            self._remember(system, split_prompt, '{"split":true}', step_prompt=canon_split_prompt)
        left_text, right_text = _split_chunk(text)
        left_start, left_end, right_start, right_end = _split_text_spans(left_text, right_text)
        left_ctx = _slice_context_for_span(active_ctx, left_start, left_end, chunked=True)
        right_ctx = _slice_context_for_span(active_ctx, right_start, right_end, chunked=True)
        raw_notes = self._req.context.notes_user if self._req.include_user_notes else ""
        left_hints = match_chunk_note_hints(raw_notes, left_text) if raw_notes.strip() else ()
        right_hints = match_chunk_note_hints(raw_notes, right_text) if raw_notes.strip() else ()
        left = await self._summarize(
            client, httpx, system, left_text,
            build_user_prompt(
                left_ctx, left_text, include_user_notes=self._req.include_user_notes, focus_hints=left_hints,
            ), depth + 1,
            allow_markdown_fallback=True, chunk_context=left_ctx, stage=stage, chunk_cuts=chunk_cuts,
        )
        if reasoning_only:
            self._remember(system, split_prompt, '{"split":true}', step_prompt=canon_split_prompt)
        right = await self._summarize(
            client, httpx, system, right_text,
            build_user_prompt(
                right_ctx, right_text, include_user_notes=self._req.include_user_notes, focus_hints=right_hints,
            ), depth + 1,
            allow_markdown_fallback=True, chunk_context=right_ctx, stage=stage, chunk_cuts=chunk_cuts,
        )
        merge_ctx = active_ctx if chunk_context is not None else eff_ctx
        payload = await self._merge(client, httpx, [left, right], merge_context=merge_ctx)
        tagged = _tag_checkpoint_speakers(payload, self._req.speaker_names, trusted_existing=False)
        self._remember(system, prompt, json.dumps(tagged, ensure_ascii=False), step_prompt=eff_step_prompt)
        return _remap_cached_speakers(tagged, self._req.speaker_names)

    async def _summarize(
        self,
        client,
        httpx,
        system,
        text,
        prompt,
        depth=0,
        *,
        allow_markdown_fallback: bool = False,
        chunk_context: MeetingContext | None = None,
        stage: str | None = None,
        chunk_cuts: list[int] | None = None,
        step_prompt: str | None = None,
    ):
        active_stage = stage or self._stage
        cuts_box = chunk_cuts if chunk_cuts is not None else [0]
        eff_ctx = _effective_context(self._req)
        active_ctx = chunk_context if chunk_context is not None else eff_ctx
        eff_step_prompt = step_prompt if step_prompt is not None else prompt
        split_prompt = "minutes-split-v1\n" + prompt
        canon_split_prompt = "minutes-split-v1\n" + eff_step_prompt
        if (
            self._lookup_checkpoint(system, prompt, step_prompt=eff_step_prompt) is None
            and self._lookup_checkpoint(system, split_prompt, step_prompt=canon_split_prompt) == '{"split":true}'
            and len(text) >= 128
            and depth < 8
        ):
            return await self._split_summarize(
                client, httpx, system, text, prompt, depth,
                active_ctx=active_ctx, eff_ctx=eff_ctx, chunk_context=chunk_context,
                stage=active_stage, chunk_cuts=cuts_box, split_prompt=split_prompt,
                reasoning_only=False, step_prompt=eff_step_prompt,
            )

        was_cached = False
        while True:
            self._set_active_stage(active_stage)
            try:
                was_cached = self._lookup_checkpoint(system, prompt, step_prompt=eff_step_prompt) is not None
                raw = await self._chat(client, httpx, system, prompt, step_prompt=eff_step_prompt)
                self._thinking.note_body_progress()
                break
            except (LLMContextError, LLMTruncatedError) as exc:
                reasoning_only = isinstance(exc, LLMTruncatedError) and exc.reasoning_only
                if reasoning_only:
                    retry_off = self._note_reasoning_cut(stage=active_stage, chunk_cuts=cuts_box)
                    self._check_reasoning_limit(active_stage, exc, chunk_cuts=cuts_box)
                    if retry_off:
                        self.progress.emit(active_stage + " · 模型只返回思考内容，尝试关闭思考并重试…")
                        continue
                elif isinstance(exc, LLMTruncatedError):
                    self._thinking.note_body_progress()
                if len(text) < 128 or depth >= 8:
                    raise
                return await self._split_summarize(
                    client, httpx, system, text, prompt, depth,
                    active_ctx=active_ctx, eff_ctx=eff_ctx, chunk_context=chunk_context,
                    stage=active_stage, chunk_cuts=cuts_box, split_prompt=split_prompt,
                    reasoning_only=reasoning_only, step_prompt=eff_step_prompt,
                )

        payload = extract_json(raw)
        if payload is None:
            if not allow_markdown_fallback:
                raise LLMResponseError(active_stage + "返回的不是 JSON")
            payload = await self._markdown_chunk_fallback(client, httpx, raw, text, active_ctx, stage=active_stage)
            tagged = _tag_checkpoint_speakers(payload, self._req.speaker_names, trusted_existing=False)
            self._remember(system, prompt, json.dumps(tagged, ensure_ascii=False), step_prompt=eff_step_prompt)
            return _remap_cached_speakers(tagged, self._req.speaker_names)
        try:
            validate_minutes(payload)
        except LLMResponseError:
            if not allow_markdown_fallback:
                raise
            log.warning("%s的 JSON 未通过结构校验，改用 Markdown 兜底", active_stage)
            payload = await self._markdown_chunk_fallback(client, httpx, raw, text, active_ctx, stage=active_stage)
            tagged = _tag_checkpoint_speakers(payload, self._req.speaker_names, trusted_existing=False)
            self._remember(system, prompt, json.dumps(tagged, ensure_ascii=False), step_prompt=eff_step_prompt)
            return _remap_cached_speakers(tagged, self._req.speaker_names)
        tagged = _tag_checkpoint_speakers(payload, self._req.speaker_names, trusted_existing=was_cached)
        self._remember(system, prompt, json.dumps(tagged, ensure_ascii=False), step_prompt=eff_step_prompt)
        return _remap_cached_speakers(tagged, self._req.speaker_names)

    async def _markdown_chunk_fallback(
        self,
        client,
        httpx,
        initial_raw: str,
        chunk_text: str,
        chunk_ctx: MeetingContext,
        *,
        stage: str | None = None,
    ) -> dict[str, Any]:
        """Recover a structured partial when a model answers a chunk in Markdown."""
        active_stage = stage or self._stage
        try:
            md_text = validate_markdown(initial_raw)
        except LLMResponseError:
            log.warning("%s未返回 JSON，改用 Markdown 兜底重试", active_stage)
            self.progress.emit(active_stage + " · 改用 Markdown 兜底重试…")
            md_system = build_markdown_system_prompt(
                self._req.template,
                output_language=self._req.output_language,
                speakers_distinguished=self._req.speakers_distinguished,
                timestamps_available=self._req.timestamps_available,
            )
            md_user = build_user_prompt(
                chunk_ctx, chunk_text, include_user_notes=self._req.include_user_notes
            )
            self._set_active_stage(active_stage)
            md_raw = await self._chat(client, httpx, md_system, md_user)
            try:
                md_text = validate_markdown(md_raw)
            except LLMResponseError as exc:
                raise LLMResponseError(f"{active_stage}返回的不是 JSON") from exc
        return validate_minutes(_markdown_to_partial(md_text, self._req.template))

    @staticmethod
    def _partial_tokens(parts: Sequence[Any]) -> float:
        return sum(_estimate_text_tokens(json.dumps(part, ensure_ascii=False)) for part in parts)

    def _note_merge_fallback(self, level: int, parts: int, reason: str) -> None:
        self._merge_fallbacks += 1
        log.warning(
            "纪要合并改为按顺序保留分段 level=%d parts=%d reason=%s merge_cap=%d task=%s",
            level, parts, reason, self._merge_cap, self.task_id,
        )

    async def _merge(
        self,
        client,
        httpx,
        partials,
        *,
        merge_context: MeetingContext | None = None,
        _is_submerge: bool = False,
    ):
        ctx = merge_context if merge_context is not None else _effective_context(self._req)
        inc_notes = self._req.include_user_notes
        system = build_merge_system_prompt(
            self._req.template, output_language=self._req.output_language,
            speakers_distinguished=self._req.speakers_distinguished,
            timestamps_available=self._req.timestamps_available,
            include_source_ids=self._req.include_source_ids,
        )
        level = 0
        used_fallback_last = False
        while len(partials) > 1:
            level += 1
            groups, current = [], []
            for part in partials:
                # A merge answers within the output budget: bound the group by
                # its estimated size as well as by the input window, so a merge
                # that was cut off is not rebuilt at the same size next round.
                if current and (
                    not self._fits(system, build_merge_prompt(ctx, current + [part], include_user_notes=inc_notes))
                    or self._partial_tokens(current + [part]) > self._merge_cap
                ):
                    groups.append(current)
                    current = []
                current.append(part)
            if current:
                groups.append(current)
            if len(groups) == len(partials):
                # Never send an unbounded final merge or discard already valid sections.
                self._note_merge_fallback(level, len(partials), "no_mergeable_group")
                self.progress.emit("各段纪要已完成，正在按顺序保留内容…")
                return _concat_partials(
                    partials,
                    context=None if _is_submerge else ctx,
                    template=self._req.template,
                    timestamps_available=self._req.timestamps_available,
                    mark_unverified=True,
                )
            merged = []
            used_fallback_last = False
            for index, group in enumerate(groups):
                if len(group) == 1:
                    merged.append(group[0])
                    continue
                merge_stage = f"正在合并各段纪要… 第 {level} 轮 {index + 1}/{len(groups)} 组"
                self._set_active_stage(merge_stage)
                self.progress.emit(merge_stage)
                prompt = build_merge_prompt(ctx, group, include_user_notes=inc_notes)
                merge_cuts = [0]
                try:
                    raw = await self._chat(client, httpx, system, prompt)
                    self._thinking.note_body_progress()
                    payload = validate_minutes(extract_json(raw))
                    self._remember(system, prompt, raw)
                    merged.append(_preserve_facts(payload, group))
                except (LLMContextError, LLMTruncatedError) as exc:
                    if isinstance(exc, LLMTruncatedError) and exc.reasoning_only:
                        # Disable thinking for sub-merges while still shrinking the group cap
                        # so an oversized merge is never resent at the exact same size.
                        self._note_reasoning_cut(stage=merge_stage, chunk_cuts=merge_cuts)
                    elif isinstance(exc, LLMTruncatedError):
                        self._thinking.note_body_progress()
                    size = int(self._partial_tokens(group))
                    self._merge_cap = max(256, min(self._merge_cap, size * 3 // 5))
                    if len(group) > 2:
                        mid = len(group) // 2
                        merged.extend([
                            await self._merge(client, httpx, group[:mid], merge_context=ctx, _is_submerge=True),
                            await self._merge(client, httpx, group[mid:], merge_context=ctx, _is_submerge=True),
                        ])
                    else:
                        used_fallback_last = True
                        self._note_merge_fallback(level, len(group), type(exc).__name__)
                        merged.append(_concat_partials(group))
                except LLMResponseError:
                    self.progress.emit("合并结果未通过校验，正在保留已完成的分段纪要…")
                    used_fallback_last = True
                    self._note_merge_fallback(level, len(group), "invalid_merge")
                    merged.append(_concat_partials(group))
            partials = merged
        result = partials[0]
        if _is_submerge:
            return result
        if used_fallback_last:
            result = _preserve_unmerged_user_context(
                result,
                ctx,
                template=self._req.template,
                timestamps_available=self._req.timestamps_available,
                mark_unverified=True,
            )
        elif merge_context is None and inc_notes and ctx.notes_user.strip():
            result = _preserve_unmerged_user_context(
                result,
                ctx,
                template=self._req.template,
                timestamps_available=self._req.timestamps_available,
                include_marks=False,
                mark_unverified=True,
            )
        return result

    def run(self) -> None:
        if self._cancelled:
            return
        req = self._req
        action = "原文精整" if req.template.is_refinement else "纪要生成"
        started = time.monotonic()
        try:
            import httpx

            problem = api_url_error(
                req.api_url,
                proxy_bypass_suffixes=req.proxy_bypass_suffixes,
            )
            if problem:
                self.error.emit(problem)
                return
            if not req.lines:
                self.error.emit("文字稿为空，无法生成纪要")
                return

            if req.max_output_tokens <= 0 or req.context_window_tokens <= req.max_output_tokens + 2048:
                raise LLMContextError("模型上下文预算不足，请检查输入与输出上限设置")
            log.info(
                "%s任务开始 task=%s template=%s model=%s lines=%d max_output_tokens=%d"
                " context_window_tokens=%d checkpoints=%d",
                action, self.task_id, req.template.id, normalize_model_name(req.model_name), len(req.lines),
                req.max_output_tokens, req.context_window_tokens, len(req.checkpoints),
            )
            self._cancellation.run(self._run_pipeline(httpx, started))
        except LLMCancelled:
            log.info("纪要生成已取消 task=%s requests=%d", self.task_id, self._requests_sent)
        except Exception as exc:
            if self._cancelled:
                return
            self.transient_failure = is_transient_failure(exc)
            log.warning(
                "%s任务失败 task=%s stage=%s cause=%s transient=%s requests=%d reused=%d"
                " merge_fallbacks=%d elapsed=%.1fs",
                action, self.task_id, self._stage.split(" · ")[0], type(exc).__name__, self.transient_failure,
                self._requests_sent, self._steps_reused, self._merge_fallbacks, time.monotonic() - started,
            )
            log.error("纪要生成失败: %s", redact_url_query_secrets(str(exc)))
            self.error.emit(user_failure_message(action, exc))

    async def _run_pipeline(self, httpx, started):
        req = self._req
        prepared = prepare_transcript(
            req.lines,
            req.speaker_names,
            speakers_distinguished=req.speakers_distinguished,
            label_unknown=req.label_unknown,
        )
        transcript_text = (
            ""
            if req.template.is_refinement
            else render_transcript(
                req.lines, req.speaker_names,
                show_speakers=req.speakers_distinguished, show_times=req.timestamps_available,
                label_unknown=req.label_unknown,
            )
        )
        system_prompt = build_system_prompt(
            req.template, output_language=req.output_language,
            speakers_distinguished=req.speakers_distinguished, timestamps_available=req.timestamps_available,
            include_source_ids=req.include_source_ids,
        )
        chunks = self._plan_chunks(system_prompt) if not req.template.is_refinement else []
        chunked = len(chunks) > 1
        timeout = httpx.Timeout(req.timeout_sec, connect=min(10, req.timeout_sec), write=30, pool=10)
        async with httpx.AsyncClient(
            timeout=timeout,
            **http_client_options(req.proxy_mode, req.api_url, req.proxy_bypass_suffixes),
        ) as client:
            payload: dict[str, Any] | None
            markdown_text = ""
            if req.template.is_refinement:
                payload, chunked = await self._refine(client, httpx, prepared=prepared)
            elif not chunked:
                self._stage = "正在生成纪要…"
                self.progress.emit(self._stage)
                try:
                    payload = await self._summarize(
                        client, httpx, system_prompt, chunks[0], self._chunk_prompt(chunks, 0),
                        stage=self._stage,
                        step_prompt=self._chunk_prompt(chunks, 0, canonical_chunks=self._canonical_chunks),
                    )
                except LLMResponseError as exc:
                    if (
                        isinstance(exc, (LLMContextError, LLMTruncatedError))
                        or "不是 JSON" not in str(exc)
                        or "只返回思考内容" in str(exc)
                    ):
                        raise
                    payload = None
                    log.warning("纪要模型未返回 JSON，改用纯 Markdown 提示词重试")
                    self.progress.emit("模型未返回结构化结果，改用 Markdown 重试…")
                    self._preview_markdown = True
                    self._set_active_stage(self._stage)
                    markdown_text = await self._chat(
                        client, httpx,
                        build_markdown_system_prompt(
                            req.template, output_language=req.output_language,
                            speakers_distinguished=req.speakers_distinguished,
                            timestamps_available=req.timestamps_available,
                        ),
                        build_user_prompt(
                            _effective_context(req),
                            chunks[0],
                            include_user_notes=req.include_user_notes,
                        ),
                    )
                    markdown_text = validate_markdown(markdown_text)
            else:
                def _is_minutes_cached(idx: int) -> bool:
                    return (
                        self._lookup_checkpoint(
                            system_prompt,
                            self._chunk_prompt(chunks, idx),
                            step_prompt=self._chunk_prompt(chunks, idx, canonical_chunks=self._canonical_chunks),
                        )
                        is not None
                    )

                async def _run_minutes_chunk(idx: int) -> dict[str, Any]:
                    stage = f"正在生成纪要… 第 {idx + 1}/{len(chunks)} 段"
                    self.progress.emit(stage)
                    chunk_ctx = self._chunk_context(idx, len(chunks))
                    return await self._summarize(
                        client,
                        httpx,
                        system_prompt,
                        chunks[idx],
                        self._chunk_prompt(chunks, idx),
                        allow_markdown_fallback=True,
                        chunk_context=chunk_ctx,
                        stage=stage,
                        chunk_cuts=[0],
                        step_prompt=self._chunk_prompt(chunks, idx, canonical_chunks=self._canonical_chunks),
                    )

                partials = await self._scheduler.run_ordered(
                    len(chunks),
                    _run_minutes_chunk,
                    is_cached=_is_minutes_cached,
                )
                payload = await self._merge(client, httpx, partials)

        if self._cancelled:
            return
        quality_grade = "complete"
        if payload is not None:
            # Owned metadata: do not accept a name map supplied by the model.
            payload.pop("_speaker_names", None)
            if not req.template.is_refinement:
                enforce_minutes_consistency(
                    payload,
                    prepared=prepared,
                    speaker_names=req.speaker_names,
                    timestamps_available=req.timestamps_available,
                )
            if not req.timestamps_available:
                clear_timeline(payload)
            if req.speaker_names:
                payload["_speaker_names"] = {str(sid): name for sid, name in req.speaker_names.items()}
            quality_grade = annotate_quality_metadata(
                payload,
                verbatim_fallbacks=self._verbatim_fallbacks,
                merge_fallbacks=self._merge_fallbacks,
            )
            lookup_extra = "\n".join(
                part.strip()
                for part in (
                    req.context.agenda,
                    req.context.notes_user if req.include_user_notes else "",
                )
                if (part or "").strip()
            )
            markdown = render_markdown(
                payload,
                template=req.template,
                title_fallback=req.title_fallback,
                duration_ms=req.duration_ms,
                transcript_text=transcript_text,
                speaker_names=req.speaker_names,
                meta_lines=req.meta_lines,
                extra_lookup_text=lookup_extra,
            )
            json_payload = json.dumps(payload, ensure_ascii=False)
        else:
            if not req.timestamps_available:
                markdown_text = strip_clock_citations(markdown_text)
            markdown = apply_speaker_names(markdown_text.strip(), req.speaker_names) + "\n"
            json_payload = ""
        if req.template.is_refinement and prepared.gap_lines:
            if payload is not None and self._refine_gap_anchors:
                # Put each recognition gap back where it happened, not at the end.
                placed = render_refinement(
                    dict(canonicalize_speaker_payload(payload)), gap_anchors=self._refine_gap_anchors,
                )
                markdown = apply_speaker_names(placed, req.speaker_names)
            else:
                markdown = markdown.rstrip() + "\n\n" + "\n\n".join(prepared.gap_lines) + "\n"
        log.info(
            "%s任务完成 task=%s chunked=%s requests=%d reused=%d merge_fallbacks=%d"
            " verbatim_fallbacks=%d grade=%s output_chars=%d elapsed=%.1fs",
            "原文精整" if req.template.is_refinement else "纪要生成", self.task_id, chunked or self._split_occurred,
            self._requests_sent, self._steps_reused, self._merge_fallbacks, self._verbatim_fallbacks, quality_grade,
            len(markdown), time.monotonic() - started,
        )
        self.finished_ok.emit(
            MinutesResult(
                json_payload=json_payload,
                markdown=markdown,
                chunked=chunked or self._split_occurred,
                duration_ms=int((time.monotonic() - started) * 1000),
                model=req.model_name,
                template_id=req.template.id,
                quality_grade=quality_grade,
                verbatim_fallbacks=self._verbatim_fallbacks,
                merge_fallbacks=self._merge_fallbacks,
            )
        )


_FACT_NORM_RE = re.compile(r"[\s,，。；;：:！!？?、\-—·()（）\[\]\"'“”‘’]+")
_MD_TS_TRAIL_RE = re.compile(r"\s*\[(\d{1,}:\d{2}:\d{2})\]\s*$")
_MD_ACTION_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)、])\s*(?:\[[ xX]\]\s*)?)?(?P<task>.+?)"
    r"(?:(?:\s+[—\-]+|\s*—+)\s*@?(?P<owner>[^·\[\n]+?))?"
    r"(?:\s*·\s*(?P<due>[^\[\n]+?))?"
    r"(?:\s*\[(?P<ts>\d{1,}:\d{2}:\d{2})\])?\s*$"
)
_INLINE_TS_RE = re.compile(r"\[(\d{1,}:\d{2}:\d{2})\]")


def _slice_context_for_span(
    context: MeetingContext, start_ms: int, end_ms: int, *, chunked: bool
) -> MeetingContext:
    if not chunked:
        return context
    sliced_marks = [
        (offset_ms, note)
        for offset_ms, note in context.marks
        if start_ms <= int(offset_ms) <= end_ms
    ]
    return MeetingContext(
        title=context.title,
        started_at_text=context.started_at_text,
        participants=context.participants,
        agenda=context.agenda,
        # Map chunks must not see the full notes. Repeating them in every
        # segment makes the model treat private notes as spoken facts.
        # The final merge still receives the notes.
        notes_user="",
        marks=sliced_marks,
        glossary_terms=list(context.glossary_terms),
    )


def _split_text_spans(left_text: str, right_text: str) -> tuple[int, int, int, int]:
    left_ts = [t for m in _INLINE_TS_RE.finditer(left_text) if (t := parse_timestamp(m.group(1))) is not None]
    right_ts = [t for m in _INLINE_TS_RE.finditer(right_text) if (t := parse_timestamp(m.group(1))) is not None]
    left_start = min(left_ts) if left_ts else 0
    if right_ts:
        right_start = min(right_ts)
        left_end = max(max(left_ts) if left_ts else 0, right_start - 1) if right_start > left_start else max(left_ts or [0])
        right_end = max(max(right_ts), 10**12)
    else:
        left_end = max(left_ts) if left_ts else 10**12
        right_start = left_end + 1 if left_ts else 0
        right_end = 10**12
    return left_start, left_end, right_start, right_end


def _markdown_to_partial(markdown_text: str, template: MinutesTemplate) -> dict[str, Any]:
    """Parse a fallback Markdown chunk summary into the canonical minutes dict."""
    partial: dict[str, Any] = {
        "title": "",
        "summary": "",
        "topics": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
        "chapters": [],
        "speakers": [],
    }
    heading_map: dict[str, str] = {}
    for sec_key, default_title in SECTION_TITLES.items():
        heading_map[default_title] = sec_key
        heading_map[section_title(template, sec_key)] = sec_key

    current_sec = ""
    current_topic: dict[str, Any] | None = None
    summary_lines: list[str] = []
    fallback_body: list[str] = []

    for raw_line in markdown_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```"):
            continue
        if line.startswith("# ") and not partial["title"]:
            partial["title"] = line[2:].strip()
            continue
        if line.startswith("## "):
            heading = line[3:].strip()
            current_sec = heading_map.get(heading, "")
            current_topic = None
            continue
        if line == "本场未识别到":
            continue
        if current_sec == SECTION_SUMMARY:
            summary_lines.append(re.sub(r"^[-*+]\s+", "", line))
        elif current_sec == SECTION_TOPICS:
            if line.startswith("### "):
                current_topic = {"title": line[4:].strip(), "points": []}
                partial["topics"].append(current_topic)
            else:
                bullet = re.sub(r"^[-*+]\s+", "", line)
                ts_match = _MD_TS_TRAIL_RE.search(bullet)
                ts = ts_match.group(1) if ts_match else ""
                text = bullet[:ts_match.start()].strip() if ts_match else bullet.strip()
                if text:
                    if current_topic is None:
                        current_topic = {"title": "讨论要点", "points": []}
                        partial["topics"].append(current_topic)
                    current_topic["points"].append({"text": text, "ts": ts})
        elif current_sec in (SECTION_DECISIONS, SECTION_OPEN_QUESTIONS):
            bullet = re.sub(r"^[-*+]\s+", "", line)
            ts_match = _MD_TS_TRAIL_RE.search(bullet)
            ts = ts_match.group(1) if ts_match else ""
            text = bullet[:ts_match.start()].strip() if ts_match else bullet.strip()
            if text:
                partial[current_sec].append({"text": text, "ts": ts})
        elif current_sec == SECTION_ACTION_ITEMS:
            m = _MD_ACTION_RE.match(line)
            if m and m.group("task").strip():
                owner = (m.group("owner") or "").strip()
                due = (m.group("due") or "").strip()
                partial["action_items"].append({
                    "task": m.group("task").strip(),
                    "owner": "" if owner == "未指定" else owner,
                    "due": "" if due == "未提及" else due,
                    "ts": (m.group("ts") or "").strip(),
                })
        elif current_sec == SECTION_CHAPTERS:
            bullet = re.sub(r"^[-*+]\s+", "", line).replace("**", "").strip()
            m_ch = re.match(
                r"^(?:\[(?P<start>\d{1,}:\d{2}:\d{2})\](?:\s*[–—\-~～至到]+\s*\[(?P<end>\d{1,}:\d{2}:\d{2})\])?\s*)?"
                r"(?P<body>.+)$",
                bullet,
            ) if bullet else None
            if m_ch:
                ch_start = (m_ch.group("start") or "").strip()
                ch_end = (m_ch.group("end") or "").strip()
                ch_body = m_ch.group("body").strip()
                if "：" in ch_body:
                    ch_title, ch_sum = ch_body.split("：", 1)
                elif ":" in ch_body and not re.match(r"^\d{1,2}:\d{2}", ch_body):
                    ch_title, ch_sum = ch_body.split(":", 1)
                else:
                    ch_title, ch_sum = ch_body, ""
                ch_title = ch_title.strip()
                if ch_title:
                    partial["chapters"].append({
                        "title": ch_title,
                        "start": ch_start,
                        "end": ch_end,
                        "summary": ch_sum.strip(),
                    })
        elif current_sec == SECTION_SPEAKERS:
            bullet = re.sub(r"^[-*+]\s+", "", line).replace("**", "")
            if "：" in bullet:
                sp_label, sp_sum = bullet.split("：", 1)
            elif ":" in bullet:
                sp_label, sp_sum = bullet.split(":", 1)
            else:
                sp_label, sp_sum = bullet, ""
            sp_label = re.sub(r"（可能是.*?）", "", sp_label).strip()
            if sp_label:
                partial["speakers"].append({"label": sp_label, "summary": sp_sum.strip()})
        else:
            if not line.startswith("#"):
                fallback_body.append(re.sub(r"^[-*+]\s+", "", line))

    if summary_lines:
        partial["summary"] = "\n".join(summary_lines).strip()
    elif not any(partial[k] for k in ("topics", "decisions", "action_items", "open_questions", "chapters", "speakers")):
        partial["summary"] = "\n".join(fallback_body).strip()
    return partial


def _fact_signature(item: Any, key: str) -> str:
    if not isinstance(item, dict):
        return _FACT_NORM_RE.sub("", str(item or "")).lower()
    primary_field = "task" if key == "action_items" else "text"
    primary = _FACT_NORM_RE.sub("", str(item.get(primary_field, "") or "")).lower()
    if key == "action_items":
        owner = _FACT_NORM_RE.sub("", str(item.get("owner", "") or "")).lower()
        return f"{primary}@{owner}" if owner else primary
    return primary


def _merge_source_id_lists(primary: Any, secondary: Any, *, limit: int = 6) -> list[int]:
    merged: list[int] = []
    for pool in (primary, secondary):
        if not isinstance(pool, list):
            continue
        for val in pool:
            if isinstance(val, int) and not isinstance(val, bool) and val > 0 and val not in merged:
                merged.append(val)
                if len(merged) >= limit:
                    return merged
    return merged


def _dedup_fact_items(items: Sequence[Any], key: str, source_lookup: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    pos_by_sig: dict[str, int] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        sig = _fact_signature(entry, key)
        if not sig:
            continue
        if source_lookup and sig in source_lookup:
            src = source_lookup[sig]
            for attr in ("ts", "owner", "due"):
                if attr in src and not str(entry.get(attr, "") or "").strip() and str(src.get(attr, "") or "").strip():
                    entry[attr] = src[attr]
            backfilled_ids = _merge_source_id_lists(entry.get("source_ids"), src.get("source_ids"))
            if backfilled_ids:
                entry["source_ids"] = backfilled_ids
        if sig in pos_by_sig:
            existing = deduped[pos_by_sig[sig]]
            for attr in ("ts", "owner", "due"):
                if not str(existing.get(attr, "") or "").strip() and str(entry.get(attr, "") or "").strip():
                    existing[attr] = entry[attr]
            combined_ids = _merge_source_id_lists(existing.get("source_ids"), entry.get("source_ids"))
            if combined_ids:
                existing["source_ids"] = combined_ids
            continue
        pos_by_sig[sig] = len(deduped)
        deduped.append(entry)
    return deduped


def _action_item_cancelled(task: str, partials, payload) -> bool:
    """Drop a backfilled task when a later chunk or the merge cancelled it."""
    needle = re.sub(r"\s+", "", str(task or ""))
    if len(needle) < 2:
        return False
    blobs: list[str] = []
    for part in list(partials or []) + [payload]:
        if not isinstance(part, dict):
            continue
        blobs.append(str(part.get("summary") or ""))
        for item in part.get("decisions") or []:
            if isinstance(item, dict):
                blobs.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                blobs.append(item)
    cancel = re.compile(r"取消|撤销|不再|作罢")
    for blob in blobs:
        compact = re.sub(r"\s+", "", blob)
        if needle in compact and cancel.search(compact):
            return True
    return False


def _preserve_facts(payload, partials):
    """Respect the merge model's consolidated conclusions (so overturned early
    items stay dropped), deduplicate paraphrased/repeated entries, and only
    backfill from source chunks when a section was accidentally omitted."""
    multi_chunk = len(partials) > 1
    for key in ("decisions", "action_items", "open_questions"):
        source_items: list[dict[str, Any]] = []
        for part in partials:
            if isinstance(part, dict):
                for item in part.get(key) or []:
                    if isinstance(item, dict):
                        source_items.append(item)
        deduped_sources = _dedup_fact_items(source_items, key)
        source_by_sig = {_fact_signature(it, key): it for it in deduped_sources}
        merged_items = payload.get(key) if isinstance(payload.get(key), list) else None
        if merged_items is not None:
            # An explicit list, including [], is the merge conclusion.
            payload[key] = _dedup_fact_items(merged_items, key, source_lookup=source_by_sig)
        elif key == "action_items":
            # Backfill only when the merge omitted the field or returned null.
            payload[key] = [
                item for item in deduped_sources
                if not _action_item_cancelled(str(item.get("task") or ""), partials, payload)
            ]
        elif merged_items is None or not multi_chunk:
            payload[key] = deduped_sources
        else:
            payload[key] = []
    return payload


# Matched with ``match(text, pos)``: anchored at ``pos`` (a line start).
_LINE_PREFIX_RE = re.compile(
    r"(?:\[#\d+\]\s+)?(?:\[\d{1,}:\d{2}:\d{2}\](?:\s+[^\s\[\]：][^\n：]{0,23}：|\s*)|[^\n\[\]：]{1,24}：)|\[#\d+\]\s+"
)


def _split_chunk(text):
    cut = len(text) // 2
    newline = text.rfind("\n", 0, cut)
    if newline > len(text) // 4:
        return text[:newline], text[newline + 1:]
    # Mid-line cut: the right half keeps the ``[ts] speaker：`` prefix of the
    # line it came from, never the first line's (that would hand one
    # speaker's words to another, at the wrong time).
    line_start = text.rfind("\n", 0, cut) + 1
    prefix = _LINE_PREFIX_RE.match(text, line_start)
    if prefix is not None and prefix.end() <= cut:
        return text[:cut], prefix.group(0) + text[cut:]
    return text[:cut], text[cut:]


def _collect_merged_fact_haystack(payload: dict[str, Any]) -> str:
    fragments: list[str] = []

    def _walk(val: Any) -> None:
        if isinstance(val, str):
            fragments.append(_FACT_NORM_RE.sub("", val).casefold())
        elif isinstance(val, list):
            for item in val:
                _walk(item)
        elif isinstance(val, dict):
            for k, v in val.items():
                if not str(k).startswith("_"):
                    _walk(v)

    _walk(payload)
    return " ".join(f for f in fragments if f)


def _preserve_unmerged_user_context(
    merged: dict[str, Any],
    context: MeetingContext | None,
    *,
    template: MinutesTemplate | None = None,
    timestamps_available: bool = True,
    include_marks: bool = True,
    mark_unverified: bool = False,
) -> dict[str, Any]:
    if context is None or (not context.notes_user.strip() and (not include_marks or not context.marks)):
        return merged
    haystack = _collect_merged_fact_haystack(merged)
    raw_blob = json.dumps(merged, ensure_ascii=False)
    uncovered: list[dict[str, str]] = []
    seen_norms: set[str] = set()

    if include_marks:
        for offset_ms, note in context.marks:
            clean_note = str(note or "").strip()
            ts_str = format_timestamp(offset_ms) if timestamps_available else ""
            if clean_note:
                norm = _FACT_NORM_RE.sub("", clean_note).casefold()
                if norm and norm not in haystack and norm not in seen_norms:
                    seen_norms.add(norm)
                    uncovered.append({"text": f"标记：{clean_note}", "ts": ts_str})
            elif ts_str and ts_str not in raw_blob and ts_str not in seen_norms:
                seen_norms.add(ts_str)
                uncovered.append({"text": "用户重点标记时刻", "ts": ts_str})

    for raw_line in context.notes_user.splitlines():
        clean_line = re.sub(r"^[-*+•]\s+", "", raw_line.strip()).strip()
        if not clean_line:
            continue
        base_line = re.sub(r"（待核对）\s*$", "", clean_line).strip() or clean_line
        norm = _FACT_NORM_RE.sub("", base_line).casefold()
        if norm and norm not in haystack and norm not in seen_norms:
            seen_norms.add(norm)
            display_line = (
                f"{clean_line}（待核对）"
                if mark_unverified and "待核对" not in clean_line
                else clean_line
            )
            uncovered.append({"text": display_line, "ts": ""})

    if not uncovered:
        return merged

    sections = template.sections if template is not None else (SECTION_SUMMARY, SECTION_TOPICS)
    if SECTION_TOPICS in sections:
        merged.setdefault("topics", []).append({"title": "用户笔记与标记", "points": uncovered})
        if not str(merged.get("summary") or "").strip() and SECTION_SUMMARY in sections:
            merged["summary"] = "用户笔记与标记：" + "；".join(p["text"] for p in uncovered)
    elif SECTION_SUMMARY in sections:
        note_lines = [
            f"{p['text']}{(' [' + p['ts'] + ']') if p['ts'] else ''}" for p in uncovered
        ]
        suffix = "用户笔记与标记：" + "；".join(note_lines)
        cur_sum = str(merged.get("summary") or "").strip()
        merged["summary"] = f"{cur_sum}\n\n{suffix}" if cur_sum else suffix
    elif SECTION_OPEN_QUESTIONS in sections:
        merged.setdefault("open_questions", []).extend(uncovered)
    else:
        merged.setdefault("topics", []).append({"title": "用户笔记与标记", "points": uncovered})
    return merged


def _concat_partials(
    partials: Sequence[dict[str, Any]],
    *,
    context: MeetingContext | None = None,
    template: MinutesTemplate | None = None,
    timestamps_available: bool = True,
    mark_unverified: bool = False,
) -> dict[str, Any]:
    list_keys = ("topics", "decisions", "action_items", "open_questions", "chapters", "speakers")
    merged: dict[str, Any] = {
        "title": "",
        "summary": "",
        "topics": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
        "chapters": [],
        "speakers": [],
    }
    seen_by_key: dict[str, set[str]] = {key: set() for key in list_keys}
    summaries = []
    for part in partials:
        if not isinstance(part, dict):
            continue
        if not merged["title"] and part.get("title"):
            merged["title"] = part["title"]
        if part.get("summary"):
            summaries.append(str(part["summary"]).strip())
        for key in list_keys:
            value = part.get(key)
            if isinstance(value, list):
                seen = seen_by_key[key]
                for item in value:
                    identity = json.dumps(item, sort_keys=True, ensure_ascii=False)
                    if identity not in seen:
                        merged[key].append(item)
                        seen.add(identity)
    merged["summary"] = "\n\n".join(dict.fromkeys(s for s in summaries if s))
    if context is not None:
        _preserve_unmerged_user_context(
            merged,
            context,
            template=template,
            timestamps_available=timestamps_available,
            mark_unverified=mark_unverified,
        )
    return merged


def _apply_names_to_json_obj(value: Any, speaker_names: dict[int, str]) -> Any:
    if not speaker_names:
        return value
    if isinstance(value, str):
        return apply_speaker_names(value, speaker_names)
    if isinstance(value, list):
        return [_apply_names_to_json_obj(item, speaker_names) for item in value]
    if isinstance(value, dict):
        return {k: _apply_names_to_json_obj(v, speaker_names) for k, v in value.items()}
    return value


def _speaker_snapshot(speaker_names: dict[int, str] | None) -> dict[str, str]:
    if not speaker_names:
        return {}
    return {
        str(int(sid)): str(name).strip()
        for sid, name in speaker_names.items()
        if int(sid) > 0 and str(name or "").strip()
    }


def _tag_checkpoint_speakers(
    payload: dict[str, Any],
    speaker_names: dict[int, str] | None,
    *,
    trusted_existing: bool,
) -> dict[str, Any]:
    out = dict(payload)
    if not trusted_existing:
        out.pop("_speaker_names", None)
    if "_speaker_names" in out and isinstance(out["_speaker_names"], dict):
        return out
    out.pop("_speaker_names", None)
    snap = _speaker_snapshot(speaker_names)
    if snap:
        out["_speaker_names"] = snap
    return out


def _remap_cached_speakers(payload: dict[str, Any], speaker_names: dict[int, str]) -> dict[str, Any]:
    canon = dict(canonicalize_speaker_payload(payload))
    canon.pop("_speaker_names", None)
    return _apply_names_to_json_obj(canon, speaker_names)


def _remap_cached_refine_paragraphs(
    paragraphs: list[dict[str, Any]],
    chunk_snapshot: dict[str, Any] | None,
    speaker_names: dict[int, str],
) -> list[dict[str, Any]]:
    wrapped: dict[str, Any] = {"paragraphs": paragraphs}
    if chunk_snapshot:
        wrapped["_speaker_names"] = dict(chunk_snapshot)
    canon = dict(canonicalize_speaker_payload(wrapped))
    remapped = _apply_names_to_json_obj(canon.get("paragraphs", paragraphs), speaker_names)
    return list(remapped) if isinstance(remapped, list) else paragraphs


def _recover_cached_refine_group(
    worker: MinutesWorker,
    refine_sys: str,
    chunks: Sequence[Sequence[RefinementUnit]],
    index: int,
    depth: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    """Recover verified refinement paragraphs from checkpoints without network I/O."""
    units = chunks[index]
    base_prompt = worker._refine_prompt(chunks, index)
    canon_base_prompt = worker._refine_prompt(chunks, index, canonical_speakers=True)
    cached_raw = worker._lookup_checkpoint(refine_sys, base_prompt, step_prompt=canon_base_prompt)
    if cached_raw is not None:
        parsed = extract_json(cached_raw)
        next_u = chunks[index + 1][0] if index + 1 < len(chunks) and chunks[index + 1] else None
        try:
            validated = validate_refinement(parsed, units, next_unit=next_u)
            snap = (
                parsed.get("_speaker_names")
                if isinstance(parsed, dict) and isinstance(parsed.get("_speaker_names"), dict)
                else {}
            )
            return _remap_cached_refine_paragraphs(validated, snap, worker._req.speaker_names), True
        except RefinementValidationError:
            pass
    split_prompt = "refinement-split-v1\n" + base_prompt
    canon_split_prompt = "refinement-split-v1\n" + canon_base_prompt
    if depth < 8 and worker._lookup_checkpoint(refine_sys, split_prompt, step_prompt=canon_split_prompt) == '{"split":true}':
        parts = split_refinement_units(units)
        if parts is not None:
            children = list(chunks[:index]) + list(parts) + list(chunks[index + 1:])
            left_p, left_ok = _recover_cached_refine_group(worker, refine_sys, children, index, depth + 1)
            right_p, right_ok = _recover_cached_refine_group(worker, refine_sys, children, index + 1, depth + 1)
            if len(units) == 1:
                if left_ok and right_ok:
                    joined = "\n\n".join(p["text"] for p in (left_p + right_p) if p.get("text"))
                    return [{"source_ids": [units[0].source_id], "text": joined}], True
                return [], False
            return left_p + right_p, (left_ok and right_ok)
    return [], False


def reconstruct_partial_draft(request: MinutesRequest) -> PartialDraft | None:
    """Reconstruct a verified partial draft from saved checkpoints when a multi-chunk run did not finish."""
    if not request.checkpoints or not request.lines:
        return None
    if request.max_output_tokens <= 0 or request.context_window_tokens <= request.max_output_tokens + 2048:
        return None
    worker = MinutesWorker(request)
    prepared = prepare_transcript(
        request.lines,
        request.speaker_names,
        speakers_distinguished=request.speakers_distinguished,
        label_unknown=request.label_unknown,
    )
    if request.template.is_refinement:
        if not prepared.spoken_lines:
            return None
        try:
            chunks, refine_sys = worker._plan_refine_chunks(prepared.spoken_lines)
        except LLMContextError:
            return None
        blocks: list[str] = []
        completed = 0
        has_verified_prose = False
        for idx in range(len(chunks)):
            recovered, full_done = _recover_cached_refine_group(worker, refine_sys, chunks, idx)
            if full_done:
                completed += 1
            text_piece = render_refinement({"paragraphs": recovered}).strip()
            if text_piece:
                has_verified_prose = True
                blocks.append(apply_speaker_names(text_piece, request.speaker_names))
            if not full_done:
                suffix = "部分片段待继续整理" if text_piece else "待继续整理"
                blocks.append(f"【第 {idx + 1}/{len(chunks)} 段{suffix}】")
        if not has_verified_prose:
            return None
        header = (
            f"部分完成草稿（已完成 {completed}/{len(chunks)} 段，尚未保存为正式精整稿；"
            "点击「继续整理」可复用已完成分段）"
        )
        markdown = header + "\n\n" + "\n\n".join(blocks) + "\n"
        return PartialDraft(
            completed_chunks=completed,
            total_chunks=len(chunks),
            markdown=markdown,
            template_id=request.template.id,
            is_refinement=True,
        )

    system_prompt = build_system_prompt(
        request.template,
        output_language=request.output_language,
        speakers_distinguished=request.speakers_distinguished,
        timestamps_available=request.timestamps_available,
        include_source_ids=request.include_source_ids,
    )
    try:
        chunks = worker._plan_chunks(system_prompt)
    except LLMContextError:
        return None
    partials: list[dict[str, Any]] = []
    for idx in range(len(chunks)):
        raw = worker._lookup_checkpoint(
            system_prompt,
            worker._chunk_prompt(chunks, idx),
            step_prompt=worker._chunk_prompt(chunks, idx, canonical_chunks=worker._canonical_chunks),
        )
        if not raw:
            continue
        parsed = extract_json(raw)
        if parsed is None:
            continue
        try:
            validated = validate_minutes(parsed)
            partials.append(_remap_cached_speakers(validated, request.speaker_names))
        except LLMResponseError:
            continue
    if not partials:
        return None
    merged = _concat_partials(
        partials,
        context=_effective_context(request),
        template=request.template,
        timestamps_available=request.timestamps_available,
        mark_unverified=True,
    )
    enforce_minutes_consistency(
        merged,
        prepared=prepared,
        speaker_names=request.speaker_names,
        timestamps_available=request.timestamps_available,
    )
    if not request.timestamps_available:
        clear_timeline(merged)
    transcript_text = render_transcript(
        request.lines,
        request.speaker_names,
        show_speakers=request.speakers_distinguished,
        show_times=request.timestamps_available,
        label_unknown=request.label_unknown,
    )
    body_md = render_markdown(
        merged,
        template=request.template,
        title_fallback=request.title_fallback,
        duration_ms=request.duration_ms,
        transcript_text=transcript_text,
        speaker_names=request.speaker_names,
        meta_lines=request.meta_lines,
    )
    notice = (
        f"> **部分完成草稿**：已完成 {len(partials)}/{len(chunks)} 段校验，尚未保存为正式纪要。"
        "点击「继续生成」可复用已完成分段。\n\n"
    )
    return PartialDraft(
        completed_chunks=len(partials),
        total_chunks=len(chunks),
        markdown=notice + body_md,
        template_id=request.template.id,
        is_refinement=False,
    )


class MinutesGenerator(QObject):
    """Owns one worker at a time; cancel() supersedes the previous run."""

    progress = pyqtSignal(str)
    preview = pyqtSignal(str)
    finished_ok = pyqtSignal(object)
    error = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker: MinutesWorker | None = None
        self._workers: list[MinutesWorker] = []
        # Of the last ``error``: whether the same request may succeed later.
        self.last_error_transient = False

    @property
    def is_running(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def generate(
        self,
        request: MinutesRequest,
        *,
        include_user_notes: bool | None = None,
    ) -> None:
        self.cancel()
        if include_user_notes is not None and request.include_user_notes != bool(include_user_notes):
            request = replace(request, include_user_notes=bool(include_user_notes))
        worker = MinutesWorker(request)
        worker.progress.connect(self._on_progress)
        worker.preview.connect(self._on_preview)
        worker.finished_ok.connect(self._on_done)
        worker.error.connect(self._on_error)
        if hasattr(worker, "finished"):
            worker.finished.connect(lambda w=worker: self._reap_worker(w))
        self._worker = worker
        self._workers.append(worker)
        worker.start()

    def _reap_worker(self, worker: MinutesWorker) -> None:
        if worker.isRunning():
            return
        try:
            self._workers.remove(worker)
        except ValueError:
            pass
        if worker is self._worker and not worker.isRunning():
            self._worker = None

    def cancel(self) -> None:
        worker = self._worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            for sig, slot in (
                (worker.progress, self._on_progress),
                (worker.preview, self._on_preview),
                (worker.finished_ok, self._on_done),
                (worker.error, self._on_error),
            ):
                try:
                    sig.disconnect(slot)
                except TypeError:
                    pass
        elif worker is not None:
            self._reap_worker(worker)
        self._worker = None

    def _on_done(self, result) -> None:
        if self._worker is None or self.sender() is not self._worker:
            return
        self._worker = None
        self.finished_ok.emit(result)

    def _on_error(self, message: str) -> None:
        if self._worker is None or self.sender() is not self._worker:
            return
        self.last_error_transient = bool(self._worker.transient_failure)
        self._worker = None
        self.error.emit(message)

    def _on_progress(self, text: str) -> None:
        if self._worker is not None and self.sender() is self._worker:
            self.progress.emit(text)

    def _on_preview(self, text: str) -> None:
        if self._worker is not None and self.sender() is self._worker:
            self.preview.emit(text)

    @property
    def running_workers(self):
        return tuple(worker for worker in self._workers if worker.isRunning())

    def shutdown(self, *, wait_ms: int = 2000) -> None:
        self.cancel()
        for worker in list(self._workers):
            if worker.isRunning():
                worker.cancel()
                if wait_ms:
                    worker.wait(wait_ms)
            self._reap_worker(worker)
