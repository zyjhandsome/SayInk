"""Turn pasted or saved meeting text into ordered turns.

A format is used only when its cue repeats. A memo that happens to contain
one colon stays plain text, and the caller decides whether missing speakers
or timestamps may be shown to the model.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Sequence

IMPORT_SOURCE = "import_text"

# The largest supported calendar timestamp (9999-12-31T23:59:59.999Z).
# Relative offsets and durations must also leave room for the meeting start.
_MAX_TRANSCRIPT_MS = 253_402_300_799_999
_MAX_SPEAKER_ID = (1 << 63) - 1  # SQLite INTEGER

_STOP_LABELS = frozenset({
    "背景", "注意", "摘要", "议程", "时间", "参会人", "标题", "说明", "备注", "总结", "结论", "主题",
})
_NOT_NAMES = _STOP_LABELS | {"http", "https", "ftp", "file", "mailto"}
_NOT_NAMES_FOLDED = frozenset(item.casefold() for item in _NOT_NAMES)
_NUMBERED = re.compile(r"^(?:说话人|发言人|speaker)\s*(\d+)$", re.IGNORECASE)
_CLOCK_IN_LABEL = re.compile(r"\d{1,2}:\d{2}")
_SENTENCE_PUNCT = "。！？!?，,"
_CUE_TIME = re.compile(
    r"(?<![\d:])(?:(?P<sh>\d+):)?(?P<sm>\d{1,2}):(?P<ss>\d{2})[.,](?P<sms>\d{1,9})\s*-->\s*"
    r"(?:(?P<eh>\d+):)?(?P<em>\d{1,2}):(?P<es>\d{2})[.,](?P<ems>\d{1,9})"
)
_LOOSE_CUE_ARROW = re.compile(r"(?<![\d:])\d+:\d{1,2}(?::\d{1,2})?(?:[.,]\d+)?\s*-->\s*\d+:\d{1,2}")
_VTT_META_BLOCK = re.compile(r"^(?:NOTE|STYLE|REGION)(?:$|[ \t])", re.IGNORECASE)
_VTT_INLINE_TIME = re.compile(r"<(?:\d{1,}:)?\d{1,2}:\d{2}[.,]\d{1,9}>")
_VTT_INLINE_TAG = re.compile(
    r"</?(?:c|v|i|b|u|s|ruby|rt|rp|lang|font)(?:\.[^\s/>]+)*(?:\s+[^>]*)?>",
    re.IGNORECASE,
)
_DATE_TOKEN = r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?"
_MERIDIEM_TOKEN = r"(?:上午|下午|早上|清晨|中午|傍晚|晚上|凌晨|AM|PM|am|pm)"
_CLOCK = r"(?P<a>\d{1,3}):(?P<b>\d{2})(?::(?P<c>\d{2}))?"
_TRAILING_DATE = re.compile(
    rf"(?:\s+{_DATE_TOKEN})?(?:\s*{_MERIDIEM_TOKEN})?\s*$"
)
_HAS_WALL_HINT = re.compile(rf"(?:{_DATE_TOKEN}|{_MERIDIEM_TOKEN})")
_PM_HINT = re.compile(r"(?:下午|傍晚|晚上|\bPM\b|\bpm\b)")
_AM_MIDNIGHT_HINT = re.compile(r"(?:凌晨|\bAM\b|\bam\b)")
_BLOCK_HEADER = re.compile(
    rf"^(?P<who>.{{1,48}}?)\s*[\(（]?\s*{_CLOCK}\s*(?P<ampm>AM|PM|am|pm)?\s*[\)）]?\s*$"
)
_DATE_FIRST_HEADER = re.compile(
    rf"^(?P<date>{_DATE_TOKEN})\s*(?P<mer>{_MERIDIEM_TOKEN})?\s*{_CLOCK}\s+(?P<who>.{{1,24}}?)\s*$"
)
_TIMED_COLON = re.compile(
    rf"^(?P<who>.{{1,48}}?)\s*[\(（]?\s*{_CLOCK}\s*(?P<ampm>AM|PM|am|pm)?\s*[\)）]?\s*[：:]\s*(?P<body>\S.*)$"
)
_BRACKET = re.compile(
    rf"^\[(?:(?P<date>{_DATE_TOKEN})\s*)?(?:(?P<mer>{_MERIDIEM_TOKEN})\s*)?"
    rf"(?P<a>\d{{1,3}}):(?P<b>\d{{2}})(?::(?P<c>\d{{2}}))?(?:\s*(?P<ampm>AM|PM|am|pm))?\]\s*"
    r"(?:(?P<who>[^：:\]]{1,24})[：:])?\s*(?P<body>\S.*)$"
)
_DATE_FIRST_COLON = re.compile(
    rf"^(?P<date>{_DATE_TOKEN})\s*(?P<mer>{_MERIDIEM_TOKEN})?\s*{_CLOCK}\s+"
    r"(?P<who>[^：:\n]{1,24})[：:]\s*(?P<body>\S.*)$"
)
_DIALOGUE = re.compile(r"^(?P<who>[^：:\n]{1,12})[：:]\s*(?P<body>\S.*)$")
_SPEAKER_PREFIX = re.compile(r"^(?P<who>[^：:\n]{1,16})[：:]\s*(?P<body>\S.*)$", re.DOTALL)
_VTT_VOICE = re.compile(r"^<v(?:\.[^\s>]+)*[ \t]+([^>]+)>(.*?)(?:</v>)?\s*$", re.DOTALL | re.IGNORECASE)
_H1 = re.compile(r"^#\s+(.+?)\s*$")
_SUPPRESSED_POLISHED_MARKER = "\u200b"


@dataclass(frozen=True)
class ImportedTurn:
    speaker_label: str
    offset_ms: int | None
    duration_ms: int
    text: str


class TranscriptDecodeError(ValueError):
    """The bytes are not a transcript the user can import. Keep the current text."""


@dataclass(frozen=True)
class ImportedTranscript:
    title: str
    turns: tuple[ImportedTurn, ...]
    format_label: str
    discarded: int = 0
    skipped: tuple[str, ...] = ()
    wall_clock_offsets: bool = False

    @property
    def has_timestamps(self) -> bool:
        return any(turn.offset_ms is not None for turn in self.turns)

    @property
    def has_speakers(self) -> bool:
        return any(turn.speaker_label.strip() for turn in self.turns)


def _detect_bomless_utf_wide(data: bytes) -> str | None:
    """Detect unmistakable BOM-less UTF-32/UTF-16 byte layouts before 8-bit codecs."""
    n = len(data)
    if n >= 4 and n % 4 == 0:
        units = n // 4
        if (
            data[3::4].count(0) == units
            and data[2::4].count(0) == units
            and (data[0::4].count(0) < units or data[1::4].count(0) < units)
        ):
            return "utf-32-le"
        if (
            data[0::4].count(0) == units
            and data[1::4].count(0) == units
            and (data[2::4].count(0) < units or data[3::4].count(0) < units)
        ):
            return "utf-32-be"
    if n >= 2:
        pairs = max(1, n // 2)
        even_nuls = data[0::2].count(0)
        odd_nuls = data[1::2].count(0)
        threshold = 1 if pairs <= 2 else max(2, pairs // 4)
        if odd_nuls >= threshold and odd_nuls > even_nuls * 3:
            return "utf-16-le"
        if even_nuls >= threshold and even_nuls > odd_nuls * 3:
            return "utf-16-be"
    return None


def _score_utf16_text(decoded: str) -> float:
    if not decoded:
        return -1e9
    score = 0.0
    for ch in decoded:
        cp = ord(ch)
        if cp in (0x09, 0x0A, 0x0D) or 0x20 <= cp <= 0x7E or (
            0x4E00 <= cp <= 0x9FFF
            or 0x3400 <= cp <= 0x4DBF
            or 0x3000 <= cp <= 0x303F
            or 0xFF01 <= cp <= 0xFF60
            or 0x2010 <= cp <= 0x203B
            or 0x00A0 <= cp <= 0x024F
        ):
            score += 3.0
        elif (
            cp < 0x20
            or 0x7F <= cp <= 0x9F
            or 0xE000 <= cp <= 0xF8FF
            or cp in (0x0900, 0x0A00, 0x0D00, 0x2000, 0xFFFE, 0xFFFF)
        ):
            score -= 8.0
        else:
            score -= 1.5
    return score


def _try_bomless_utf16(data: bytes, *, min_avg: float = 1.0) -> str | None:
    if len(data) < 2 or len(data) % 2 != 0:
        return None
    best_text: str | None = None
    best_score = -1e9
    for enc in ("utf-16-le", "utf-16-be"):
        try:
            candidate = data.decode(enc)
        except UnicodeDecodeError:
            continue
        if not candidate:
            continue
        score = _score_utf16_text(candidate)
        if score >= len(candidate) * min_avg and score > best_score:
            best_score = score
            best_text = candidate
    return best_text


def decode_transcript(data: bytes) -> str:
    """UTF-32/UTF-16 BOM first, then UTF-8 / BOM-less UTF-16 / GB18030.

    Replacement characters are not used: a damaged file must not become a meeting.
    """
    if not data or not data.strip(b"\x00 \t\r\n"):
        raise TranscriptDecodeError("文件是空的，没有可导入的文字。")
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        try:
            text = data.decode("utf-32")
        except UnicodeDecodeError as exc:
            raise TranscriptDecodeError("文字稿的 UTF-32 内容不完整，文件可能被截断。") from exc
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise TranscriptDecodeError("文字稿的 UTF-16 内容不完整，文件可能被截断。") from exc
    else:
        text = None
        wide = _detect_bomless_utf_wide(data) if b"\x00" in data else None
        if wide is not None:
            if wide.startswith("utf-16") and len(data) % 2 != 0:
                raise TranscriptDecodeError("文字稿的 UTF-16 内容不完整，文件可能被截断。")
            try:
                text = data.decode(wide)
            except UnicodeDecodeError as exc:
                label = "UTF-32" if wide.startswith("utf-32") else "UTF-16"
                raise TranscriptDecodeError(f"文字稿的 {label} 内容不完整，文件可能被截断。") from exc
        if text is None:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = None
        if text is None and b"\x00" in data:
            if len(data) % 2 != 0:
                raise TranscriptDecodeError("文字稿的 UTF-16 内容不完整，文件可能被截断。")
            text = _try_bomless_utf16(data, min_avg=1.0)
        if text is None:
            try:
                text = data.decode("gb18030")
            except UnicodeDecodeError as exc:
                text = _try_bomless_utf16(data, min_avg=2.0)
                if text is None:
                    raise TranscriptDecodeError("文件不是有效的 UTF-8 或 GB18030 文本。") from exc
    text = text.replace("\x00", "")
    if not text.strip():
        raise TranscriptDecodeError("文件里没有可导入的文字。")
    return text


SUPPORTED_TRANSCRIPT_SUFFIXES: tuple[str, ...] = (
    ".txt",
    ".md",
    ".docx",
    ".srt",
    ".vtt",
    ".json",
)


def read_transcript_file(path: str | Path, *, max_bytes: int | None = None) -> str:
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix == ".doc":
        raise TranscriptDecodeError("暂不支持旧版二进制 .doc，请另存为 .docx 后导入。")
    if suffix == ".docx":
        from sayink.docx_io import DocxFormatError, MAX_DOCX_UNCOMPRESSED_BYTES, read_docx_text

        cap = min(max_bytes, MAX_DOCX_UNCOMPRESSED_BYTES) if max_bytes is not None else MAX_DOCX_UNCOMPRESSED_BYTES
        try:
            return read_docx_text(target, max_uncompressed_bytes=max(1, cap))
        except DocxFormatError as exc:
            raise TranscriptDecodeError(str(exc)) from exc
    with target.open("rb") as handle:
        data = handle.read() if max_bytes is None else handle.read(max_bytes + 1)
    if max_bytes is not None and len(data) > max_bytes:
        raise TranscriptDecodeError("文件超过可导入的大小，已保留当前输入。请拆开后再导入。")
    return decode_transcript(data)


@dataclass(frozen=True)
class ExportedMeetingSection:
    title: str
    transcript: ImportedTranscript
    started_at_ms: int | None = None
    participants: str = ""
    agenda: str = ""
    notes_user: str = ""
    marks: tuple[tuple[int, str], ...] = ()
    notes_markdown: str = ""


_H2 = re.compile(r"^##\s+(.+?)\s*$")
_EXPORT_META_LINE = re.compile(r"^(?:[-*•]\s*)?(时间|时长|参会人|建议姓名)\s*[：:]\s*(.+?)\s*$")
_EXPORT_WRAPPER_TITLE = re.compile(r"^会议导出[（(]\s*\d+\s*场\s*[）)]$")
_EXPORT_MARK_LINE = re.compile(
    r"^(?:[-*•]\s*)?\[(?P<a>\d{1,3}):(?P<b>\d{2})(?::(?P<c>\d{2}))?\]\s*(?P<note>.*)$"
)
_SAYINK_SUPPLEMENT_HEADINGS = frozenset({"议程", "我的笔记", "标记", "文字稿"})
_SAYINK_KNOWN_H2_HEADINGS = _SAYINK_SUPPLEMENT_HEADINGS | frozenset({
    "概要", "会议结论", "核心结论", "讨论要点", "关键讨论", "决定", "决议",
    "行动项", "待办事项", "待办与决议", "待确认事项", "风险与阻塞", "下次安排", "精整正文",
})


def _parse_export_started_ms(raw_time: str) -> int | None:
    import time as _time

    cleaned = raw_time.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            st = _time.strptime(cleaned, fmt)
            return int(_time.mktime(st) * 1000)
        except (ValueError, OverflowError, OSError):
            continue
    return None


def _parse_transcript_body_only(body_text: str, *, title: str = "", detect_structure: bool = True) -> ImportedTranscript:
    normalized = (body_text or "").strip()
    if not normalized:
        return ImportedTranscript(title, (), "导出记录")
    if not detect_structure:
        _t, turns = _plain_turns(normalized, extract_title=False)
        return ImportedTranscript(title, turns, "纯文本")
    for parser in (_parse_blocks, _parse_timed_dialogue, _parse_dialogue):
        parsed = parser(normalized)
        if parsed is not None:
            return replace(parsed, title=title or parsed.title)
    extracted_title, turns = _plain_turns(normalized, extract_title=not bool(title))
    return ImportedTranscript(title or extracted_title, turns, "纯文本")


_EXPORT_ALERT_PREFIXES = ("> 完整性提醒：", "> 待核对：", "> 建议姓名")


def _split_exported_meeting_blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    h1_indices: list[tuple[int, str]] = []
    in_fence = False
    has_sayink_cue = False
    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m_h1 = _H1.match(stripped)
        if m_h1:
            h1_indices.append((idx, m_h1.group(1).strip()))
            continue
        m_h2 = _H2.match(stripped)
        if (m_h2 and m_h2.group(1).strip() in _SAYINK_KNOWN_H2_HEADINGS) or _EXPORT_META_LINE.match(stripped):
            has_sayink_cue = True
    if not has_sayink_cue:
        return []
    if not h1_indices:
        has_supp = any(
            (m := _H2.match(ln.strip())) is not None and m.group(1).strip() in _SAYINK_SUPPLEMENT_HEADINGS
            for ln in lines
        )
        return [("", lines)] if has_supp else []
    blocks: list[tuple[str, list[str]]] = []
    for pos, (start_idx, heading_title) in enumerate(h1_indices):
        end_idx = h1_indices[pos + 1][0] if pos + 1 < len(h1_indices) else len(lines)
        block_lines = lines[start_idx + 1 : end_idx]
        if _EXPORT_WRAPPER_TITLE.match(heading_title) and not any(ln.strip() for ln in block_lines):
            continue
        blocks.append((heading_title, block_lines))
    return blocks


def _split_block_h2_sections(
    block_lines: list[str],
) -> tuple[int | None, str, list[str], list[str], list[tuple[str, list[str]]]]:
    started_at_ms: int | None = None
    participants = ""
    meta_raw_lines: list[str] = []
    preamble_lines: list[str] = []
    sub_sections: list[tuple[str, list[str]]] = []
    current_h2: str | None = None
    current_buf: list[str] = []
    fence = False
    for raw_ln in block_lines:
        st = raw_ln.strip()
        if st.startswith("```"):
            fence = not fence
        if not fence:
            m2 = _H2.match(st)
            if m2:
                if current_h2 is not None:
                    sub_sections.append((current_h2, list(current_buf)))
                current_h2 = m2.group(1).strip()
                current_buf = []
                continue
        if current_h2 is None:
            m_meta = _EXPORT_META_LINE.match(st)
            if m_meta and not preamble_lines:
                key, val = m_meta.group(1), m_meta.group(2).strip()
                meta_raw_lines.append(raw_ln)
                if key == "时间":
                    started_at_ms = _parse_export_started_ms(val)
                elif key == "参会人":
                    participants = val
                continue
            if st.startswith(_EXPORT_ALERT_PREFIXES):
                continue
            preamble_lines.append(raw_ln)
        else:
            current_buf.append(raw_ln)
    if current_h2 is not None:
        sub_sections.append((current_h2, list(current_buf)))
    return started_at_ms, participants, meta_raw_lines, preamble_lines, sub_sections


def _parse_single_exported_block(
    sec_title: str,
    block_lines: list[str],
    *,
    detect_structure: bool,
) -> ExportedMeetingSection | None:
    started_at_ms, participants, meta_raw_lines, preamble_lines, sub_sections = _split_block_h2_sections(block_lines)
    agenda_parts: list[str] = []
    notes_user_parts: list[str] = []
    marks_list: list[tuple[int, str]] = []
    transcript_raw_parts: list[str] = []
    minutes_chunks: list[str] = []
    preamble_body = "\n".join(preamble_lines).strip()

    has_explicit_transcript_section = any(h == "文字稿" for h, _ in sub_sections)
    for h2_name, body_lines in sub_sections:
        joined = "\n".join(body_lines).strip()
        if h2_name == "议程":
            if joined:
                agenda_parts.append(joined)
        elif h2_name == "我的笔记":
            if joined:
                notes_user_parts.append(joined)
        elif h2_name == "标记":
            for mk_ln in body_lines:
                mm = _EXPORT_MARK_LINE.match(mk_ln.strip())
                if mm:
                    off = _clock_ms(mm.group("a"), mm.group("b"), mm.group("c"), wall_clock=False)
                    if off is not None:
                        marks_list.append((off, (mm.group("note") or "").strip()))
        elif h2_name == "文字稿":
            if joined:
                transcript_raw_parts.append(joined)
        else:
            minutes_chunks.append(f"## {h2_name}\n\n{joined}" if joined else f"## {h2_name}")

    if preamble_body and (sub_sections or meta_raw_lines):
        if has_explicit_transcript_section or any(h in _SAYINK_SUPPLEMENT_HEADINGS for h, _ in sub_sections):
            minutes_chunks.insert(0, preamble_body)
        else:
            transcript_raw_parts.append(preamble_body)

    notes_md = ""
    if minutes_chunks:
        header_bits: list[str] = []
        if sec_title:
            header_bits.append(f"# {sec_title}")
        if meta_raw_lines:
            header_bits.append("\n".join(ln.strip() for ln in meta_raw_lines if ln.strip()))
        notes_md = "\n\n".join([*header_bits, *minutes_chunks]).strip() + "\n"

    tx_source = "\n\n".join(transcript_raw_parts).strip()
    parsed_tx = _parse_transcript_body_only(tx_source, title=sec_title, detect_structure=detect_structure)
    if not (parsed_tx.turns or notes_md or agenda_parts or notes_user_parts or marks_list):
        return None
    return ExportedMeetingSection(
        title=sec_title,
        transcript=parsed_tx,
        started_at_ms=started_at_ms,
        participants=participants,
        agenda="\n\n".join(agenda_parts),
        notes_user="\n\n".join(notes_user_parts),
        marks=tuple(marks_list),
        notes_markdown=notes_md,
    )


def parse_sayink_exported_meetings(
    text: str,
    *,
    detect_structure: bool = True,
) -> list[ExportedMeetingSection]:
    """Parse one or more SayInk-exported Markdown / Word meeting sections without
    mixing ``## 我的笔记`` / ``## 议程`` / ``## 标记`` into the spoken transcript."""
    normalized = (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized or "## " not in normalized:
        return []
    blocks = _split_exported_meeting_blocks(normalized.split("\n"))
    sections: list[ExportedMeetingSection] = []
    for sec_title, block_lines in blocks:
        section = _parse_single_exported_block(sec_title, block_lines, detect_structure=detect_structure)
        if section is not None:
            sections.append(section)
    return sections


def parse_transcript(text: str, *, detect_structure: bool = True) -> ImportedTranscript:
    normalized = (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ImportedTranscript("", (), "纯文本")
    if not detect_structure:
        title, turns = _plain_turns(normalized, extract_title=False)
        return ImportedTranscript(title, turns, "纯文本")
    json_parsed = _parse_json_transcript(normalized)
    if json_parsed is not None:
        return json_parsed
    if normalized.lstrip().upper().startswith("WEBVTT"):
        return _parse_cues(normalized, vtt=True)
    if "-->" in normalized:
        cues = _parse_cues(normalized, vtt=False)
        if cues.turns or (cues.discarded and _LOOSE_CUE_ARROW.search(normalized)):
            return cues
    exported_sections = parse_sayink_exported_meetings(normalized, detect_structure=True)
    if len(exported_sections) == 1 and (
        exported_sections[0].notes_user
        or exported_sections[0].agenda
        or exported_sections[0].marks
        or exported_sections[0].notes_markdown
        or "## 文字稿" in normalized
    ):
        return exported_sections[0].transcript
    if len(exported_sections) >= 2:
        combined_turns: list[ImportedTurn] = []
        for sec in exported_sections:
            combined_turns.extend(sec.transcript.turns)
        if combined_turns:
            return ImportedTranscript(
                exported_sections[0].title,
                tuple(combined_turns),
                f"SayInk 会议导出（{len(exported_sections)} 场）",
            )
    for parser in (_parse_blocks, _parse_timed_dialogue, _parse_dialogue):
        parsed = parser(normalized)
        if parsed is not None:
            return parsed
    title, turns = _plain_turns(normalized, extract_title=True)
    return ImportedTranscript(title, turns, "纯文本")


def assign_speakers(turns: Sequence[ImportedTurn]) -> tuple[list[tuple[int, ImportedTurn]], dict[int, str]]:
    """Numbered labels keep their number. Real names get the next free id.

    The returned map is only the real names. Numbered speakers stay
    「说话人 N」 and are not stored as a display name.
    """
    used: set[int] = set()
    for turn in turns:
        match = _NUMBERED.match(turn.speaker_label.strip())
        if match:
            speaker_id = _speaker_id(match.group(1))
            if speaker_id:
                used.add(speaker_id)
    names: dict[str, int] = {}
    display: dict[int, str] = {}
    next_id = 1
    assigned: list[tuple[int, ImportedTurn]] = []
    for turn in turns:
        label = turn.speaker_label.strip()
        match = _NUMBERED.match(label) if label else None
        if not label:
            speaker_id = 0
        elif match:
            speaker_id = _speaker_id(match.group(1))
        else:
            speaker_id = names.get(label, 0)
            if speaker_id <= 0:
                while next_id in used:
                    next_id += 1
                speaker_id = next_id
                names[label] = speaker_id
                display[speaker_id] = label
                used.add(speaker_id)
                next_id += 1
        assigned.append((speaker_id, turn))
    return assigned, display


def _preview_clock(offset_ms: int | None) -> str:
    if offset_ms is None:
        return ""
    total = max(0, int(offset_ms)) // 1000
    minutes, seconds = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"[{hours:02d}:{minutes:02d}:{seconds:02d}] "
    return f"[{minutes:02d}:{seconds:02d}] "


def describe_import(parsed: ImportedTranscript) -> str:
    lines: list[str] = []
    if not parsed.turns:
        lines.append("没有可导入的字幕。" if parsed.discarded else "还没有可导入的内容")
    else:
        speakers = {turn.speaker_label.strip() for turn in parsed.turns if turn.speaker_label.strip()}
        who = f"{len(speakers)} 位发言人" if speakers else "未区分说话人"
        when = "含时间戳" if parsed.has_timestamps else "无时间戳"
        lines.append(f"{parsed.format_label} · {len(parsed.turns)} 段 · {who} · {when}")
        for turn in parsed.turns[:6]:
            speaker = turn.speaker_label.strip() or "未标发言人"
            body = turn.text.splitlines()[0][:80]
            lines.append(f"{_preview_clock(turn.offset_ms)}{speaker}：{body}")
    if parsed.discarded:
        lines.append(f"有 {parsed.discarded} 条字幕没有导入。")
        if parsed.skipped:
            lines.append("未导入：" + "；".join(parsed.skipped[:2]))
    return "\n".join(lines)


def _clock_ms(
    first: str,
    second: str,
    third: str | None,
    *,
    wall_clock: bool = False,
    hint: str = "",
) -> int | None:
    """Two fields are minutes:seconds unless a calendar date/meridiem marks HH:MM."""
    left, right = int(first), int(second)
    if third is None:
        if wall_clock:
            hours, minutes, seconds = left, right, 0
            if hours > 23 or minutes >= 60:
                return None
        else:
            if left > 999 or right >= 60:
                return None
            hours, minutes = divmod(left, 60)
            seconds = right
    else:
        hours, minutes, seconds = left, right, int(third)
        if hours > 999 or minutes >= 60 or seconds >= 60:
            return None
    if hint:
        if _PM_HINT.search(hint) and 1 <= hours <= 11:
            hours += 12
        elif _AM_MIDNIGHT_HINT.search(hint) and hours == 12:
            hours = 0
    return ((hours * 60 + minutes) * 60 + seconds) * 1000


def _cue_ms(hours: str | None, minutes: str, seconds: str, millis: str) -> int | None:
    # Hours can be padded. Validate the prefix before converting the last
    # three decimal digits so even a very long clock cannot overflow int().
    if hours and any(int(digit) for digit in hours[:-3]):
        return None
    h = int(hours[-3:]) if hours else 0
    m, s = int(minutes), int(seconds)
    ms = int(millis[:3].ljust(3, "0"))
    if m >= 60 or s >= 60:
        return None
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def _clean_speaker(who: str) -> str:
    """Drop a trailing calendar date/meridiem and the parentheses around a clock."""
    cleaned = _TRAILING_DATE.sub("", who).strip().strip("()（）").strip()
    cleaned = _TRAILING_DATE.sub("", cleaned).strip().strip("()（）").strip()
    return cleaned


def _strip_cue_markup(text: str) -> str:
    cleaned = _VTT_INLINE_TIME.sub("", text)
    cleaned = _VTT_INLINE_TAG.sub("", cleaned)
    cleaned = html.unescape(cleaned).replace("\xa0", " ")
    return "\n".join(line.strip() for line in cleaned.split("\n") if line.strip()).strip()


def _plausible_label(who: str, *, limit: int) -> bool:
    label = who.strip()
    if not label or len(label) > limit:
        return False
    if any(mark in label for mark in _SENTENCE_PUNCT):
        return False
    folded = label.casefold()
    if folded in _NOT_NAMES_FOLDED:
        return False
    if "://" in label or label.startswith("//") or "/" in label:
        return False
    if label in _STOP_LABELS or _CLOCK_IN_LABEL.search(label):
        return False
    return True


def _split_speaker(body: str) -> tuple[str, str]:
    text = body.strip()
    voice = _VTT_VOICE.match(text)
    if voice:
        who = _strip_cue_markup(voice.group(1))
        rest_raw = voice.group(2).strip()
        if rest_raw.lower().endswith("</v>"):
            rest_raw = rest_raw[: -len("</v>")].strip()
        rest = _strip_cue_markup(rest_raw)
        if rest:
            return who, rest
    cleaned = _strip_cue_markup(text)
    match = _SPEAKER_PREFIX.match(cleaned)
    if match and (_plausible_label(match.group("who"), limit=16) or _NUMBERED.match(match.group("who").strip())):
        return match.group("who").strip(), match.group("body").strip()
    return "", cleaned


class _LaterClock:
    """Smallest timestamp strictly after one already seen, in logarithmic time."""

    def __init__(self, values: Sequence[int]) -> None:
        self.values = list(values)
        self.n = 1
        while self.n < max(len(self.values), 1):
            self.n *= 2
        self._has = [False] * (self.n * 2)

    def add(self, rank: int) -> None:
        index = rank + self.n
        self._has[index] = True
        index //= 2
        while index:
            self._has[index] = self._has[index * 2] or self._has[index * 2 + 1]
            index //= 2

    def minimum_above(self, rank: int) -> int | None:
        found = self._leftmost(1, 0, self.n, rank + 1)
        if found is None or found >= len(self.values):
            return None
        return found

    def _leftmost(self, node: int, start: int, end: int, target: int) -> int | None:
        if end <= target or not self._has[node]:
            return None
        if end - start == 1:
            return start
        mid = (start + end) // 2
        left = self._leftmost(node * 2, start, mid, target)
        if left is not None:
            return left
        return self._leftmost(node * 2 + 1, mid, end, target)


def _fill_durations(turns: Sequence[ImportedTurn]) -> tuple[ImportedTurn, ...]:
    """Duration runs until the next later clock, including clocks that are not adjacent.

    Equal and reverse-ordered clocks stay O(n log n) instead of scanning every
    later line for every row.
    """
    known = sorted({turn.offset_ms for turn in turns if turn.offset_ms is not None})
    rank = {value: index for index, value in enumerate(known)}
    later = _LaterClock(known)
    nxt: list[int | None] = [None] * len(turns)
    for index in range(len(turns) - 1, -1, -1):
        offset = turns[index].offset_ms
        if offset is None:
            continue
        found = later.minimum_above(rank[offset])
        if found is not None:
            nxt[index] = known[found]
        later.add(rank[offset])
    filled: list[ImportedTurn] = []
    for turn, duration_end in zip(turns, nxt, strict=True):
        if turn.offset_ms is None or turn.duration_ms or duration_end is None:
            filled.append(turn)
            continue
        filled.append(replace(turn, duration_ms=duration_end - turn.offset_ms))
    return tuple(filled)


def _starts_next_cue(lines: Sequence[str], index: int) -> bool:
    cur = lines[index].strip()
    if _CUE_TIME.search(cur) or _LOOSE_CUE_ARROW.search(cur):
        return True
    if cur.isdigit() and index + 1 < len(lines):
        nxt = lines[index + 1].strip()
        if _CUE_TIME.search(nxt) or _LOOSE_CUE_ARROW.search(nxt):
            return True
    return False


def _parse_cues(text: str, *, vtt: bool) -> ImportedTranscript:
    lines = text.split("\n")
    index = 1 if vtt else 0
    turns: list[ImportedTurn] = []
    skipped: list[str] = []
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        if vtt and _VTT_META_BLOCK.match(line):
            index += 1
            while index < len(lines) and lines[index].strip():
                index += 1
            continue
        timing = _CUE_TIME.search(line)
        header_line = line
        if timing is None and index + 1 < len(lines):
            next_line = lines[index + 1].strip()
            nxt = _CUE_TIME.search(next_line)
            if nxt is not None:
                timing = nxt
                header_line = next_line
                index += 1
            elif _LOOSE_CUE_ARROW.search(next_line):
                header_line = next_line
                index += 2
                bad_body: list[str] = []
                while index < len(lines) and lines[index].strip() and not _starts_next_cue(lines, index):
                    bad_body.append(lines[index].strip())
                    index += 1
                skipped.append(("\n".join(bad_body).strip() or header_line).replace("\n", " ")[:80])
                continue
        if timing is None:
            if _LOOSE_CUE_ARROW.search(line):
                index += 1
                bad_body = []
                while index < len(lines) and lines[index].strip() and not _starts_next_cue(lines, index):
                    bad_body.append(lines[index].strip())
                    index += 1
                skipped.append(("\n".join(bad_body).strip() or line).replace("\n", " ")[:80])
                continue
            index += 1
            continue
        start = _cue_ms(timing.group("sh"), timing.group("sm"), timing.group("ss"), timing.group("sms"))
        end = _cue_ms(timing.group("eh"), timing.group("em"), timing.group("es"), timing.group("ems"))
        index += 1
        body: list[str] = []
        while index < len(lines) and lines[index].strip() and not _starts_next_cue(lines, index):
            body.append(lines[index].strip())
            index += 1
        content_block = "\n".join(body).strip()
        if start is None or end is None or not content_block:
            skipped.append((content_block or header_line).replace("\n", " ")[:80])
            continue
        speaker, content = _split_speaker(content_block)
        if not content:
            skipped.append(content_block.replace("\n", " ")[:80])
            continue
        duration = end - start
        turns.append(ImportedTurn(speaker, start, duration if duration > 0 else 1000, content))
    if any(
        turns[i].offset_ms is not None
        and turns[i - 1].offset_ms is not None
        and turns[i].offset_ms < turns[i - 1].offset_ms
        for i in range(1, len(turns))
    ):
        turns.sort(key=lambda t: int(t.offset_ms or 0))
    return ImportedTranscript(
        "", tuple(turns), "WebVTT 字幕" if vtt else "SRT 字幕",
        discarded=len(skipped), skipped=tuple(skipped),
    )


_MAX_CLOCK_SKEW_MS = 600_000  # <= 10 minutes backward drift across multi-client logs


def normalize_wall_clock_turns(turns: Sequence[ImportedTurn]) -> tuple[ImportedTurn, ...]:
    """Rebase absolute time-of-day turns onto a relative 0-based meeting clock,
    handling midnight rollovers (e.g. 23:58 -> 00:03) and minor client clock skew
    without shifting the opening utterance away from 00:00:00."""
    day_wrap_ms = 0
    prev_unwrapped: int | None = None
    unwrapped: list[int | None] = []
    for turn in turns:
        if turn.offset_ms is None:
            unwrapped.append(None)
            continue
        cur = int(turn.offset_ms) + day_wrap_ms
        if prev_unwrapped is not None and cur < prev_unwrapped:
            back_ms = prev_unwrapped - cur
            if back_ms >= 43_200_000:
                days = (back_ms // 86_400_000) + 1
                day_wrap_ms += days * 86_400_000
                cur = int(turn.offset_ms) + day_wrap_ms
            elif back_ms <= _MAX_CLOCK_SKEW_MS:
                cur = prev_unwrapped
        prev_unwrapped = cur
        unwrapped.append(cur)
    known = [val for val in unwrapped if val is not None]
    if not known:
        return tuple(turns)
    base_ms = known[0] if all(val >= known[0] for val in known) else min(known)
    rebased = [
        turn if val is None else ImportedTurn(turn.speaker_label, val - base_ms, 0, turn.text)
        for turn, val in zip(turns, unwrapped, strict=True)
    ]
    return _fill_durations(rebased)


def _match_block_header(raw: str) -> tuple[str, int, bool] | None:
    stripped = raw.strip()
    date_first = _DATE_FIRST_HEADER.match(stripped)
    if date_first is not None:
        who = _clean_speaker(date_first.group("who"))
        if _plausible_label(who, limit=24) or _NUMBERED.match(who):
            hint = f"{date_first.group('date') or ''} {date_first.group('mer') or ''}"
            offset = _clock_ms(
                date_first.group("a"), date_first.group("b"), date_first.group("c"),
                wall_clock=True, hint=hint,
            )
            if offset is not None:
                return who, offset, True
    match = _BLOCK_HEADER.match(stripped)
    if match is None:
        return None
    raw_who = match.group("who")
    ampm = match.group("ampm") or ""
    wall_hint = f"{raw_who} {ampm}".strip()
    has_wall = bool(_HAS_WALL_HINT.search(raw_who) or ampm)
    who = _clean_speaker(raw_who)
    if not _plausible_label(who, limit=24) and not _NUMBERED.match(who):
        return None
    offset = _clock_ms(
        match.group("a"), match.group("b"), match.group("c"),
        wall_clock=has_wall, hint=wall_hint if has_wall else "",
    )
    if offset is None:
        return None
    return who, offset, has_wall


def _parse_blocks(text: str) -> ImportedTranscript | None:
    lines = text.split("\n")
    headers: list[tuple[int, str, int, bool]] = []
    for index, raw in enumerate(lines):
        parsed_header = _match_block_header(raw)
        if parsed_header is None:
            continue
        who, offset, is_wall = parsed_header
        headers.append((index, who, offset, is_wall))
    if len(headers) < 2:
        return None
    turns: list[ImportedTurn] = []
    wall_flags: list[bool] = []
    preamble: list[str] = []
    for position, (index, who, offset, is_wall) in enumerate(headers):
        if position == 0:
            preamble = [lines[i].strip() for i in range(index) if lines[i].strip()]
        end = headers[position + 1][0] if position + 1 < len(headers) else len(lines)
        body = [lines[i].strip() for i in range(index + 1, end) if lines[i].strip()]
        if body:
            turns.append(ImportedTurn(who, offset, 0, "\n".join(body)))
            wall_flags.append(is_wall)
    if len(turns) < 2:
        return None
    title = ""
    if len(preamble) == 1 and len(preamble[0]) <= 40:
        title = preamble[0]
    elif preamble:
        turns.insert(0, ImportedTurn("", None, 0, "\n".join(preamble)))
    all_wall = bool(wall_flags) and all(wall_flags)
    return ImportedTranscript(
        title, _fill_durations(turns), "带时间的发言记录", wall_clock_offsets=all_wall
    )


def _parse_timed_line_with_kind(line: str) -> tuple[ImportedTurn, bool] | None:
    bracket = _BRACKET.match(line)
    if bracket is not None:
        b_date = bracket.group("date") or ""
        b_mer = bracket.group("mer") or ""
        b_ampm = bracket.group("ampm") or ""
        has_wall = bool(b_date or b_mer or b_ampm)
        offset = _clock_ms(
            bracket.group("a"), bracket.group("b"), bracket.group("c"),
            wall_clock=has_wall, hint=f"{b_date} {b_mer} {b_ampm}".strip() if has_wall else "",
        )
        if offset is None:
            return None
        who = _clean_speaker(bracket.group("who") or "")
        body = bracket.group("body").strip()
        if who and not _plausible_label(who, limit=24) and not _NUMBERED.match(who):
            body = line[bracket.start("who"):].strip()
            who = ""
        return ImportedTurn(who, offset, 0, body), has_wall
    date_colon = _DATE_FIRST_COLON.match(line)
    if date_colon is not None:
        who = _clean_speaker(date_colon.group("who"))
        if _plausible_label(who, limit=24) or _NUMBERED.match(who):
            offset = _clock_ms(
                date_colon.group("a"), date_colon.group("b"), date_colon.group("c"),
                wall_clock=True,
                hint=f"{date_colon.group('date') or ''} {date_colon.group('mer') or ''}".strip(),
            )
            if offset is not None:
                return ImportedTurn(who, offset, 0, date_colon.group("body").strip()), True
    timed = _TIMED_COLON.match(line)
    if timed is None:
        return None
    raw_who = timed.group("who")
    ampm = timed.group("ampm") or ""
    has_wall = bool(_HAS_WALL_HINT.search(raw_who) or ampm)
    who = _clean_speaker(raw_who)
    if not _plausible_label(who, limit=24) and not _NUMBERED.match(who):
        return None
    offset = _clock_ms(
        timed.group("a"), timed.group("b"), timed.group("c"),
        wall_clock=has_wall, hint=f"{raw_who} {ampm}".strip() if has_wall else "",
    )
    if offset is None:
        return None
    return ImportedTurn(who, offset, 0, timed.group("body").strip()), has_wall


def _speaker_id(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        speaker_id = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return speaker_id if 0 < speaker_id <= _MAX_SPEAKER_ID else 0


def _json_speaker_lookup(raw_speakers: Any) -> dict[int, str]:
    mapping: dict[int, str] = {}
    if isinstance(raw_speakers, dict):
        for key, val in raw_speakers.items():
            sid = _speaker_id(key)
            if not sid:
                continue
            if isinstance(val, str) and val.strip():
                mapping[sid] = val.strip()
            elif isinstance(val, dict):
                name = str(val.get("display_name") or val.get("name") or val.get("label") or "").strip()
                if name:
                    mapping[sid] = name
    elif isinstance(raw_speakers, list):
        for item in raw_speakers:
            if not isinstance(item, dict):
                continue
            sid = _speaker_id(item.get("speaker_id") or item.get("id"))
            name = str(item.get("display_name") or item.get("name") or item.get("label") or "").strip()
            if sid > 0 and name:
                mapping[sid] = name
    return mapping


def _json_item_text(item: dict[str, Any]) -> str:
    polished = item.get("polished_text")
    if polished == _SUPPRESSED_POLISHED_MARKER:
        return ""
    for key in ("corrected_text", "polished_text", "text", "content", "body", "raw_text"):
        val = item.get(key)
        if isinstance(val, str):
            cleaned = val.replace("\x00", "").replace(_SUPPRESSED_POLISHED_MARKER, "").strip()
            if cleaned:
                return cleaned
    return ""


def _json_item_speaker(item: dict[str, Any], speaker_map: dict[int, str]) -> str:
    for key in ("speaker_label", "speaker_name", "speaker"):
        val = item.get(key)
        if isinstance(val, int) and (sid := _speaker_id(val)):
            return speaker_map.get(sid, f"说话人{sid}")
        if isinstance(val, str) and val.strip():
            raw = val.strip()
            if raw.isdecimal() and (sid := _speaker_id(raw)):
                return speaker_map.get(sid, f"说话人{sid}")
            if raw == "说话人待确认":
                return ""
            return raw[:48]
    raw_sid = item.get("speaker_id")
    if isinstance(raw_sid, str) and not raw_sid.strip().isdecimal():
        return ""
    sid = _speaker_id(raw_sid)
    return speaker_map.get(sid, f"说话人{sid}") if sid else ""


def _json_millis(value: Any, *, scale: int = 1) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        millis = round(value * scale)
    except (OverflowError, ValueError):
        return None
    return millis if -_MAX_TRANSCRIPT_MS <= millis <= _MAX_TRANSCRIPT_MS else None


def _json_safe_text(value: str) -> str:
    # JSON can contain a lone escaped surrogate. Keep its escape visible so
    # the resulting transcript can still be written as UTF-8.
    return re.sub(r"[\ud800-\udfff]", lambda match: ascii(match[0])[1:-1], value)


def _json_session_clock(session_obj: dict[str, Any]) -> int | None:
    for key in ("started_at", "session_created", "created_at", "captured_at"):
        val = _json_millis(session_obj.get(key))
        if val is not None and val > 0:
            return val
    segs = session_obj.get("segments")
    if isinstance(segs, list):
        seg_clocks: list[int] = []
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            cap = _json_millis(seg.get("captured_at"))
            cre = _json_millis(seg.get("created_at"))
            clock = cap if (cap is not None and cap > 0) else (cre if (cre is not None and cre > 0) else None)
            if clock is not None:
                seg_clocks.append(clock)
        if seg_clocks:
            return min(seg_clocks)
    return None


def _sort_json_sessions_chronologically(sessions: list[Any]) -> list[dict[str, Any]]:
    dict_sessions = [entry for entry in sessions if isinstance(entry, dict)]
    if len(dict_sessions) < 2:
        return dict_sessions
    clocks = [_json_session_clock(entry) for entry in dict_sessions]
    if all(clock is not None for clock in clocks):
        return [
            entry
            for _clock, _idx, entry in sorted(
                (int(clock or 0), idx, entry)
                for idx, (clock, entry) in enumerate(zip(clocks, dict_sessions, strict=True))
            )
        ]
    return dict_sessions


def _extract_json_dict_payload(
    payload: dict[str, Any],
) -> tuple[str, dict[int, str], int | None, list[dict[str, Any]]]:
    title = ""
    raw_title = payload.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        title = raw_title.strip()[:80]
    speaker_map = _json_speaker_lookup(payload.get("speakers"))
    root_started_at = _json_millis(payload.get("started_at"))
    if root_started_at is None and isinstance(payload.get("meeting"), dict):
        meeting_meta = payload["meeting"]
        if not title and isinstance(meeting_meta.get("title"), str):
            title = meeting_meta["title"].strip()[:80]
        root_started_at = _json_millis(meeting_meta.get("started_at"))
        if not speaker_map:
            speaker_map = _json_speaker_lookup(meeting_meta.get("speakers"))
    items: list[dict[str, Any]] = []
    if isinstance(payload.get("sessions"), list):
        sessions = payload["sessions"]
        if not title and len(sessions) == 1 and isinstance(sessions[0], dict):
            preview = sessions[0].get("title") or sessions[0].get("preview")
            if isinstance(preview, str) and preview.strip():
                title = preview.strip()[:80]
        for session_obj in _sort_json_sessions_chronologically(sessions):
            segs = session_obj.get("segments")
            if isinstance(segs, list) and segs:
                items.extend(seg for seg in segs if isinstance(seg, dict))
            elif _json_item_text(session_obj):
                items.append(session_obj)
    else:
        for list_key in ("segments", "turns", "utterances", "paragraphs", "items", "messages", "results"):
            candidate = payload.get(list_key)
            if isinstance(candidate, list):
                items = [entry for entry in candidate if isinstance(entry, dict)]
                break
        if not items and _json_item_text(payload):
            items = [payload]
    return title, speaker_map, root_started_at, items


def _extract_json_payload_items(
    payload: Any,
) -> tuple[str, dict[int, str], int | None, list[dict[str, Any]]] | None:
    if isinstance(payload, list):
        dict_entries = [entry for entry in payload if isinstance(entry, dict)]
        if len(dict_entries) >= 2 and all(isinstance(e.get("segments"), list) for e in dict_entries):
            dict_entries = _sort_json_sessions_chronologically(dict_entries)
        items: list[dict[str, Any]] = []
        for entry in dict_entries:
            nested_segs = entry.get("segments")
            if isinstance(nested_segs, list) and nested_segs:
                items.extend(seg for seg in nested_segs if isinstance(seg, dict))
            else:
                items.append(entry)
        return "", {}, None, items
    if isinstance(payload, dict):
        return _extract_json_dict_payload(payload)
    return None


def _compute_json_epoch_base(
    items: list[dict[str, Any]],
    root_started_at: int | None,
) -> tuple[int | None, int]:
    epoch_clocks: list[int] = []
    for item in items:
        if any(k in item for k in ("offset_ms", "start_ms", "start")):
            continue
        cap = _json_millis(item.get("captured_at"))
        cre = _json_millis(item.get("created_at"))
        clock = cap if (cap is not None and cap > 0) else (cre if (cre is not None and cre > 0) else None)
        if clock is not None:
            epoch_clocks.append(clock)
    if not epoch_clocks:
        return None, 0
    earliest = min(epoch_clocks)
    if root_started_at is not None and 0 < root_started_at <= earliest:
        return root_started_at, len(epoch_clocks)
    return earliest, len(epoch_clocks)


def _resolve_json_item_timing(
    item: dict[str, Any],
    *,
    base_epoch: int | None,
    epoch_clock_count: int,
    root_started_at: int | None,
) -> tuple[int | None, int]:
    duration = max(0, _json_millis(item.get("duration_ms")) or 0)
    if "offset_ms" in item and item["offset_ms"] is not None:
        raw_off = _json_millis(item.get("offset_ms"))
        return (raw_off if raw_off is not None and raw_off >= 0 else None), duration
    if "start_ms" in item and item["start_ms"] is not None:
        raw_off = _json_millis(item.get("start_ms"))
        offset = raw_off if raw_off is not None and raw_off >= 0 else None
        end_ms = _json_millis(item.get("end_ms"))
        if not duration and offset is not None and end_ms is not None and end_ms > offset:
            duration = end_ms - offset
        return offset, duration
    if isinstance(item.get("start"), (int, float)) and not isinstance(item.get("start"), bool):
        start_s = item["start"]
        if start_s < 0:
            return None, duration
        offset = _json_millis(start_s, scale=1000)
        end_ms = _json_millis(item.get("end"), scale=1000)
        if not duration and offset is not None and end_ms is not None and end_ms > offset:
            duration = end_ms - offset
        return offset, duration
    if base_epoch is None:
        return None, duration
    cap = _json_millis(item.get("captured_at"))
    if cap is not None and cap < 0:
        return None, duration
    cre = _json_millis(item.get("created_at"))
    clock = cap if (cap is not None and cap > 0) else (cre if (cre is not None and cre > 0) else None)
    if clock is not None and (
        epoch_clock_count >= 2
        or duration > 0
        or (cap is not None and cap > 0)
        or root_started_at is not None
    ):
        return max(0, clock - base_epoch), duration
    return None, duration


def _parse_json_transcript(text: str) -> ImportedTranscript | None:
    stripped = text.strip()
    if len(stripped) < 2:
        return None
    if not (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        return None
    try:
        payload = json.loads(stripped)
    except (ValueError, RecursionError):
        return None

    extracted = _extract_json_payload_items(payload)
    if extracted is None:
        return None
    title, speaker_map, root_started_at, items = extracted
    if not items:
        return None

    base_epoch, epoch_clock_count = _compute_json_epoch_base(items, root_started_at)
    turns: list[ImportedTurn] = []
    for item in items:
        content = _json_item_text(item)
        if not content:
            continue
        speaker = _json_item_speaker(item, speaker_map)
        offset, duration = _resolve_json_item_timing(
            item,
            base_epoch=base_epoch,
            epoch_clock_count=epoch_clock_count,
            root_started_at=root_started_at,
        )
        turns.append(ImportedTurn(_json_safe_text(speaker), offset, duration, _json_safe_text(content)))

    if not turns:
        return None
    stored = _fill_durations(turns) if any(t.offset_ms is not None for t in turns) else tuple(turns)
    return ImportedTranscript(_json_safe_text(title), stored, "JSON 记录")


def _parse_dialogue_line(line: str) -> ImportedTurn | None:
    if "://" in line:
        return None
    found = _DIALOGUE.match(line)
    if found is None:
        return None
    who = found.group("who").strip()
    if not _plausible_label(who, limit=12) and not _NUMBERED.match(who):
        return None
    return ImportedTurn(who, None, 0, found.group("body").strip())


def _parse_timed_dialogue(text: str) -> ImportedTranscript | None:
    return _parse_line_format(text, _parse_timed_line_with_kind, "带时间的对话")


def _parse_dialogue(text: str) -> ImportedTranscript | None:
    def match(line: str) -> tuple[ImportedTurn, bool] | None:
        turn = _parse_dialogue_line(line)
        return (turn, False) if turn is not None else None

    return _parse_line_format(text, match, "对话记录")


def _parse_line_format(
    text: str,
    match: Callable[[str], tuple[ImportedTurn, bool] | None],
    label: str,
) -> ImportedTranscript | None:
    """Use a line format only when it covers at least half of the non-empty lines."""
    nonempty = [(index, line.strip()) for index, line in enumerate(text.split("\n")) if line.strip()]
    if len(nonempty) < 2:
        return None
    matched: dict[int, ImportedTurn] = {}
    wall_flags: list[bool] = []
    for index, line in nonempty:
        result = match(line)
        if result is not None:
            turn, is_wall = result
            matched[index] = turn
            if turn.offset_ms is not None:
                wall_flags.append(is_wall)
    if len(matched) < 2 or len(matched) * 2 < len(nonempty):
        return None
    turns: list[ImportedTurn] = []
    continuation: list[str] = []
    for index, line in nonempty:
        if index in matched:
            if continuation:
                turns[-1] = replace(turns[-1], text="\n".join([turns[-1].text, *continuation]))
                continuation.clear()
            turns.append(matched[index])
        elif turns:
            continuation.append(line)
        else:
            turns.append(ImportedTurn("", None, 0, line))
    if continuation:
        turns[-1] = replace(turns[-1], text="\n".join([turns[-1].text, *continuation]))
    title = ""
    if (
        turns and not turns[0].speaker_label and turns[0].offset_ms is None and len(turns) > 1
        and "\n" not in turns[0].text and len(turns[0].text) <= 40
    ):
        title = turns[0].text
        turns = turns[1:]
    if sum(1 for turn in turns if turn.speaker_label or turn.offset_ms is not None) < 2:
        return None
    stored = _fill_durations(turns) if any(turn.offset_ms is not None for turn in turns) else tuple(turns)
    all_wall = bool(wall_flags) and all(wall_flags)
    return ImportedTranscript(title, stored, label, wall_clock_offsets=all_wall)


def _plain_turns(text: str, *, extract_title: bool) -> tuple[str, tuple[ImportedTurn, ...]]:
    lines = text.split("\n")
    title = ""
    if extract_title:
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            heading = _H1.match(stripped)
            if heading:
                title = heading.group(1).strip()
                lines = lines[:index] + lines[index + 1:]
            break
    # One source line is one segment. Joining lines around a blank line hid
    # the edit action: it only sat after the last line of the paragraph.
    chunks = [line.strip() for line in lines if line.strip()]
    return title, tuple(ImportedTurn("", None, 0, chunk) for chunk in chunks if chunk)
