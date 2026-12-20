"""Parse the model's JSON and render it as Markdown. Pure functions.

Guardrails (docs/meeting-notes-design.md §4.5):
* a ``ts`` outside the meeting's duration is dropped, the text kept;
* dates / numbers / names in action items and decisions that do not occur in
  the transcript, or that disagree with the cited source line, are flagged
  「待核对」 rather than silently removed;
* a missing section renders as 「本场未识别到」 instead of failing.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping, Sequence

from sayink.minutes_prompts import (
    ALL_SECTIONS,
    SECTION_ACTION_ITEMS,
    SECTION_CHAPTERS,
    SECTION_DECISIONS,
    SECTION_OPEN_QUESTIONS,
    SECTION_SPEAKERS,
    SECTION_SUMMARY,
    SECTION_TOPICS,
    MinutesTemplate,
    section_title,
    parse_timestamp,
    speaker_label,
)
from sayink.polish_fidelity import normalize_fact_lookup_text
from sayink.text_polisher import strip_model_thinking

EMPTY_SECTION_TEXT = "本场未识别到"
UNVERIFIED_MARK = "（待核对）"
_SPEAKER_LABEL_RE = re.compile(r"说话人\s*(\d+)")
_SPEAKER_LABEL_FULL_RE = re.compile(r"^说话人\s*(\d+)$")
_FENCE_OPEN_RE = re.compile(r"\A```[a-zA-Z0-9_-]*\s*")
_FENCE_CLOSE_RE = re.compile(r"\s*```\Z")


def extract_json(text: str) -> dict[str, Any] | None:
    """``json.loads`` first; else the first balanced ``{…}`` in the text."""
    if not text:
        return None
    stripped = strip_model_thinking(text).strip()
    if not stripped:
        return None
    candidate = stripped
    if candidate.startswith("```"):
        candidate = _FENCE_CLOSE_RE.sub("", _FENCE_OPEN_RE.sub("", candidate)).strip()
    # RecursionError: absurdly nested brackets from a broken endpoint must not
    # take the minutes worker down with them; they are simply "not JSON".
    try:
        data = json.loads(candidate)
        return data if isinstance(data, dict) else None
    except (ValueError, RecursionError):
        pass
    if "}" not in candidate:
        return None
    start = candidate.find("{")
    tries = 0
    while start != -1 and tries < 32:
        tries += 1
        depth = 0
        in_string = False
        escape = False
        for index in range(start, len(candidate)):
            ch = candidate[index]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        data = json.loads(candidate[start:index + 1])
                    except (ValueError, RecursionError):
                        break
                    return data if isinstance(data, dict) else None
        start = candidate.find("{", start + 1)
    return None


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _ts(value: Any, duration_ms: int | None) -> str:
    """Render a timestamp as ``[hh:mm:ss]`` when valid and inside the meeting."""
    text = _as_text(value)
    ms = parse_timestamp(text)
    if ms is None:
        return ""
    if duration_ms is not None and duration_ms > 0 and ms > duration_ms + 60_000:
        return ""
    return f"[{text}]"


def clear_timeline(payload: dict) -> dict:
    """Blank clocks a model invented for a transcript that has none."""
    for key in ("topics", "decisions", "action_items", "open_questions", "speakers"):
        for item in payload.get(key) or []:
            if not isinstance(item, dict):
                continue
            for field in ("ts", "evidence_ts"):
                if field in item:
                    item[field] = ""
            for point in item.get("points") or []:
                if isinstance(point, dict) and "ts" in point:
                    point["ts"] = ""
    for chapter in payload.get("chapters") or []:
        if isinstance(chapter, dict):
            chapter["start"] = ""
            chapter["end"] = ""
            for field in ("title", "summary"):
                if isinstance(chapter.get(field), str):
                    chapter[field] = strip_clock_citations(chapter[field]).strip()
    return payload


_CLOCK_CITATION = re.compile(r"\[\d{1,}:\d{2}:\d{2}\]")


def strip_clock_citations(text: str) -> str:
    return _CLOCK_CITATION.sub("", text)


_CHECKABLE_RE = re.compile(
    r"(?:[零〇一二三四五六七八九]{4}|\d{4})[-/年](?:[一二三四五六七八九十]{1,2}|\d{1,2})"
    r"(?:[-/月](?:[一二三四五六七八九十]{1,3}|\d{1,2})[日号]?)?"                     # 2026-03-01 / 二零二六年三月五日
    r"|(?:[一二三四五六七八九十]{1,2}|\d{1,2})月(?:[一二三四五六七八九十]{1,3}|\d{1,2})[日号]"  # 3月1日 / 三月五日
    r"|(?:周|星期|礼拜)[一二三四五六日天]"                                            # 周三 / 星期三
    r"|百分之\s*(?:百|[零〇一二两三四五六七八九十百千万亿\d.点]+)"                     # 百分之三十
    r"|\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|％|万|亿|千|百|人|天|周|个月|小时|分钟|元|块(?!儿)|美元|k|K|w|W)"  # amounts
    r"|[一二两三四五六七八九十][零〇一二两三四五六七八九十百千万亿\d点]*\s*(?:万元|亿元|千元|百元|元|块钱|块(?!儿)|美元)"
)
_GENERIC_OWNER_PLACEHOLDERS = frozenset({
    "未指定", "未提及", "待定", "未定", "待确认", "说话人待确认", "未知", "无", "暂无", "不详",
    "全体", "全员", "所有人", "全组", "团队", "大家", "双方", "各方", "我方", "对方", "客户",
    "all", "everyone", "everybody", "team", "tbd", "tba", "n/a", "na", "none", "null",
    "unassigned", "unknown",
})
_OWNER_SPLIT_RE = re.compile(r"[、,，/／;；&]+")
_PARTICIPANTS_LINE_RE = re.compile(r"^参会人\s*[：:]\s*(.+)$")


def _normalize_for_lookup(text: str) -> str:
    return normalize_fact_lookup_text(text)


def _needle_in_haystack(needle: str, haystack: str) -> bool:
    if not needle:
        return True
    if not needle[0].isdigit() and not needle[-1].isdigit():
        return needle in haystack
    head = r"(?<![\d.])" if needle[0].isdigit() else ""
    tail = r"(?![\d.])" if needle[-1].isdigit() else ""
    return bool(re.search(f"{head}{re.escape(needle)}{tail}", haystack))


def flag_unverified(
    text: str,
    transcript_text: str,
    *,
    _normalized_transcript: str | None = None,
) -> str:
    """Append 「待核对」 when a date / amount in ``text`` is absent from the transcript."""
    if not text or text.endswith(UNVERIFIED_MARK) or (not transcript_text and not _normalized_transcript):
        return text
    matches = list(_CHECKABLE_RE.finditer(text))
    if not matches:
        return text
    haystack = (
        _normalized_transcript
        if _normalized_transcript is not None
        else _normalize_for_lookup(transcript_text)
    )
    for match in matches:
        needle = _normalize_for_lookup(match.group(0))
        if needle and not _needle_in_haystack(needle, haystack):
            return text + UNVERIFIED_MARK
    return text


_TRANSCRIPT_SOURCE_LINE = re.compile(
    r"^(?:\[#(?P<sid>\d+)\]\s*)?(?:\[(?P<ts>\d{1,2}:\d{2}:\d{2})\]\s*)?"
    r"(?:(?P<speaker>[^：\n]+?)：)?(?P<text>.*)$"
)


def _cited_source_text(transcript_text: str, source_ids: Any) -> str:
    """Spoken text of the cited 1-based transcript lines, if those ids resolve."""
    if not isinstance(source_ids, list) or not transcript_text:
        return ""
    bodies: list[str] = []
    for raw in transcript_text.splitlines():
        match = _TRANSCRIPT_SOURCE_LINE.match(raw.strip())
        bodies.append((match.group("text") if match is not None else raw).strip())
    parts: list[str] = []
    for value in source_ids:
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if 1 <= value <= len(bodies) and bodies[value - 1]:
            parts.append(bodies[value - 1])
    return "\n".join(parts)


def flag_unverified_against_sources(
    text: str,
    transcript_text: str,
    source_ids: Any,
    *,
    _normalized_transcript: str | None = None,
) -> str:
    """Flag a fact that is absent from the transcript or from its cited lines."""
    flagged = flag_unverified(text, transcript_text, _normalized_transcript=_normalized_transcript)
    if flagged != text or not text:
        return flagged
    cited = _cited_source_text(transcript_text, source_ids)
    if not cited:
        return text
    return flag_unverified(text, cited)


_TRANSCRIPT_REVIEW_LINE = re.compile(
    r"^(?:\[(?P<ts>\d{2}:\d{2}:\d{2})\]\s*)?(?P<speaker>[^：\n]+?)：(?P<text>.*)$"
)
_REVIEW_MARK = re.compile(
    r"（(?:归属待核对|归属已调整|内容可能缺失)(?:，(?:归属待核对|归属已调整|内容可能缺失))*）"
)


def _transcript_review_lines(transcript_text: str) -> list[tuple[str, str, str, bool]]:
    rows: list[tuple[str, str, str, bool]] = []
    for raw in (transcript_text or "").splitlines():
        match = _TRANSCRIPT_REVIEW_LINE.match(raw.strip())
        if match is None:
            continue
        speaker = match.group("speaker").strip()
        uncertain = (
            "归属待核对" in speaker
            or "归属已调整" in speaker
            or "说话人待确认" in speaker
            or "待确认" in speaker
        )
        rows.append((
            match.group("ts") or "",
            _REVIEW_MARK.sub("", speaker).strip(),
            match.group("text").strip(),
            uncertain,
        ))
    return rows


_ASSIGNMENT_CLAUSE = re.compile(r"[^，,；;。.!！?？]+[?？]?")
_ASSIGNMENT_TIME = re.compile(r"^在?(?:今天|明天|后天|(?:本|下)?周[一二三四五六日天]|本周|下周)(?:之?前)?")
_ASSIGNMENT_DOUBT = re.compile(
    r"[?？]|[吗么呢]$|谁|哪位|是否|能否|可否|要不要|有没有|不是|并非|并没|没有|无需|别让|"
    r"不(?:再|用|必|能|要|该|会|应|由|让|请|交给|负责)|没负责|可能|假如|如果|要是|假设|除非|"
    r"禁止|拒绝|取消|撤销|否认|原定|之前|原来|曾经|举例|比如|提议|考虑|打算|建议|暂缓|并不|不能"
)


def _task_in_line(task: str, text: str) -> bool:
    compact_task = re.sub(r"\s+", "", task or "")
    compact_text = re.sub(r"\s+", "", text or "")
    return len(compact_task) >= 2 and compact_task in compact_text


def _task_mentioned(task: str, text: str) -> bool:
    if _task_in_line(task, text):
        return True
    compact_task = re.sub(r"\s+", "", task or "")
    compact_text = re.sub(r"\s+", "", text or "")
    if len(compact_task) < 4:
        return False
    midpoint = len(compact_task) // 2
    left, right = compact_task[:midpoint], compact_task[midpoint:]
    return len(left) >= 2 and len(right) >= 2 and left in compact_text and right in compact_text


def _line_clearly_assigns(owner: str, task: str, speaker: str, text: str) -> bool:
    """Only a direct commitment to this task can resolve a disputed source."""
    task = re.sub(r"\s+", "", task)
    if len(task) < 2:
        return False
    name = re.escape(re.sub(r"\s+", "", owner))
    actor = rf"(?:{name}|我)" if owner == speaker else name
    assignment = re.compile(
        rf"由?{actor}(?:来)?负责|(?:请|交给|分配给|指派给){name}(?:来)?(?:负责)?"
    )
    # A leading condition or trailing request for agreement governs the whole sentence.
    compact = re.sub(r"\s+", "", text)
    if re.search(r"如果|假如|除非|要是|假设|只是例子|改由|改为|取消|撤销|[“”「」『』\"]|行不行|可以吗", compact):
        return False
    for clause in _ASSIGNMENT_CLAUSE.findall(compact):
        if _ASSIGNMENT_DOUBT.search(clause):
            continue
        for match in assignment.finditer(clause):
            before, after = clause[:match.start()], clause[match.end():]
            action = _ASSIGNMENT_TIME.sub("", after)
            if action.startswith(task) and not action[len(task):].startswith(("的", "样本", "示例", "模板", "人选")):
                return True
            if before.endswith(task) and after in ("", "处理", "完成", "跟进"):
                return True
            # 报价由李明负责提交 → 提交报价. Never join words across clauses
            # or skip an intervening action such as 请李明确认谁来提交报价.
            if after and task.startswith(after) and before.endswith(task[len(after):]):
                return True
    return False


def _line_conflicts_with_owner(owner: str, task: str, speaker: str, text: str) -> bool:
    """Detect explicit denial, cancellation, or reassignment away from ``owner`` for ``task``."""
    compact_task = re.sub(r"\s+", "", task or "")
    compact_owner = re.sub(r"\s+", "", owner or "")
    if len(compact_task) < 2 or not compact_owner:
        return False
    compact_speaker = re.sub(r"\s+", "", speaker or "")
    name = re.escape(compact_owner)
    actor = rf"(?:{name}|我)" if compact_owner == compact_speaker else name
    neg_actor = re.compile(
        rf"{actor}(?:并|也|已|就|都|先|暂|本来)?(?:不(?:再|用|必|会|能|要|该|由|负责|参与|跟进|处理)?|没(?:有)?负责|并非负责)"
        rf"|(?:不是|并非|不由|不用|无需|别让|不让|不请|不归|不交给|禁止|拒绝(?:让)?){actor}"
    )
    cancel_task = re.compile(r"取消|撤销|作罢|不用再")
    reassign_other = re.compile(r"(?:改由|改为|换由|另请|交给|分配给|指派给)([^，,；;。.!！?？]{1,12})")
    compact = re.sub(r"\s+", "", text or "")
    for clause in _ASSIGNMENT_CLAUSE.findall(compact):
        if not _task_mentioned(compact_task, clause):
            continue
        if neg_actor.search(clause):
            return True
        if cancel_task.search(clause):
            return True
        for m in reassign_other.finditer(clause):
            target = m.group(1)
            if compact_owner not in target and not (
                compact_owner == compact_speaker and target.startswith("我")
            ):
                return True
    clean_speaker = (speaker or "").strip()
    if (
        clean_speaker
        and compact_speaker != compact_owner
        and clean_speaker not in _GENERIC_OWNER_PLACEHOLDERS
        and not clean_speaker.startswith("说话人待确认")
        and _line_clearly_assigns(clean_speaker, compact_task, clean_speaker, text)
    ):
        return True
    for other in _explicit_assignees(speaker, text):
        compact_other = re.sub(r"\s+", "", other)
        if (
            compact_other
            and compact_other != compact_owner
            and compact_other not in _GENERIC_OWNER_PLACEHOLDERS
            and _line_clearly_assigns(other, compact_task, speaker, text)
        ):
            return True
    return False


def _explicit_assignees(speaker: str, text: str) -> list[str]:
    """Names a line directly puts in charge, plus the speaker when they say 我负责."""
    compact = re.sub(r"\s+", "", text or "")
    found: list[str] = []
    for match in re.finditer(r"由([^，,；;。.!！?？]{1,8}?)(?:来)?负责", compact):
        found.append(match.group(1))
    clean_speaker = re.sub(r"\s+", "", speaker or "")
    if clean_speaker and re.search(rf"(?:我|{re.escape(clean_speaker)})(?:来)?负责", compact):
        found.append(clean_speaker)
    return found


def _owner_needs_confirmation(owner: str, task: str, timestamp: str, transcript_text: str) -> bool:
    """A named owner is not certain when source attribution is disputed or conflicted."""
    clean = (owner or "").strip()
    if clean.endswith(UNVERIFIED_MARK):
        clean = clean[: -len(UNVERIFIED_MARK)].strip()
    if not clean or clean in _GENERIC_OWNER_PLACEHOLDERS:
        return False
    lines = _transcript_review_lines(transcript_text)
    cited = [row for row in lines if timestamp and row[0] == timestamp]
    task_rows = [row for row in lines if _task_mentioned(task, row[2])]
    disputed = any(row[3] for row in cited) or any(row[3] for row in task_rows)
    known_names = {row[1] for row in lines if row[1]}
    has_conflict = any(
        _line_conflicts_with_owner(clean, task, row[1], row[2]) for row in task_rows
    ) or any(
        other != clean and _line_clearly_assigns(other, task, row[1], row[2])
        for row in task_rows
        for other in known_names
    )
    only_questions = bool(task_rows) and all(
        bool(re.search(r"[?？]|[吗么呢]$|谁|哪位|是否|能否|可否|要不要", row[2]))
        for row in task_rows
    )
    if not disputed and not has_conflict and not only_questions:
        return False
    # A later clear, non-uncertain commitment resolves earlier doubt/negation;
    # a later revocation or reassignment invalidates an earlier commitment.
    for _ts, speaker, text, uncertain in reversed(lines):
        if not _task_mentioned(task, text):
            continue
        if not uncertain and _line_clearly_assigns(clean, task, speaker, text):
            return False
        if _line_conflicts_with_owner(clean, task, speaker, text):
            return True
        if disputed and re.search(r"改由|改为|取消|撤销|不再|不用|不负责|另行安排|换人|交给|负责", text):
            return True
    return True


def _summary_mentions_unconfirmed_owner(summary, payload, transcript_text, fix) -> bool:
    for item in _as_list(payload.get("action_items")):
        if not isinstance(item, dict):
            continue
        raw_owner = _as_text(item.get("owner")).lstrip("@").strip()
        if not raw_owner:
            continue
        owner = fix(raw_owner)
        task = _as_text(item.get("task"))
        if (owner in summary or _task_mentioned(task, summary)) and _owner_needs_confirmation(
            owner, task, _as_text(item.get("ts")).strip(), transcript_text,
        ):
            return True
    return False


def _flag_unverified_owner(
    owner: str,
    *,
    speaker_names: Mapping[int, str] | None,
    meta_lines: Sequence[str],
    transcript_text: str,
) -> str:
    if not owner or owner.endswith(UNVERIFIED_MARK):
        return owner
    known_names = {
        re.sub(r"\s+", "", str(v)).casefold()
        for v in (speaker_names or {}).values()
        if str(v or "").strip()
    }
    known_ids = {
        int(k)
        for k, v in (speaker_names or {}).items()
        if str(k).lstrip("-").isdigit() and int(k) > 0 and str(v or "").strip()
    }
    participant_blobs = [
        m.group(1).strip()
        for line in (meta_lines or ())
        if line and (m := _PARTICIPANTS_LINE_RE.match(str(line).strip()))
    ]
    if not transcript_text and not known_names and not participant_blobs:
        return owner
    compact_transcript = re.sub(r"\s+", "", transcript_text or "").casefold()
    compact_participants = " ".join(re.sub(r"\s+", "", p).casefold() for p in participant_blobs)
    parts = [p.lstrip("@").strip() for p in _OWNER_SPLIT_RE.split(owner) if p.lstrip("@").strip()]
    for part in parts:
        folded = re.sub(r"\s+", "", part).casefold()
        if not folded or folded in _GENERIC_OWNER_PLACEHOLDERS or part in _GENERIC_OWNER_PLACEHOLDERS:
            continue
        spk_match = _SPEAKER_LABEL_FULL_RE.match(part)
        if spk_match is not None:
            sid = int(spk_match.group(1))
            if sid in known_ids or re.search(rf"(?<!\d)说话人\s*0*{sid}(?!\d)", transcript_text or ""):
                continue
            return owner + UNVERIFIED_MARK
        if (
            folded in known_names
            or (compact_participants and folded in compact_participants)
            or (compact_transcript and folded in compact_transcript)
        ):
            continue
        return owner + UNVERIFIED_MARK
    return owner


def apply_speaker_names(text: str, names: Mapping[int, str] | None) -> str:
    """Replace 「说话人N」 with a manual or source-validated display name."""
    if not names or not text:
        return text

    def _swap(match: re.Match) -> str:
        sid = int(match.group(1))
        name = (names.get(sid) or "").strip()
        return name or match.group(0)

    return _SPEAKER_LABEL_RE.sub(_swap, text)


def _citation_suffix(item: Mapping[str, Any], duration_ms: int | None) -> str:
    """Prefer ``[hh:mm:ss]``; fall back to ``[#source_id]`` when no valid timestamp exists."""
    ts = _ts(item.get("ts"), duration_ms)
    if ts:
        return ts
    raw_ids = item.get("source_ids")
    if isinstance(raw_ids, list):
        first = next((int(i) for i in raw_ids if isinstance(i, int) and not isinstance(i, bool) and i > 0), 0)
        if first > 0:
            return f"[#{first}]"
    return ""


def _canonical_speaker_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Keep generated literal names connected to stable speaker numbers.

    The worker records its own name snapshot, never a model's identity guess.
    Canonicalise before rendering so later corrections and even name swaps do
    not get undone by old literal names embedded in the stored JSON.
    """
    snapshot = payload.get("_speaker_names")
    if not isinstance(snapshot, dict):
        return payload
    owners: dict[str, set[int]] = {}
    for sid, name in snapshot.items():
        if str(sid).isdigit() and int(sid) > 0 and isinstance(name, str) and name.strip():
            owners.setdefault(name.strip(), set()).add(int(sid))
    aliases = {name: speaker_label(next(iter(ids))) for name, ids in owners.items() if len(ids) == 1}
    if not aliases:
        return payload
    patterns: list[tuple[re.Pattern[str], str]] = []
    for name in sorted(aliases, key=len, reverse=True):
        patterns.append((_label_pattern(name), aliases[name]))
    # Simultaneous single-pass match so swapping 张三 <-> 李四 never collides.
    combined = re.compile(
        "|".join(f"(?P<_g{i}>{pat.pattern})" for i, (pat, _) in enumerate(patterns))
    )

    def _sub(match: re.Match[str]) -> str:
        group_name = match.lastgroup
        if group_name and group_name.startswith("_g"):
            return patterns[int(group_name[2:])][1]
        return aliases.get(match.group(), match.group())

    def _replace_text(text: str) -> str:
        return combined.sub(_sub, text)

    def canonical(value):
        if isinstance(value, str):
            return _replace_text(value)
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, dict):
            return {
                key: (item if key.startswith("_") else canonical(item))
                for key, item in value.items()
                if key != "_speaker_names"
            }
        return value

    return canonical(dict(payload))


canonicalize_speaker_payload = _canonical_speaker_payload


def render_markdown(
    payload: Mapping[str, Any] | None,
    *,
    template: MinutesTemplate,
    title_fallback: str = "会议纪要",
    duration_ms: int | None = None,
    transcript_text: str = "",
    speaker_names: Mapping[int, str] | None = None,
    meta_lines: Sequence[str] = (),
    extra_lookup_text: str = "",
) -> str:
    """Render the structured minutes; missing sections become placeholders."""
    payload = _canonical_speaker_payload(payload or {})
    if template.is_refinement:
        from sayink.transcript_refiner import render_refinement

        return apply_speaker_names(render_refinement(dict(payload)), speaker_names)
    title = _as_text(payload.get("title")) or title_fallback
    out: list[str] = [f"# {apply_speaker_names(title, speaker_names)}"]
    if meta_lines:
        out.append("")
        out.extend(f"- {line}" for line in meta_lines if line)
    corpus = transcript_text
    extra = (extra_lookup_text or "").strip()
    if extra:
        corpus = (corpus + "\n" + extra).strip() if corpus else extra
    normalized_transcript = _normalize_for_lookup(corpus) if corpus else ""

    def section(key: str) -> None:
        out.append("")
        out.append(f"## {section_title(template, key)}")
        body = _render_section(
            key,
            payload,
            duration_ms,
            transcript_text,
            speaker_names,
            normalized_transcript=normalized_transcript,
            meta_lines=meta_lines,
        )
        out.append(body if body else EMPTY_SECTION_TEXT)

    for key in template.sections:
        if key in ALL_SECTIONS:
            section(key)
    return "\n".join(out).rstrip() + "\n"


def _render_topics_section(
    payload: Mapping[str, Any],
    duration_ms: int | None,
    fix: Callable[[str], str],
) -> str:
    lines: list[str] = []
    for topic in _as_list(payload.get("topics")):
        if not isinstance(topic, dict):
            continue
        heading = fix(_as_text(topic.get("title")))
        points = [p for p in _as_list(topic.get("points")) if isinstance(p, dict) and _as_text(p.get("text"))]
        if not heading and not points:
            continue
        if heading:
            lines.append(f"### {heading}")
        for point in points:
            cite = _citation_suffix(point, duration_ms)
            lines.append(f"- {fix(_as_text(point.get('text')))}{(' ' + cite) if cite else ''}")
    return "\n".join(lines)


def _render_bullet_section(
    key: str,
    payload: Mapping[str, Any],
    duration_ms: int | None,
    transcript_text: str,
    fix: Callable[[str], str],
    *,
    normalized_transcript: str | None = None,
) -> str:
    lines = []
    for item in _as_list(payload.get(key)):
        text = _as_text(item.get("text")) if isinstance(item, dict) else _as_text(item)
        if not text:
            continue
        if key == SECTION_DECISIONS:
            source_ids = item.get("source_ids") if isinstance(item, dict) else None
            text = flag_unverified_against_sources(
                text,
                transcript_text,
                source_ids,
                _normalized_transcript=normalized_transcript,
            )
        cite = _citation_suffix(item, duration_ms) if isinstance(item, dict) else ""
        lines.append(f"- {fix(text)}{(' ' + cite) if cite else ''}")
    return "\n".join(lines)


def _render_action_items_section(
    payload: Mapping[str, Any],
    duration_ms: int | None,
    transcript_text: str,
    fix: Callable[[str], str],
    *,
    normalized_transcript: str | None = None,
    speaker_names: Mapping[int, str] | None = None,
    meta_lines: Sequence[str] = (),
) -> str:
    lines = []
    for item in _as_list(payload.get("action_items")):
        if not isinstance(item, dict):
            continue
        task = _as_text(item.get("task"))
        if not task:
            continue
        raw_owner = _as_text(item.get("owner")).lstrip("@").strip()
        owner = fix(raw_owner) if raw_owner else "未指定"
        if raw_owner:
            owner = _flag_unverified_owner(
                owner,
                speaker_names=speaker_names,
                meta_lines=meta_lines,
                transcript_text=transcript_text,
            )
        source_ts = _as_text(item.get("ts")).strip()
        if item.get("_uncertain_source") or _owner_needs_confirmation(owner, task, source_ts, transcript_text):
            owner = "待确认"
        task = flag_unverified_against_sources(
            task,
            transcript_text,
            item.get("source_ids"),
            _normalized_transcript=normalized_transcript,
        )
        due = _as_text(item.get("due")) or "未提及"
        if due != "未提及":
            due = flag_unverified_against_sources(
                due,
                transcript_text,
                item.get("source_ids"),
                _normalized_transcript=normalized_transcript,
            )
        cite = _citation_suffix(item, duration_ms)
        lines.append(f"- [ ] {fix(task)} — @{owner} · {due}{(' ' + cite) if cite else ''}")
    return "\n".join(lines)


def _render_chapters_section(
    payload: Mapping[str, Any],
    duration_ms: int | None,
    fix: Callable[[str], str],
) -> str:
    lines = []
    for chapter in _as_list(payload.get("chapters")):
        if not isinstance(chapter, dict):
            continue
        heading = fix(_as_text(chapter.get("title")))
        if not heading:
            continue
        start = _ts(chapter.get("start"), duration_ms)
        end = _ts(chapter.get("end"), duration_ms)
        span = f"{start} – {end} " if (start and end) else (f"{start} " if start else "")
        summary = fix(_as_text(chapter.get("summary")))
        lines.append(f"- {span}**{heading}**{('：' + summary) if summary else ''}")
    return "\n".join(lines)


def _render_speakers_section(
    payload: Mapping[str, Any],
    duration_ms: int | None,
    names: Mapping[int, str] | None,
    fix: Callable[[str], str],
) -> str:
    lines = []
    for speaker in _as_list(payload.get("speakers")):
        if not isinstance(speaker, dict):
            continue
        label = _as_text(speaker.get("label"))
        summary = fix(_as_text(speaker.get("summary")))
        if not label and not summary:
            continue
        match = _SPEAKER_LABEL_RE.search(label)
        if match:
            label = speaker_label(int(match.group(1)), dict(names) if names else None)
        suggested = _as_text(speaker.get("suggested_name"))
        if suggested.lower() in ("null", "none"):
            suggested = ""
        hint = ""
        known_name = bool(names) and (
            (match is not None and int(match.group(1)) in names)
            or label in names.values()
        )
        if suggested and suggested != label and not known_name:
            ts = _ts(speaker.get("evidence_ts"), duration_ms)
            hint = f"（可能是 {suggested}{(' ' + ts) if ts else ''}）"
        lines.append(f"- **{label}**{hint}：{summary or EMPTY_SECTION_TEXT}")
    return "\n".join(lines)


def _render_section(
    key: str,
    payload: Mapping[str, Any],
    duration_ms: int | None,
    transcript_text: str,
    names: Mapping[int, str] | None,
    *,
    normalized_transcript: str | None = None,
    meta_lines: Sequence[str] = (),
) -> str:
    def fix(text: str) -> str:
        return apply_speaker_names(text, names)

    if key == SECTION_SUMMARY:
        text = fix(_as_text(payload.get("summary")))
        if text and _summary_mentions_unconfirmed_owner(text, payload, transcript_text, fix):
            if "归属待核对" not in text:
                text += "（归属待核对）"
        return text
    if key == SECTION_TOPICS:
        return _render_topics_section(payload, duration_ms, fix)
    if key in (SECTION_DECISIONS, SECTION_OPEN_QUESTIONS):
        return _render_bullet_section(
            key, payload, duration_ms, transcript_text, fix, normalized_transcript=normalized_transcript
        )
    if key == SECTION_ACTION_ITEMS:
        return _render_action_items_section(
            payload,
            duration_ms,
            transcript_text,
            fix,
            normalized_transcript=normalized_transcript,
            speaker_names=names,
            meta_lines=meta_lines,
        )
    if key == SECTION_CHAPTERS:
        return _render_chapters_section(payload, duration_ms, fix)
    if key == SECTION_SPEAKERS:
        return _render_speakers_section(payload, duration_ms, names, fix)
    return ""


_CJK_ALLOWED_BEFORE = (
    "由请和与及跟同向给对让叫找被把从替为据按听等派约邀帮陪拉连除在是有或但而并"
    "因待经如若当即含属系将就才都也还又再先后问看见归使令转交推选定点知醒排托助合持谢询复馈接"
)
_CJK_ALLOWED_AFTER_SINGLE = (
    "负责审核补充确认说明汇报参加记录整理总结提出建议决定安排介绍解释指出表示问道说讲"
    "的了着过和与及并而把被在从对向给跟同推落完交沟协评复准牵主配支处排修验测核拍签"
    "反更调优拆合发移承运转联通邀出列认觉希预计回答追询展演判担关需已将会要应可能先再后也都还又未没不于就等"
    "明下周继目当自一"
)
_CJK_ALLOWED_AFTER_PHRASES = (
    "强调|跟进|同步|推进|落实|提交|完成|交付|对接|沟通|协调|评审|复盘|准备|牵头|主导|"
    "协助|配合|支持|处理|解决|排查|修复|验证|测试|核对|核实|审批|拍板|签字|反馈|更新|"
    "修改|调整|优化|拆分|合并|提供|发送|移交|承接|承担|认领|转交|联系|通知|提醒|邀请|"
    "主持|出席|列席|发言|提到|认为|觉得|同意|反对|质疑|要求|希望|预计|计划|承诺|回应|"
    "回答|答复|回复|追问|询问|提问|分享|展示|演示|分析|评估|判断|担忧|担心|关注|关心|"
    "这边|那边|已经"
)
_TITLE_EXTENSION_GUARD = r"(?!(?:监|经理|裁|工|管|助|编|师|长))"


def _name_bounds(label: str) -> tuple[str, str]:
    """Don't let a short label rewrite a longer token.

    ``说话人2`` stops before ``说话人21``. A Chinese name may be preceded by
    common prepositions/conjunctions (由/请/和/与/让/给/跟/找/向…) and followed
    by verbs/particles (确认/跟进/负责/同步/汇报/提出…), while blocking title
    extensions (``王总`` must not hit ``王总监`` / ``王总经理``).
    """
    head = r"(?<![0-9A-Za-z])" if re.match(r"[0-9A-Za-z]", label) else ""
    tail = r"(?![0-9A-Za-z])" if re.search(r"[0-9A-Za-z]$", label) else ""
    if re.search(r"[\u4e00-\u9fff]", label):
        cjk_head = rf"(?:(?<![\u4e00-\u9fff])|(?<=[{_CJK_ALLOWED_BEFORE}]))"
        head = head or cjk_head
        title_guard = _TITLE_EXTENSION_GUARD if label.endswith(("总", "工", "师", "长", "导")) else ""
        following = (
            rf"{title_guard}(?:(?![\u4e00-\u9fff])|(?=(?:{_CJK_ALLOWED_AFTER_PHRASES}|[{_CJK_ALLOWED_AFTER_SINGLE}])))"
        )
        tail = f"(?![0-9A-Za-z]){following}" if tail else following
    return head, tail


def _label_pattern(label: str) -> re.Pattern[str]:
    stripped = label.strip()
    generic = _SPEAKER_LABEL_FULL_RE.match(stripped)
    head, tail = _name_bounds(stripped)
    if generic is not None:
        num = int(generic.group(1))
        return re.compile(rf"{head}说话人\s*0*{num}(?!\d)")
    return re.compile(head + re.escape(stripped) + tail)


def replace_names_in_markdown(markdown: str, old_label: str, new_label: str) -> tuple[str, int]:
    """Whole-label replacement for user-edited (free text) notes; returns the
    new text and how many places changed."""
    if not old_label or not new_label or old_label == new_label:
        return markdown, 0
    return _label_pattern(old_label).subn(lambda _: new_label, markdown)
