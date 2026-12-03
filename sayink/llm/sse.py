"""Unified Server-Sent Events (SSE) parser and stream state machine for sync and async LLM calls."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from sayink.llm.errors import (
    DONE_REASONS,
    LLMBrokenStream,
    LLMCancelled,
    LLMResponseError,
    LLMTruncatedError,
    body_error_message,
    content_text,
    strip_model_thinking,
    visible_text,
)

log = logging.getLogger("SayInk")


def parse_sse_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise LLMResponseError("流式响应格式异常") from exc


def extract_choice_delta(choice: Any) -> tuple[str, str, str | None]:
    """Extract ``(content, reasoning, finish_reason)`` from one streamed or non-streamed choice."""
    if not isinstance(choice, dict):
        raise LLMResponseError("API 响应格式异常")
    reason_raw = choice.get("finish_reason")
    reason = str(reason_raw) if reason_raw is not None else None
    delta = choice.get("delta")
    if not isinstance(delta, dict):
        message = choice.get("message")
        if not isinstance(message, dict):
            raise LLMResponseError("API 响应格式异常")
        delta = message
        if reason is None:
            reason = "stop"
    if delta.get("refusal"):
        raise LLMResponseError("模型拒绝生成本次内容")
    raw_content = delta.get("content")
    if raw_content is None:
        content = ""
    elif isinstance(raw_content, str):
        content = raw_content
    elif isinstance(raw_content, list):
        try:
            content = content_text(raw_content)
        except LLMResponseError as exc:
            raise LLMResponseError("API 返回了不支持的正文格式") from exc
    else:
        raise LLMResponseError("API 返回了不支持的正文格式")
    return content, _reasoning_text(delta), reason


def _reasoning_text(delta: dict[str, Any]) -> str:
    raw_reasoning = delta.get("reasoning_content")
    if not raw_reasoning:
        # Some gateways (OpenRouter, newer vLLM) name the field ``reasoning``.
        raw_reasoning = delta.get("reasoning") or ""
    if isinstance(raw_reasoning, str):
        return raw_reasoning
    if isinstance(raw_reasoning, list):
        try:
            return content_text(raw_reasoning)
        except LLMResponseError:
            return ""
    return ""


def usage_fields(usage: Any) -> str:
    """Numeric token counts from an OpenAI-style ``usage`` object, for logs."""
    if not isinstance(usage, dict):
        return ""
    fields: list[str] = []
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            fields.append(f"{key}={value}")
    details = usage.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if reasoning is None:
        reasoning = usage.get("reasoning_tokens")
    if isinstance(reasoning, int) and not isinstance(reasoning, bool):
        fields.append(f"reasoning_tokens={reasoning}")
    return " ".join(fields)


def usage_log_suffix(usage: Any) -> str:
    fields = usage_fields(usage)
    return f" {fields}" if fields else ""


MAX_SSE_BUFFER_BYTES = 262_144


def _check_stream_line_guards(
    is_cancelled: Callable[[], bool] | None,
    deadline: float | None,
) -> None:
    if is_cancelled is not None and is_cancelled():
        raise LLMCancelled()
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("总时长超时")


def _append_bounded_line(
    buf: list[str],
    cur_bytes: int,
    text: str,
    max_bytes: int,
    err_msg: str,
) -> int:
    next_bytes = cur_bytes + len(text.encode("utf-8", errors="replace")) + 1
    if next_bytes > max_bytes:
        raise LLMResponseError(err_msg)
    buf.append(text)
    return next_bytes


def _parse_non_sse_fallback(raw_lines: list[str]) -> Any | None:
    blob = "\n".join(ln for ln in raw_lines if ln).strip()
    if blob.startswith(("{", "[")):
        return parse_sse_json(blob)
    return None


def _flush_sse_event(event: list[str]) -> Any:
    if not event:
        return None
    raw = "\n".join(event)
    event.clear()
    return "[DONE]" if raw == "[DONE]" else parse_sse_json(raw)


def _should_stop_on_item(item: Any, include_done: bool, out: list[Any]) -> bool:
    if item == "[DONE]":
        if include_done:
            out.append("[DONE]")
        return True
    if item is not None:
        out.append(item)
    return False


def iter_sse_payloads(
    lines: Iterable[str | None],
    *,
    include_done: bool = False,
    is_cancelled: Callable[[], bool] | None = None,
    deadline: float | None = None,
    max_buffer_bytes: int = MAX_SSE_BUFFER_BYTES,
) -> Iterator[Any]:
    """Yield decoded JSON payloads (and optionally ``'[DONE]'``) from a synchronous line stream."""
    event: list[str] = []
    event_bytes = 0
    raw_lines: list[str] = []
    raw_bytes = 0
    saw_data = False
    ready: list[Any] = []

    for line in lines:
        _check_stream_line_guards(is_cancelled, deadline)
        if line is None or line.startswith(":"):
            continue
        if line.startswith("data:"):
            if not saw_data:
                saw_data = True
                raw_lines.clear()
                raw_bytes = 0
            event_bytes = _append_bounded_line(
                event,
                event_bytes,
                line[5:].lstrip(" "),
                max_buffer_bytes,
                "流式单条事件体积超出安全上限",
            )
        elif line == "":
            event_bytes = 0
            stop = _should_stop_on_item(_flush_sse_event(event), include_done, ready)
            while ready:
                yield ready.pop(0)
            if stop:
                return
        elif not saw_data:
            raw_bytes = _append_bounded_line(
                raw_lines,
                raw_bytes,
                line,
                max_buffer_bytes,
                "非流式回退响应体积超出安全上限",
            )

    _check_stream_line_guards(is_cancelled, deadline)
    had_trailing_event = bool(event)
    _should_stop_on_item(_flush_sse_event(event), include_done, ready)
    while ready:
        yield ready.pop(0)
    if not had_trailing_event and not saw_data:
        fallback = _parse_non_sse_fallback(raw_lines)
        if fallback is not None:
            yield fallback


_OPTIONAL_EMPTY_CHOICES_KEYS = ("usage", "prompt_filter_results", "system_fingerprint", "id", "model")


def parse_sse_payload_piece(data: Any) -> tuple[str, str, str | None] | None:
    """Validate one SSE JSON object and return ``(content, reasoning, reason)`` or ``None`` for usage events."""
    if not isinstance(data, dict) or data.get("error"):
        detail = body_error_message(data).strip() if isinstance(data, dict) else ""
        raise LLMResponseError(f"流式响应返回错误：{detail[:200]}" if detail else "流式响应返回错误")
    choices = data.get("choices")
    if choices == [] and any(key in data for key in _OPTIONAL_EMPTY_CHOICES_KEYS):
        return None
    if not isinstance(choices, list) or not choices:
        raise LLMResponseError("API 响应格式异常")
    return extract_choice_delta(choices[0])


def iter_stream_pieces(
    lines: Iterable[str | None],
    *,
    include_done: bool = False,
    is_cancelled: Callable[[], bool] | None = None,
    deadline: float | None = None,
    max_buffer_bytes: int = MAX_SSE_BUFFER_BYTES,
) -> Iterator[tuple[str, str, str | None]]:
    """Yield ``(content, reasoning, finish_reason)`` tuples from an SSE line iterator."""
    for data in iter_sse_payloads(
        lines,
        include_done=include_done,
        is_cancelled=is_cancelled,
        deadline=deadline,
        max_buffer_bytes=max_buffer_bytes,
    ):
        if data == "[DONE]":
            yield "", "", "[DONE]"
            return
        piece = parse_sse_payload_piece(data)
        if piece is not None:
            yield piece


def probe_stream_activity(
    lines: Iterable[str | None],
    *,
    is_cancelled: Callable[[], bool] | None = None,
    total_timeout: float | None = None,
    deadline: float | None = None,
) -> str:
    """Return ``'content'``, ``'reasoning_only'``, or ``''`` on the first probe token."""
    effective_deadline = (
        deadline
        if deadline is not None
        else (time.monotonic() + total_timeout if total_timeout is not None else None)
    )
    for content, reasoning, _reason in iter_stream_pieces(
        lines,
        is_cancelled=is_cancelled,
        deadline=effective_deadline,
    ):
        if content.strip():
            return "reasoning_only" if "<think" in content.lower() and not strip_model_thinking(content) else "content"
        if reasoning.strip():
            # Do not wait for answer text: reasoning proves the endpoint is reachable.
            return "reasoning_only"
    return ""


def stream_showed_activity(
    lines: Iterable[str | None],
    *,
    is_cancelled: Callable[[], bool] | None = None,
    total_timeout: float | None = None,
    deadline: float | None = None,
) -> bool:
    """True once any non-blank visible token or reasoning token arrives."""
    effective_deadline = (
        deadline
        if deadline is not None
        else (time.monotonic() + total_timeout if total_timeout is not None else None)
    )
    for content, reasoning, _reason in iter_stream_pieces(
        lines,
        is_cancelled=is_cancelled,
        deadline=effective_deadline,
    ):
        if content.strip() or reasoning.strip():
            return True
    return False


_TRUNCATED_REASONS = ("length", "max_tokens")
_DRAIN_TIMEOUT_SEC = 1.5


@dataclass
class SSEStreamAccumulator:
    """Shared stateful accumulator enforcing finish, truncation, and post-finish invariants."""

    reject_truncated: bool = True
    on_delta: Callable[[str], None] | None = None
    on_status: Callable[[str], None] | None = None
    pieces: list[str] = field(default_factory=list)
    finished: bool = False
    last_reason: str | None = None
    visible_chars: int = 0
    reasoning_chars: int = 0
    phase: str | None = None
    truncated: bool = False
    truncated_tail: str = ""
    usage: dict[str, Any] | None = None
    # The async reader logs the cut itself, after it has read the trailing usage event.
    defer_truncation_log: bool = False

    def on_done_marker(self, *, strict_empty: bool) -> bool:
        if strict_empty and not self.finished and not self.pieces and not self.reasoning_chars:
            raise LLMBrokenStream("流式连接提前结束，结果未保存，请重试")
        if self.pieces or self.reasoning_chars or self.finished:
            if self.last_reason is None:
                self.last_reason = "done"
            self.finished = True
        return True

    def note_usage(self, data: Any) -> None:
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            self.usage = data["usage"]

    def truncation_counts(self) -> tuple[int, int]:
        """``(visible, reasoning)`` characters received, with inline ``<think>`` moved to reasoning."""
        visible, reasoning = self.visible_chars, self.reasoning_chars
        raw = "".join(self.pieces) + self.truncated_tail
        if visible and "<think" in raw.lower():
            shown = len(strip_model_thinking(raw))
            reasoning += len(raw) - shown
            visible = shown
        return visible, reasoning

    def log_truncation(self) -> None:
        visible, reasoning = self.truncation_counts()
        log.warning(
            "模型输出被截断 visible_chars=%d reasoning_chars=%d finish_reason=%s%s",
            visible,
            reasoning,
            self.last_reason,
            usage_log_suffix(self.usage),
        )

    def truncation_error(self) -> LLMTruncatedError:
        visible, reasoning = self.truncation_counts()
        return LLMTruncatedError("模型输出被截断", visible_chars=visible, reasoning_chars=reasoning)

    def _emit_activity(self, content: str, reasoning: str) -> bool:
        if not (content or reasoning):
            return False
        next_phase = "content" if content else "reasoning"
        if next_phase != self.phase:
            self.phase = next_phase
            if self.on_status is not None:
                self.on_status("正在接收正文…" if content else "模型正在思考…")
        if content:
            self.visible_chars += len(content)
            self.pieces.append(content)
            if self.on_delta is not None:
                self.on_delta(content)
        return True

    def feed_piece(self, content: str, reasoning: str, reason: str | None) -> tuple[bool, bool]:
        """Process one piece; returns ``(had_activity, stream_complete)``."""
        self.reasoning_chars += len(reasoning)
        truncated = reason in _TRUNCATED_REASONS
        if reason is not None and not truncated and reason not in DONE_REASONS:
            raise LLMResponseError(f"模型未正常完成输出（{reason}）")
        if self.finished and content:
            raise LLMResponseError("流式响应在结束后仍返回正文")
        if truncated and self.reject_truncated:
            # Count what arrived, but never publish a cut answer.
            self.visible_chars += len(content)
            self.truncated_tail = content
            self.last_reason = str(reason)
            self.finished = self.truncated = True
            if not self.defer_truncation_log:
                self.log_truncation()
            raise self.truncation_error()
        had_activity = self._emit_activity(content, reasoning)
        if reason is not None:
            self.last_reason = str(reason)
        if truncated:
            self.truncated = True
            self.log_truncation()
        if reason in (*DONE_REASONS, *_TRUNCATED_REASONS):
            self.finished = True
            return had_activity, True
        return had_activity, False

    def finalize_text(self) -> str:
        if not self.finished:
            raise LLMBrokenStream("流式连接提前结束，结果未保存，请重试")
        return visible_text("".join(self.pieces))


def collect_stream_text(
    lines: Iterable[str | None],
    *,
    is_cancelled: Callable[[], bool],
    total_timeout: float,
    reject_truncated: bool,
    max_buffer_bytes: int = MAX_SSE_BUFFER_BYTES,
) -> str:
    """Synchronously collect verified text from an SSE line stream."""
    acc = SSEStreamAccumulator(reject_truncated=reject_truncated)
    deadline = time.monotonic() + total_timeout
    for content, reasoning, reason in iter_stream_pieces(
        lines,
        include_done=True,
        is_cancelled=is_cancelled,
        deadline=deadline,
        max_buffer_bytes=max_buffer_bytes,
    ):
        if is_cancelled():
            raise LLMCancelled()
        if time.monotonic() > deadline:
            raise TimeoutError("总时长超时")
        if reason == "[DONE]":
            acc.on_done_marker(strict_empty=False)
            break
        acc.feed_piece(content, reasoning, reason)
    return acc.finalize_text()


async def _next_async_line(aiter: Any, timeout: float) -> str:
    """Await one line with Python 3.10-safe task cancellation on timeout."""
    read = asyncio.ensure_future(aiter.__anext__())
    try:
        done, _ = await asyncio.wait({read}, timeout=max(0.001, timeout))
        if not done:
            raise asyncio.TimeoutError()
        return read.result()
    finally:
        if not read.done():
            read.cancel()
        await asyncio.gather(read, return_exceptions=True)


async def collect_async_stream_text(
    response: Any,
    *,
    first_timeout: float,
    idle_timeout: float,
    on_delta: Callable[[str], None] | None,
    on_status: Callable[[str], None] | None = None,
    finish_out: list[str | None] | None = None,
    max_buffer_bytes: int = MAX_SSE_BUFFER_BYTES,
    usage_out: list[dict[str, Any] | None] | None = None,
    drain_timeout: float = _DRAIN_TIMEOUT_SEC,
) -> str:
    """Asynchronously collect verified text from an ``httpx.Response`` SSE stream.

    After the finish event the reader keeps listening for at most
    ``drain_timeout`` seconds: providers send the ``usage`` event (requested
    with ``stream_options.include_usage``) after ``finish_reason``.
    """
    acc = SSEStreamAccumulator(
        reject_truncated=True, on_delta=on_delta, on_status=on_status, defer_truncation_log=True,
    )
    event_lines: list[str] = []
    event_bytes = 0
    activity_deadline = time.monotonic() + first_timeout
    lines = response.aiter_lines().__aiter__()
    saw_done = False
    stream_ended = False

    def consume_event() -> bool:
        nonlocal activity_deadline, event_bytes, saw_done
        if not event_lines:
            return False
        raw = "\n".join(event_lines)
        event_lines.clear()
        event_bytes = 0
        if raw == "[DONE]":
            saw_done = True
            return acc.on_done_marker(strict_empty=True)
        data = parse_sse_json(raw)
        acc.note_usage(data)
        piece = parse_sse_payload_piece(data)
        if piece is None:
            return False
        had_activity, done_now = acc.feed_piece(*piece)
        if had_activity:
            activity_deadline = time.monotonic() + idle_timeout
        return done_now

    async def drain_usage() -> None:
        # Best effort only: whatever happens here never changes the outcome.
        nonlocal event_bytes
        if saw_done or stream_ended or drain_timeout <= 0:
            return
        event_lines.clear()
        event_bytes = 0
        deadline = time.monotonic() + drain_timeout
        try:
            while True:
                line = await _next_async_line(lines, deadline - time.monotonic())
                if line:
                    if line.startswith("data:"):
                        event_bytes = _append_bounded_line(
                            event_lines, event_bytes, line[5:].lstrip(" "), max_buffer_bytes, "",
                        )
                    continue
                if not event_lines:
                    continue
                raw = "\n".join(event_lines)
                event_lines.clear()
                event_bytes = 0
                if raw == "[DONE]":
                    return
                acc.note_usage(parse_sse_json(raw))
        except (StopAsyncIteration, asyncio.TimeoutError):
            return
        except Exception as exc:  # a broken tail must not fail a finished answer
            log.debug("读取流式用量信息失败: %s", type(exc).__name__)

    try:
        while True:
            try:
                line = await _next_async_line(lines, activity_deadline - time.monotonic())
            except StopAsyncIteration:
                stream_ended = True
                consume_event()
                break
            if not line:
                if consume_event():
                    break
            elif line.startswith("data:"):
                event_bytes = _append_bounded_line(
                    event_lines,
                    event_bytes,
                    line[5:].lstrip(" "),
                    max_buffer_bytes,
                    "流式单条事件体积超出安全上限",
                )
    except LLMTruncatedError:
        await drain_usage()
        acc.log_truncation()
        if usage_out is not None:
            usage_out.append(acc.usage)
        raise acc.truncation_error() from None

    text = acc.finalize_text()
    await drain_usage()
    if finish_out is not None:
        finish_out.append(acc.last_reason)
    if usage_out is not None:
        usage_out.append(acc.usage)
    return text
