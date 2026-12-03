"""Bounded chunk planning and reassembly for whole-session history re-polishing.

``PolishWorker`` uses a fixed ``max_tokens=2048`` budget with ``reject_truncated=True``.
Sending an entire multi-minute history session in one request reliably hits the
output ceiling around 1,500–3,000 Chinese characters. Grouping on segment
boundaries (and splitting an individual oversized segment on natural breaks)
keeps each request well inside the budget while preserving per-segment mapping.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sayink.history_store import SegmentRecord

HISTORY_POLISH_CHUNK_CHARS = 1200

_SENTENCE_BREAKS = frozenset("。！？；!?;")
_SOFT_BREAKS = frozenset("，、, ")


@dataclass(frozen=True)
class HistoryPolishChunk:
    """One sequential LLM request unit belonging to a history re-polish job."""

    segments: tuple[SegmentRecord, ...]
    raw_text: str
    split_seq: int | None = None
    joiner: str = ""


def _find_split_point(text: str, limit: int) -> tuple[int, str, int]:
    """Return ``(cut_end, next_joiner, next_start)`` for the prefix ``text[:limit]``."""
    floor = max(1, limit // 2)
    window = text[:limit]

    para = window.rfind("\n\n", floor)
    if para >= floor:
        return para, "\n\n", para + 2

    line = window.rfind("\n", floor)
    if line >= floor:
        return line, "\n", line + 1

    for idx in range(limit - 1, floor - 1, -1):
        ch = text[idx]
        if ch in _SENTENCE_BREAKS:
            return idx + 1, "", idx + 1
        if ch == "." and (idx + 1 >= len(text) or text[idx + 1].isspace()):
            nxt = idx + 1
            while nxt < len(text) and text[nxt] == " ":
                nxt += 1
            return idx + 1, " " if nxt > idx + 1 else "", nxt

    for idx in range(limit - 1, floor - 1, -1):
        ch = text[idx]
        if ch in _SOFT_BREAKS:
            return idx + 1, "", idx + 1

    return limit, "", limit


def split_long_segment_text(
    text: str,
    *,
    max_chars: int = HISTORY_POLISH_CHUNK_CHARS,
) -> list[tuple[str, str]]:
    """Split one oversized segment into ``(joiner_before, piece)`` chunks within ``max_chars``."""
    cleaned = text.strip()
    limit = max(64, int(max_chars))
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [("", cleaned)]

    pieces: list[tuple[str, str]] = []
    remaining = cleaned
    pending_joiner = ""
    while len(remaining) > limit:
        cut_end, next_joiner, next_start = _find_split_point(remaining, limit)
        head = remaining[:cut_end].strip()
        if head:
            pieces.append((pending_joiner, head))
            pending_joiner = next_joiner
        remaining = remaining[next_start:].lstrip(" \t")
        if not remaining:
            break
    tail = remaining.strip()
    if tail:
        pieces.append((pending_joiner, tail))
    return pieces


def plan_history_polish_chunks(
    segments: Sequence[SegmentRecord],
    *,
    max_chars: int = HISTORY_POLISH_CHUNK_CHARS,
) -> list[HistoryPolishChunk]:
    """Group ordered session segments into bounded sequential polish requests."""
    limit = max(64, int(max_chars))
    chunks: list[HistoryPolishChunk] = []
    buf_segs: list[SegmentRecord] = []
    buf_texts: list[str] = []
    buf_len = 0

    def flush() -> None:
        nonlocal buf_len
        if buf_segs:
            chunks.append(HistoryPolishChunk(segments=tuple(buf_segs), raw_text="\n\n".join(buf_texts)))
            buf_segs.clear()
            buf_texts.clear()
            buf_len = 0

    for seg in segments:
        raw = (seg.raw_text or "").strip()
        if not raw:
            continue
        if len(raw) > limit:
            flush()
            for joiner, piece in split_long_segment_text(raw, max_chars=limit):
                chunks.append(
                    HistoryPolishChunk(
                        segments=(seg,),
                        raw_text=piece,
                        split_seq=seg.seq,
                        joiner=joiner,
                    )
                )
            continue
        added = len(raw) if not buf_segs else len(raw) + 2
        if buf_segs and buf_len + added > limit:
            flush()
            added = len(raw)
        buf_segs.append(seg)
        buf_texts.append(raw)
        buf_len += added

    flush()
    return chunks


def assemble_polished_segments(
    chunks: Sequence[HistoryPolishChunk],
    replies: Sequence[str],
    map_fn: Callable[[list[SegmentRecord], str], dict[int, str] | None],
) -> dict[int, str] | None:
    """Combine verified chunk replies back into a ``{seq: polished_text}`` update map."""
    if len(chunks) != len(replies):
        return None
    mapping: dict[int, str] = {}
    split_parts: dict[int, list[tuple[str, str]]] = {}

    for chunk, reply in zip(chunks, replies, strict=True):
        cleaned = (reply or "").strip()
        if not cleaned:
            return None
        if chunk.split_seq is not None:
            split_parts.setdefault(chunk.split_seq, []).append((chunk.joiner, cleaned))
            continue
        mapped = map_fn(list(chunk.segments), cleaned)
        if mapped is None:
            return None
        mapping.update(mapped)

    for seq, parts in split_parts.items():
        combined: list[str] = []
        for idx, (joiner, piece) in enumerate(parts):
            if idx and joiner:
                combined.append(joiner)
            combined.append(piece)
        mapping[seq] = "".join(combined)

    return mapping
