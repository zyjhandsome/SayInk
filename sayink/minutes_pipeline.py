"""Unified meeting organization pipeline: preprocessing, thinking control, dynamic chunking, concurrency, and consistency.

Provides the shared runtime foundation across both output strategies:
- ``minutes`` (structured summary & cross-chunk hierarchical merge)
- ``refine`` (near-verbatim full-text refinement with ordered source coverage)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import logging
import re
from typing import Any, TypeVar

from sayink.llm.endpoint import thinking_payload_extra
from sayink.llm.errors import LLMResponseError, LLMTruncatedError
from sayink.minutes_prompts import (
    DEFAULT_CHUNK_CHARS,
    SECTION_DECISIONS,
    SECTION_OPEN_QUESTIONS,
    SECTION_SPEAKERS,
    SECTION_TOPICS,
    MinutesTemplate,
    TranscriptLine,
    format_timestamp,
    parse_timestamp,
    speaker_label,
)
from sayink.transcript_refiner import (
    REFINE_CHUNK_CHARS,
    RefinementUnit,
    RefinementValidationError,
    validate_refinement,
)

log = logging.getLogger("SayInk")

T = TypeVar("T")

# Reasoning-only truncation ceilings shared across all templates.
MAX_CONSECUTIVE_REASONING_CUTS = 3
MAX_CHUNK_REASONING_CUTS = 4
MAX_JOB_REASONING_CUTS = 10

# Dynamic chunk ceilings when larger context & output budgets are configured.
MAX_DYNAMIC_MINUTES_CHARS = 20_000
MAX_DYNAMIC_REFINE_CHARS = 3_600

# Graded outcome states persisted in notes JSON metadata or surfaced on partial drafts.
QUALITY_COMPLETE = "complete"
QUALITY_FALLBACK = "complete_with_fallbacks"
QUALITY_PARTIAL = "partial_draft"
QUALITY_FAILED = "failed"

_TOPIC_CUE_RE = re.compile(
    r"^(?:接下来|下面我们|下一个(?:议题|问题|话题|事项|部分)|另外(?:一个|还有)?|"
    r"换个话题|再(?:聊|看|讨论|说)(?:一下|看)?|回到刚才|最后(?:一个|一点)|"
    r"第[一二三四五六七八九十]+(?:部分|个议题|个问题|点)[，,、：:\s])"
)
_SENTENCE_END_RE = re.compile(r"[。！？.!?][”\"」』）)]*\s*$")
_NORM_COMPARE_RE = re.compile(r"[\s,，。；;：:！!？?、\-—·()（）\[\]\"'“”‘’]+")
_SPEAKER_NUM_RE = re.compile(r"^说话人\s*(\d+)$")
_H3_LINE_RE = re.compile(r"^###[ \t]+(.+?)\s*$")
_SEMANTIC_PAUSE_MS = 4_000


@dataclass(frozen=True)
class SourceEntry:
    """Canonical numbered spoken utterance shared by summary and refinement strategies."""

    source_id: int
    line_index: int
    offset_ms: int
    duration_ms: int
    time_known: bool
    speaker_id: int
    speaker_name: str
    review: str
    uncertain_attribution: bool
    text: str


@dataclass(frozen=True)
class PreparedTranscript:
    """Unified preprocessed transcript with 1-based source numbering and separated ASR gaps."""

    entries: tuple[SourceEntry, ...]
    spoken_lines: tuple[TranscriptLine, ...]
    gap_lines: tuple[str, ...]
    by_source_id: Mapping[int, SourceEntry]
    # (number of spoken lines before the gap, notice text), in transcript order.
    gap_anchors: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class PartialDraft:
    """Verified partial draft reconstructed from saved generation checkpoints."""

    completed_chunks: int
    total_chunks: int
    markdown: str
    template_id: str
    is_refinement: bool


def _is_uncertain_line(line: TranscriptLine, *, speakers_distinguished: bool, label_unknown: bool) -> bool:
    tokens = {part.strip() for part in str(line.review or "").split(",") if part.strip()}
    if tokens & {"adjusted", "overlap", "unlearnable"}:
        return True
    return bool(speakers_distinguished and label_unknown and int(line.speaker_id) <= 0)


def prepare_transcript(
    lines: Sequence[TranscriptLine],
    speaker_names: Mapping[int, str] | None = None,
    *,
    speakers_distinguished: bool = True,
    label_unknown: bool = True,
) -> PreparedTranscript:
    """Preprocess raw transcript lines into numbered spoken entries and ASR gap notices."""
    names_dict = dict(speaker_names) if speaker_names else {}
    entries: list[SourceEntry] = []
    spoken: list[TranscriptLine] = []
    gaps: list[str] = []
    anchors: list[tuple[int, str]] = []
    for line in lines:
        if getattr(line, "route", "") == "asr_gap":
            cleaned_gap = (line.text or "").strip()
            if cleaned_gap:
                gaps.append(cleaned_gap)
                anchors.append((len(spoken), cleaned_gap))
            continue
        idx = len(spoken)
        spoken.append(line)
        source_id = idx + 1
        named = speakers_distinguished and (label_unknown or int(line.speaker_id) > 0)
        spk = speaker_label(line.speaker_id, names_dict) if named else ""
        entries.append(
            SourceEntry(
                source_id=source_id,
                line_index=idx,
                offset_ms=max(0, int(line.offset_ms)),
                duration_ms=max(0, int(line.duration_ms or 0)),
                time_known=bool(line.time_known),
                speaker_id=int(line.speaker_id),
                speaker_name=spk,
                review=str(line.review or ""),
                uncertain_attribution=_is_uncertain_line(
                    line,
                    speakers_distinguished=speakers_distinguished,
                    label_unknown=label_unknown,
                ),
                text=line.text,
            )
        )
    lookup = {entry.source_id: entry for entry in entries}
    return PreparedTranscript(
        entries=tuple(entries),
        spoken_lines=tuple(spoken),
        gap_lines=tuple(gaps),
        by_source_id=lookup,
        gap_anchors=tuple(anchors),
    )


def is_semantic_boundary(prev_line: TranscriptLine, next_line: TranscriptLine) -> bool:
    """Return True when ``next_line`` is a natural topic, pause, or completed-turn boundary."""
    next_text = (next_line.text or "").lstrip()
    if _TOPIC_CUE_RE.search(next_text):
        return True
    if prev_line.time_known and next_line.time_known:
        prev_end = max(0, int(prev_line.offset_ms)) + max(0, int(prev_line.duration_ms or 0))
        if int(next_line.offset_ms) - prev_end >= _SEMANTIC_PAUSE_MS:
            return True
    prev_text = (prev_line.text or "").rstrip()
    if int(prev_line.speaker_id) != int(next_line.speaker_id) and _SENTENCE_END_RE.search(prev_text):
        return True
    return False


def plan_chunk_budget(
    *,
    is_refinement: bool,
    chunk_chars: int,
    context_window_tokens: int,
    max_output_tokens: int,
    disable_thinking: bool,
    dynamic_chunking: bool,
) -> int:
    """Compute per-chunk character target honoring explicit user caps and model budgets."""
    safe_ctx = max(2048, int(context_window_tokens))
    safe_out = max(256, int(max_output_tokens))
    raw_cap = max(64, int(chunk_chars))

    if is_refinement:
        output_bound = max(200, safe_out * 2 // 3)
        if not dynamic_chunking or raw_cap < REFINE_CHUNK_CHARS:
            return min(raw_cap, REFINE_CHUNK_CHARS, output_bound)
        if safe_out <= 4096 or safe_ctx < 65_536:
            return min(REFINE_CHUNK_CHARS, output_bound)
        # Scale cautiously for near-verbatim prose; keep headroom if thinking is not pre-disabled.
        factor = 0.42 if disable_thinking else 0.25
        scaled = max(REFINE_CHUNK_CHARS, int(safe_out * factor))
        avail_input_chars = max(REFINE_CHUNK_CHARS, (safe_ctx - safe_out - 2048) // 2)
        return min(MAX_DYNAMIC_REFINE_CHARS, scaled, avail_input_chars, output_bound)

    if not dynamic_chunking or raw_cap < DEFAULT_CHUNK_CHARS:
        return raw_cap
    if safe_ctx < 65_536 or safe_out < 6144:
        return raw_cap
    avail_input_chars = max(DEFAULT_CHUNK_CHARS, (safe_ctx - safe_out - 2048) * 2 // 3)
    scaled = max(DEFAULT_CHUNK_CHARS, safe_out * 5 // 4)
    return min(MAX_DYNAMIC_MINUTES_CHARS, scaled, avail_input_chars)


class ThinkingRetryController:
    """Unified thinking-mode toggle and reasoning-only truncation budget across all templates."""

    def __init__(self, *, disable_thinking: bool, is_refinement: bool) -> None:
        self.thinking_mode: str | None = (
            "force_disabled" if disable_thinking else ("disabled" if is_refinement else None)
        )
        self._is_refinement = is_refinement
        self.consecutive_cuts = 0
        self.chunk_cuts = 0
        self.job_cuts = 0
        self.chunk_has_body = False

    def reset_chunk(self) -> None:
        self.chunk_cuts = 0
        self.chunk_has_body = False

    def note_body_progress(self) -> None:
        self.consecutive_cuts = 0

    def note_reasoning_cut(
        self,
        *,
        api_url: str,
        model_name: str,
        capabilities: Mapping[str, Any],
        action_label: str,
        task_id: str,
        stage: str,
        max_tokens: int,
    ) -> bool:
        """Record a reasoning-only cut; return True if switching to ``force_disabled`` for retry."""
        self.consecutive_cuts += 1
        self.chunk_cuts += 1
        self.job_cuts += 1
        can_switch = (
            self.thinking_mode != "force_disabled"
            and capabilities.get("thinking", True) is not False
            and not thinking_payload_extra(api_url, model_name, self.thinking_mode)
        )
        if can_switch:
            self.thinking_mode = "force_disabled"
        log.warning(
            "%s仅思考后截断 task=%s stage=%s consecutive=%d chunk_cuts=%d job_cuts=%d"
            " max_tokens=%d try_disable=%s",
            action_label,
            task_id,
            stage,
            self.consecutive_cuts,
            self.chunk_cuts,
            self.job_cuts,
            max_tokens,
            can_switch,
        )
        return can_switch

    @staticmethod
    def reasoning_hint(capabilities: Mapping[str, Any]) -> str:
        if capabilities.get("thinking") is False:
            return "接口拒绝了关闭思考参数，请在服务端关闭思考模式或换用非推理模型"
        return "请在服务端关闭思考模式、换用非推理模型，或调高「单次输出上限」"

    def limit_exceeded_count(self) -> str:
        if self.consecutive_cuts >= MAX_CONSECUTIVE_REASONING_CUTS:
            return f"连续{self.consecutive_cuts}次"
        if self.chunk_cuts >= MAX_CHUNK_REASONING_CUTS:
            return f"累计{self.chunk_cuts}次"
        if self.job_cuts >= MAX_JOB_REASONING_CUTS:
            return f"本场累计{self.job_cuts}次"
        return ""

    def check_limit(
        self,
        label: str,
        exc: LLMTruncatedError,
        *,
        capabilities: Mapping[str, Any],
        resume_note: str,
    ) -> None:
        count = self.limit_exceeded_count()
        if not count:
            return
        msg = (
            f"{label}{count}只返回思考内容，未生成正文。本次结果未保存{resume_note}。"
            + self.reasoning_hint(capabilities)
        )
        err_cls = RefinementValidationError if self._is_refinement else LLMResponseError
        raise err_cls(msg) from exc


class BoundedChunkScheduler:
    """Bounded async chunk runner with cold-start capability warmup and dynamic throttling."""

    def __init__(self, max_concurrency: int = 1) -> None:
        self._limit = max(1, min(3, int(max_concurrency)))
        self._throttled = False

    @property
    def effective_concurrency(self) -> int:
        return 1 if self._throttled else self._limit

    def throttle(self, reason: str, *, task_id: str = "") -> None:
        if not self._throttled and self._limit > 1:
            self._throttled = True
            log.info("分段并发已自动降为串行 reason=%s task=%s", reason, task_id)

    async def _run_parallel_wave(
        self,
        remaining: Sequence[int],
        results: dict[int, T],
        run_one: Callable[[int], Awaitable[T]],
    ) -> None:
        gate = asyncio.Condition()
        active = 0

        async def _guarded(index: int) -> None:
            nonlocal active
            async with gate:
                await gate.wait_for(lambda: active < self.effective_concurrency)
                active += 1
            try:
                results[index] = await run_one(index)
            finally:
                async with gate:
                    active -= 1
                    gate.notify_all()

        tasks = [asyncio.create_task(_guarded(idx)) for idx in remaining]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def run_ordered(
        self,
        total: int,
        run_one: Callable[[int], Awaitable[T]],
        *,
        is_cached: Callable[[int], bool] | None = None,
    ) -> list[T]:
        """Run ``0..total-1`` returning results in exact index order."""
        if total <= 0:
            return []
        if self.effective_concurrency <= 1 or total == 1:
            return [await run_one(idx) for idx in range(total)]

        results: dict[int, T] = {}
        remaining: list[int] = []
        warmed = False
        for idx in range(total):
            cached = bool(is_cached(idx)) if is_cached is not None else False
            if cached or not warmed:
                results[idx] = await run_one(idx)
                warmed = warmed or (not cached)
            else:
                remaining.append(idx)

        if len(remaining) == 1 or self.effective_concurrency <= 1:
            for idx in remaining:
                results[idx] = await run_one(idx)
        elif remaining:
            await self._run_parallel_wave(remaining, results, run_one)
        return [results[i] for i in range(total)]


def _normalize_source_id_list(raw_ids: Any, max_source_id: int) -> list[int]:
    if not isinstance(raw_ids, list) or max_source_id <= 0:
        return []
    cleaned: list[int] = []
    seen: set[int] = set()
    for val in raw_ids:
        if isinstance(val, bool):
            continue
        num: int | None = None
        if isinstance(val, int):
            num = val
        elif isinstance(val, str) and val.strip().lstrip("#").isdigit():
            num = int(val.strip().lstrip("#"))
        if num is not None and 1 <= num <= max_source_id and num not in seen:
            seen.add(num)
            cleaned.append(num)
    return cleaned


def _backfill_item_from_sources(
    item: dict[str, Any],
    prepared: PreparedTranscript,
    *,
    timestamps_available: bool,
    ts_field: str = "ts",
) -> None:
    max_id = len(prepared.entries)
    ids = _normalize_source_id_list(item.get("source_ids"), max_id)
    if not ids:
        item.pop("source_ids", None)
        return
    item["source_ids"] = ids
    entries = [prepared.by_source_id[i] for i in ids if i in prepared.by_source_id]
    if not entries:
        return
    if timestamps_available:
        timed = [e for e in entries if e.time_known]
        if timed:
            cur_ts = str(item.get(ts_field) or "").strip()
            cur_ms = parse_timestamp(cur_ts)
            source_ms = {e.offset_ms for e in timed}
            if cur_ms is None or cur_ms not in source_ms:
                item[ts_field] = format_timestamp(timed[0].offset_ms)
    if all(e.uncertain_attribution for e in entries):
        item["_uncertain_source"] = True


def _norm_key(value: Any) -> str:
    return _NORM_COMPARE_RE.sub("", str(value or "")).casefold()


def _append_unique_points(existing: dict[str, Any], points: Sequence[dict[str, Any]]) -> None:
    target = existing.setdefault("points", [])
    seen = {_norm_key(p.get("text")) for p in target if isinstance(p, dict)}
    for pt in points:
        pt_norm = _norm_key(pt.get("text"))
        if pt_norm and pt_norm not in seen:
            seen.add(pt_norm)
            target.append(pt)


def _merge_duplicate_topics(topics: list[Any]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    by_title: dict[str, dict[str, Any]] = {}
    for raw in topics:
        if not isinstance(raw, dict):
            continue
        topic = dict(raw)
        norm = _norm_key(topic.get("title"))
        points = [dict(p) for p in (topic.get("points") or []) if isinstance(p, dict)]
        if norm and norm in by_title:
            _append_unique_points(by_title[norm], points)
            continue
        topic["points"] = points
        if norm:
            by_title[norm] = topic
        merged.append(topic)
    return merged


def _unique_name_to_sid(speaker_names: Mapping[int, str] | None) -> dict[str, int]:
    owners: dict[str, list[int]] = {}
    for sid, disp in (speaker_names or {}).items():
        clean = (disp or "").strip()
        if clean and int(sid) > 0:
            owners.setdefault(clean, []).append(int(sid))
    return {clean: sids[0] for clean, sids in owners.items() if len(sids) == 1}


def _merge_speaker_entry(prev: dict[str, Any], entry: dict[str, Any]) -> None:
    cur_sum = str(entry.get("summary") or "").strip()
    prev_sum = str(prev.get("summary") or "").strip()
    if cur_sum and cur_sum not in prev_sum:
        prev["summary"] = f"{prev_sum}；{cur_sum}" if prev_sum else cur_sum
    for attr in ("suggested_name", "evidence_ts"):
        if not prev.get(attr) and entry.get(attr):
            prev[attr] = entry[attr]


def _canonical_speaker_key(entry: dict[str, Any], name_to_sid: Mapping[str, int]) -> str:
    label = str(entry.get("label") or "").strip()
    m = _SPEAKER_NUM_RE.match(label)
    if m is not None:
        return f"sid:{int(m.group(1))}"
    if label in name_to_sid:
        entry["label"] = f"说话人{name_to_sid[label]}"
        return f"sid:{name_to_sid[label]}"
    return f"lbl:{label.casefold()}" if label else ""


def _reconcile_speakers(
    speakers: list[Any],
    speaker_names: Mapping[int, str] | None,
) -> list[dict[str, Any]]:
    """Merge duplicate speaker entries referring to the same speaker number and display name."""
    name_to_sid = _unique_name_to_sid(speaker_names)
    merged: list[dict[str, Any]] = []
    by_canonical: dict[str, dict[str, Any]] = {}
    for raw in speakers:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        canonical = _canonical_speaker_key(entry, name_to_sid)
        if canonical and canonical in by_canonical:
            _merge_speaker_entry(by_canonical[canonical], entry)
            continue
        if canonical:
            by_canonical[canonical] = entry
        merged.append(entry)
    return merged


def _filter_resolved_open_questions(
    open_questions: list[Any],
    decisions: list[Any],
) -> list[dict[str, Any]]:
    decision_norms = {
        norm
        for d in decisions
        if isinstance(d, dict)
        and (norm := _NORM_COMPARE_RE.sub("", str(d.get("text") or "")).casefold())
        and len(norm) >= 4
    }
    if not decision_norms:
        return [dict(q) for q in open_questions if isinstance(q, dict)]
    kept: list[dict[str, Any]] = []
    for raw in open_questions:
        if not isinstance(raw, dict):
            continue
        norm = _NORM_COMPARE_RE.sub("", str(raw.get("text") or "")).casefold()
        if norm and norm in decision_norms:
            continue
        kept.append(dict(raw))
    return kept


def enforce_minutes_consistency(
    payload: dict[str, Any],
    *,
    prepared: PreparedTranscript,
    speaker_names: Mapping[int, str] | None = None,
    timestamps_available: bool = True,
) -> dict[str, Any]:
    """Cross-chunk consistency pass for structured meeting summaries."""
    if isinstance(payload.get(SECTION_TOPICS), list):
        payload[SECTION_TOPICS] = _merge_duplicate_topics(payload[SECTION_TOPICS])
        for topic in payload[SECTION_TOPICS]:
            for point in topic.get("points") or []:
                if isinstance(point, dict):
                    _backfill_item_from_sources(point, prepared, timestamps_available=timestamps_available)
    for sec, ts_key in (
        (SECTION_DECISIONS, "ts"),
        ("action_items", "ts"),
        (SECTION_OPEN_QUESTIONS, "ts"),
        ("chapters", "start"),
        (SECTION_SPEAKERS, "evidence_ts"),
    ):
        for item in payload.get(sec) or []:
            if isinstance(item, dict):
                _backfill_item_from_sources(
                    item,
                    prepared,
                    timestamps_available=timestamps_available,
                    ts_field=ts_key,
                )
    if isinstance(payload.get(SECTION_SPEAKERS), list):
        payload[SECTION_SPEAKERS] = _reconcile_speakers(payload[SECTION_SPEAKERS], speaker_names)
    if isinstance(payload.get(SECTION_OPEN_QUESTIONS), list) and isinstance(payload.get(SECTION_DECISIONS), list):
        payload[SECTION_OPEN_QUESTIONS] = _filter_resolved_open_questions(
            payload[SECTION_OPEN_QUESTIONS],
            payload[SECTION_DECISIONS],
        )
    return payload


def _last_active_h3(paragraphs: Sequence[dict[str, Any]]) -> str:
    last_heading = ""
    for paragraph in paragraphs:
        text = str(paragraph.get("text") or "")
        for line in text.splitlines():
            m = _H3_LINE_RE.match(line.strip())
            if m is not None:
                last_heading = _NORM_COMPARE_RE.sub("", m.group(1)).casefold()
    return last_heading


def _strip_leading_duplicate_h3(text: str, active_heading_norm: str) -> str:
    if not active_heading_norm:
        return text
    lines = text.splitlines()
    if not lines:
        return text
    m = _H3_LINE_RE.match(lines[0].strip())
    if m is None or _NORM_COMPARE_RE.sub("", m.group(1)).casefold() != active_heading_norm:
        return text
    rest = "\n".join(lines[1:]).lstrip()
    return rest if rest else text


def enforce_refinement_consistency(
    chunk_paragraphs: Sequence[list[dict[str, Any]]],
    chunks: Sequence[Sequence[RefinementUnit]],
) -> list[dict[str, Any]]:
    """Cross-chunk boundary consistency check for full-transcript refinement.

    Removes redundant boundary-echoed ``###`` headings when the following chunk
    immediately repeats the active heading of the previous chunk, re-validating
    any adjusted chunk through ``validate_refinement`` so fidelity is preserved.
    """
    assembled: list[dict[str, Any]] = []
    active_h3 = ""
    for idx, group in enumerate(chunk_paragraphs):
        if not group:
            continue
        candidate_group = [dict(p) for p in group]
        if active_h3 and idx < len(chunks):
            first = candidate_group[0]
            stripped = _strip_leading_duplicate_h3(str(first.get("text") or ""), active_h3)
            if stripped != first.get("text"):
                trial = [{"source_ids": first["source_ids"], "text": stripped}, *candidate_group[1:]]
                next_u = chunks[idx + 1][0] if idx + 1 < len(chunks) and chunks[idx + 1] else None
                try:
                    candidate_group = validate_refinement({"paragraphs": trial}, chunks[idx], next_unit=next_u)
                except RefinementValidationError:
                    candidate_group = [dict(p) for p in group]
        new_h3 = _last_active_h3(candidate_group)
        if new_h3:
            active_h3 = new_h3
        assembled.extend(candidate_group)
    return assembled


def annotate_quality_metadata(
    payload: dict[str, Any],
    *,
    verbatim_fallbacks: int = 0,
    merge_fallbacks: int = 0,
) -> str:
    """Attach graded quality metadata to saved JSON payload and return the grade."""
    grade = QUALITY_FALLBACK if (verbatim_fallbacks > 0 or merge_fallbacks > 0) else QUALITY_COMPLETE
    payload["_quality_grade"] = grade
    if verbatim_fallbacks > 0:
        payload["_verbatim_fallbacks"] = int(verbatim_fallbacks)
    else:
        payload.pop("_verbatim_fallbacks", None)
    if merge_fallbacks > 0:
        payload["_merge_fallbacks"] = int(merge_fallbacks)
    else:
        payload.pop("_merge_fallbacks", None)
    return grade


def quality_badge_for_notes(notes: Any, *, template: MinutesTemplate | None = None) -> str:
    """Return user-facing quality suffix for ``MeetingNotes`` when fallbacks were used."""
    if notes is None or getattr(notes, "user_edited", False):
        return ""
    data = notes.payload() if hasattr(notes, "payload") and callable(notes.payload) else {}
    if not isinstance(data, dict):
        return ""
    if data.get("_quality_grade") != QUALITY_FALLBACK:
        return ""
    verbatim = int(data.get("_verbatim_fallbacks") or 0)
    merge_fb = int(data.get("_merge_fallbacks") or 0)
    if verbatim > 0:
        return f"部分保留原话（{verbatim} 处）"
    if merge_fb > 0 and (template is None or not template.is_refinement):
        return "按分段顺序保留"
    return "部分片段使用兜底"
