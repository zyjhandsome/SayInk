"""Verified, single-step split of a completed meeting turn.

Sequence IDs are stable references used in citations and edits. The new row gets
a fresh ID even when it is displayed between two old rows.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace
from difflib import SequenceMatcher

from sayink.history_store import SegmentRecord, row_to_segment


@dataclass(frozen=True)
class TurnSplit:
    original: SegmentRecord
    left: SegmentRecord
    right: SegmentRecord


def _partition(value: str, visible: str, cut: int) -> tuple[str, str]:
    """Map a visible boundary to the original text, preserving every source character."""
    if not value or value == visible:
        return value[:cut], value[cut:]
    # Prefer a matching run around the cursor to a proportional estimate.
    position = round(len(value) * cut / len(visible))
    for block in SequenceMatcher(None, visible, value).get_matching_blocks():
        if block.size and block.a <= cut <= block.a + block.size:
            position = block.b + cut - block.a
            break
    return value[:position], value[position:]


def prepare_split(
    original: SegmentRecord, cut: int, speakers: tuple[int, int], new_seq: int,
) -> TurnSplit | None:
    visible = (original.corrected_text or original.polished_text or original.raw_text).strip()
    if not 0 < cut < len(visible) or not visible[:cut].strip() or not visible[cut:].strip():
        return None
    raw = _partition(original.raw_text, visible, cut)
    polished = _partition(original.polished_text, visible, cut)
    duration = max(0, original.duration_ms)
    boundary = round(duration * cut / len(visible))
    if duration >= 2:
        boundary = min(duration - 1, max(1, boundary))
    start = original.captured_at or max(1, original.created_at - duration)

    def part(index: int, seq: int, text: str, offset: int, length: int) -> SegmentRecord:
        sid = speakers[index]
        base = (polished[index] or raw[index]).strip()
        return replace(
            original, seq=seq, raw_text=raw[index], polished_text=polished[index],
            corrected_text=text.strip() if base != text.strip() else "",
            speaker_id=sid, speaker_locked=sid > 0, speaker_review="" if sid else "unlearnable",
            captured_at=start + offset if start > 0 else start, duration_ms=length,
        )

    return TurnSplit(
        original, part(0, original.seq, visible[:cut], 0, boundary),
        part(1, new_seq, visible[cut:], boundary, duration - boundary),
    )


# SegmentRecord fields correspond to history columns. Keep the read order
# explicit so schema additions cannot accidentally change the row decoder.
_COLUMNS = ("session_id,seq,created_at,raw_text,polished_text,source,duration_ms,target_app,trigger_mode,"
            "model,speaker_id,speaker_route,captured_at,corrected_text,speaker_locked,speaker_review,recording_key")
_EDITABLE = ("raw_text", "polished_text", "corrected_text", "captured_at", "duration_ms",
             "speaker_id", "speaker_locked", "speaker_review")


def apply_split(conn, split: TurnSplit, *, undo: bool = False) -> bool:
    """Validate both rows in the writer transaction before making any change."""
    original, left, right = split.original, split.left, split.right
    mid = original.session_id
    if not conn.execute(
        "SELECT 1 FROM meetings WHERE id=? AND status IN ('ended','interrupted')", (mid,),
    ).fetchone():
        return False
    rows = conn.execute(
        f"SELECT {_COLUMNS}, COALESCE(display_order,seq) FROM history "
        "WHERE session_id=? AND trigger_mode='meeting' AND seq IN (?,?)",
        (mid, left.seq, right.seq),
    ).fetchall()
    expected = {left.seq: left, right.seq: right} if undo else {original.seq: original}
    if len(rows) != len(expected) or any(row_to_segment(row) != expected.get(row[1]) for row in rows):
        return False
    target = original if undo else left
    setters = ", ".join(f"{name}=?" for name in _EDITABLE)
    conn.execute(
        f"UPDATE history SET {setters} WHERE session_id=? AND trigger_mode='meeting' AND seq=?",
        (*(getattr(target, name) for name in _EDITABLE), mid, original.seq),
    )
    if undo:
        conn.execute("DELETE FROM history WHERE session_id=? AND trigger_mode='meeting' AND seq=?", (mid, right.seq))
    else:
        order = rows[0][-1]
        conn.execute(
            "UPDATE history SET display_order=COALESCE(display_order,seq)+1 "
            "WHERE session_id=? AND trigger_mode='meeting' AND COALESCE(display_order,seq)>?", (mid, order),
        )
        names = [field.name for field in fields(SegmentRecord)]
        conn.execute(
            f"INSERT INTO history ({','.join(names)},display_order) VALUES ({','.join('?' for _ in names)},?)",
            (*(getattr(right, name) for name in names), order + 1),
        )
    conn.execute("UPDATE meeting_notes SET transcript_changed=1 WHERE meeting_id=? AND markdown!=''", (mid,))
    conn.execute("UPDATE meeting_note_versions SET transcript_changed=1 WHERE meeting_id=?", (mid,))
    return True
