"""Meeting records: metadata, marks, speakers and generated minutes.

Everything lives in the same ``history.db`` as dictation history and goes
through :class:`sayink.history_store.HistoryStore`'s single writer thread
(``enqueue_write``) so there is exactly one writer for the file. The
transcript itself is ordinary ``history`` rows with ``session_id`` equal to
the meeting id and ``trigger_mode = 'meeting'``.

Design: docs/meeting-notes-design.md §5.2.
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable

import sayink.audio_recovery as _audio_recovery_mod
from sayink.audio_recovery import (
    _invalidate_pending_bytes_cache,
    delete_session_recovery_files,
    remove_journal_tree,
)
from sayink.history_store import MEETING_TRIGGER_MODE, HistoryStore, SegmentRecord, escape_like, row_to_segment
from sayink.media_import import MEDIA_SOURCE
from sayink.minutes_prompts import speaker_label
from sayink.minutes_render import replace_names_in_markdown
from sayink.meeting_split import TurnSplit, apply_split
from sayink.transcript_import import (
    IMPORT_SOURCE,
    ImportedTranscript,
    assign_speakers,
    normalize_wall_clock_turns,
)

logger = logging.getLogger(__name__)

MEETING_WRITE_FAILED_NOTICE = "会议记录保存失败，相关内容可能未写入本机数据库。"
# Generation checkpoints kept per meeting, by most recently used configuration.
_CHECKPOINT_FINGERPRINTS_KEPT = 3

STATUS_LIVE = "live"
STATUS_ENDED = "ended"
STATUS_DELETED = "deleted"
# ``MeetingRecord.vad`` names how segments were cut. Dictation sessions promoted from
# history were cut by the dictation flow and never had speaker clustering.
PROMOTED_DICTATION_VAD = "dictation"


def is_promoted_dictation(record: object) -> bool:
    return str(getattr(record, "vad", "") or "") == PROMOTED_DICTATION_VAD
# A meeting still marked live after a restart: the app crashed mid-meeting.
STATUS_INTERRUPTED = "interrupted"

# Minutes queue: user requests run before automatic end-of-meeting jobs.
QUEUE_PRIORITY_AUTO = 0
QUEUE_PRIORITY_USER = 1
QUEUE_PENDING = "pending"
# Needs the user (key, quota, unconfirmed host…); never retried on its own.
QUEUE_FAILED = "failed"

SORT_RECENT = "recent"
SORT_STARTED_AT = "started_at"


def now_ms() -> int:
    return int(time.time() * 1000)


def _format_local_ms(fmt: str, ts_ms: int, fallback: str = "01-01 00:00") -> str:
    try:
        return time.strftime(fmt, time.localtime(float(ts_ms) / 1000.0))
    except (OSError, OverflowError, ValueError):
        return fallback


_MD_HEADER_TIME_RE = re.compile(r"^-\s*时间[：:]")


def _patch_markdown_started_at(markdown: str, started_at_ms: int) -> str:
    if not markdown:
        return markdown
    stamp = _format_local_ms("%Y-%m-%d %H:%M", started_at_ms, fallback="1970-01-01 00:00")
    lines = markdown.splitlines(keepends=True)
    changed = False
    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if stripped.startswith("## "):
            break
        if _MD_HEADER_TIME_RE.match(stripped):
            ending = "\r\n" if raw_line.endswith("\r\n") else ("\n" if raw_line.endswith("\n") else "")
            updated = f"- 时间：{stamp}{ending}"
            if updated != raw_line:
                lines[idx] = updated
                changed = True
    return "".join(lines) if changed else markdown


@dataclass(frozen=True)
class MeetingRecord:
    id: str
    title: str = ""
    participants: str = ""
    agenda: str = ""
    notes_user: str = ""
    source: str = ""
    model_id: str = ""
    vad: str = ""
    glossary: list[dict[str, Any]] = field(default_factory=list)
    started_at: int = 0
    ended_at: int | None = None
    status: str = STATUS_LIVE
    deleted_at: int | None = None
    audio_path: str = ""
    created_at: int = 0
    capture_notice: str = ""
    local_only: bool = False

    @property
    def integrity_notice(self) -> str:
        if self.capture_notice:
            return self.capture_notice
        if self.status == STATUS_INTERRUPTED:
            return "记录已中断，末尾内容可能不完整，请核对原音频或会议记录。"
        return ""

    @property
    def duration_ms(self) -> int:
        if self.ended_at is None:
            return 0
        return max(0, int(self.ended_at) - int(self.started_at))

    @property
    def display_title(self) -> str:
        if self.title.strip():
            return self.title.strip()
        # strftime formats stay ASCII: Windows encodes them with the ANSI code page.
        return _format_local_ms("%m-%d %H:%M", self.started_at) + " 会议"


@dataclass(frozen=True)
class MergeScope:
    meeting_id: str
    status: str
    version: bytes
    source: int
    target: int
    members: tuple[tuple[int, int, int, str], ...]
    names: tuple[tuple[int, str, str, int], ...]

    @classmethod
    def read(cls, conn, meeting_id: str, source: int, target: int) -> "MergeScope":
        members = conn.execute(
            "SELECT seq, speaker_id, speaker_locked, speaker_review FROM history "
            "WHERE session_id = ? AND trigger_mode = 'meeting' AND speaker_id IN (?, ?) ORDER BY seq",
            (meeting_id, source, target),
        )
        names = conn.execute(
            "SELECT speaker_id, display_name, suggested_name, name_locked FROM meeting_speakers "
            "WHERE meeting_id = ? AND speaker_id IN (?, ?) ORDER BY speaker_id",
            (meeting_id, source, target),
        )
        status = conn.execute("SELECT status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        state = status[0] if status else ""
        version = _merge_version(conn, meeting_id) if state != STATUS_LIVE else b""
        return cls(meeting_id, state, version, source, target, tuple(map(tuple, members)), tuple(map(tuple, names)))


def _merge_version(conn: sqlite3.Connection, mid: str) -> bytes:
    """Fingerprint all inputs that undo could overwrite, including edits to individual turns."""
    digest = hashlib.sha256()
    for query in (
        "SELECT status FROM meetings WHERE id = ?",
        "SELECT * FROM history WHERE session_id = ? AND trigger_mode = 'meeting' ORDER BY seq",
        "SELECT * FROM meeting_speakers WHERE meeting_id = ? ORDER BY speaker_id",
        "SELECT * FROM meeting_notes WHERE meeting_id = ?",
    ):
        for row in conn.execute(query, (mid,)):
            digest.update(repr(tuple(row)).encode("utf-8"))
    return digest.digest()


@dataclass(frozen=True)
class MergeUndo:
    scope: MergeScope
    speakers: tuple[tuple, ...]
    notes: tuple
    after: bytes = b""

    @classmethod
    def capture(cls, conn: sqlite3.Connection, scope: MergeScope) -> "MergeUndo":
        speakers = conn.execute(
            "SELECT speaker_id, display_name, suggested_name, name_locked FROM meeting_speakers WHERE meeting_id = ?",
            (scope.meeting_id,),
        )
        notes = conn.execute(
            "SELECT json_payload, markdown, user_markdown, transcript_changed, previous_transcript_changed, "
            "user_transcript_changed FROM meeting_notes WHERE meeting_id = ?", (scope.meeting_id,),
        ).fetchone()
        return cls(scope, tuple(map(tuple, speakers)), tuple(notes or ()))

    def restore(self, conn: sqlite3.Connection) -> bool:
        mid = self.scope.meeting_id
        if not self.after or _merge_version(conn, mid) != self.after:
            return False
        conn.executemany(
            "UPDATE history SET speaker_id = ?, speaker_locked = ? "
            "WHERE session_id = ? AND trigger_mode = 'meeting' AND seq = ?",
            [(sid, locked, mid, seq) for seq, sid, locked, _ in self.scope.members if sid == self.scope.source],
        )
        # Auto naming can change other suggestions too. The version guard covers the entire set.
        conn.execute("DELETE FROM meeting_speakers WHERE meeting_id = ?", (mid,))
        conn.executemany(
            "INSERT INTO meeting_speakers (meeting_id, speaker_id, display_name, suggested_name, name_locked) "
            "VALUES (?, ?, ?, ?, ?)", [(mid, *row) for row in self.speakers],
        )
        if self.notes:
            conn.execute(
                "UPDATE meeting_notes SET json_payload = ?, markdown = ?, user_markdown = ?, transcript_changed = ?, "
                "previous_transcript_changed = ?, user_transcript_changed = ? WHERE meeting_id = ?",
                (*self.notes, mid),
            )
        if _merge_version(conn, mid) != self.scope.version:
            raise RuntimeError("撤销合并后的数据核对失败")
        return True


@dataclass(frozen=True)
class MeetingMark:
    id: int
    meeting_id: str
    offset_ms: int
    note: str = ""


@dataclass(frozen=True)
class MeetingSpeaker:
    meeting_id: str
    speaker_id: int
    display_name: str = ""
    suggested_name: str = ""
    name_locked: bool = False

    @property
    def label(self) -> str:
        return self.display_name or (self.suggested_name if not self.name_locked else "") or f"说话人{self.speaker_id}"


@dataclass(frozen=True)
class MeetingNotes:
    meeting_id: str
    template_id: str = ""
    model: str = ""
    json_payload: str = ""
    markdown: str = ""
    previous_markdown: str = ""
    user_edited: bool = False
    generated_at: int = 0
    duration_ms: int = 0
    chunked: bool = False
    transcript_changed: bool = False
    previous_transcript_changed: bool = False
    previous_metadata: str = ""
    user_markdown: str = ""
    user_metadata: str = ""
    user_transcript_changed: bool = False

    def payload(self) -> dict[str, Any]:
        if not self.json_payload:
            return {}
        try:
            data = json.loads(self.json_payload)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class NoteVersionRecord:
    id: int
    meeting_id: str
    artifact_kind: str = "minutes"
    template_id: str = ""
    model: str = ""
    json_payload: str = ""
    markdown: str = ""
    user_edited: bool = False
    generated_at: int = 0
    duration_ms: int = 0
    chunked: bool = False
    transcript_changed: bool = False


def note_artifact_kind(template_id: str, json_payload: str = "", custom_templates: list[dict[str, Any]] | None = None) -> str:
    tid = str(template_id or "").strip()
    if tid == "refine":
        return "refine"
    if custom_templates:
        for item in custom_templates:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == tid:
                if str(item.get("mode") or item.get("kind") or "").strip() == "refine" or bool(item.get("is_refinement")):
                    return "refine"
    if json_payload:
        try:
            data = json.loads(json_payload)
            if isinstance(data, dict) and data.get("kind") == "refine":
                return "refine"
        except (ValueError, TypeError):
            pass
    return "minutes"


_MAX_NOTE_VERSIONS_PER_MEETING = 30


def _record_note_version_row(
    conn: sqlite3.Connection,
    meeting_id: str,
    *,
    template_id: str,
    model: str,
    json_payload: str,
    markdown: str,
    user_edited: bool,
    generated_at: int,
    duration_ms: int,
    chunked: bool,
    transcript_changed: bool = False,
    in_place: bool = False,
) -> None:
    if not (markdown or "").strip():
        return
    kind = note_artifact_kind(template_id, json_payload)
    if in_place:
        existing = conn.execute(
            "SELECT id FROM meeting_note_versions "
            "WHERE meeting_id = ? AND template_id = ? AND generated_at = ? "
            "ORDER BY id DESC LIMIT 1",
            (meeting_id, template_id, int(generated_at)),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE meeting_note_versions SET artifact_kind = ?, model = ?, json_payload = ?, "
                "markdown = ?, user_edited = ?, duration_ms = ?, chunked = ? WHERE id = ?",
                (
                    kind,
                    model,
                    json_payload,
                    markdown,
                    1 if user_edited else 0,
                    int(duration_ms),
                    1 if chunked else 0,
                    int(existing[0]),
                ),
            )
            return
    latest_same = conn.execute(
        "SELECT id, markdown, template_id, user_edited FROM meeting_note_versions "
        "WHERE meeting_id = ? ORDER BY id DESC LIMIT 1",
        (meeting_id,),
    ).fetchone()
    if (
        latest_same is not None
        and str(latest_same[1] or "") == markdown
        and str(latest_same[2] or "") == template_id
        and bool(latest_same[3]) == bool(user_edited)
    ):
        return
    conn.execute(
        """
        INSERT INTO meeting_note_versions (
          meeting_id, artifact_kind, template_id, model, json_payload, markdown,
          user_edited, generated_at, duration_ms, chunked, transcript_changed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            meeting_id,
            kind,
            template_id,
            model,
            json_payload,
            markdown,
            1 if user_edited else 0,
            int(generated_at),
            int(duration_ms),
            1 if chunked else 0,
            1 if transcript_changed else 0,
        ),
    )
    conn.execute(
        """
        DELETE FROM meeting_note_versions
        WHERE meeting_id = ?
          AND id NOT IN (
            SELECT id FROM meeting_note_versions
            WHERE meeting_id = ?
            ORDER BY id DESC
            LIMIT ?
          )
        """,
        (meeting_id, meeting_id, _MAX_NOTE_VERSIONS_PER_MEETING),
    )


@dataclass(frozen=True)
class QueuedGeneration:
    meeting_id: str
    template_id: str = ""
    priority: int = QUEUE_PRIORITY_AUTO
    enqueued_at: int = 0
    attempts: int = 0
    not_before: int = 0
    state: str = QUEUE_PENDING
    last_error: str = ""
    # None: queued before the flag existed, follow the saved notes preference.
    include_notes: bool | None = None
    target_origin: str = ""

    @property
    def automatic(self) -> bool:
        return self.priority == QUEUE_PRIORITY_AUTO

    @property
    def failed(self) -> bool:
        return self.state == QUEUE_FAILED


_QUEUE_COLUMNS = (
    "meeting_id, template_id, priority, enqueued_at, attempts, not_before, state, last_error, include_notes, target_origin"
)


def _row_to_queued(r: tuple) -> QueuedGeneration:
    include = r[8] if len(r) > 8 else None
    target_origin = str(r[9] or "") if len(r) > 9 else ""
    return QueuedGeneration(
        meeting_id=r[0], template_id=r[1] or "", priority=int(r[2] or 0), enqueued_at=int(r[3] or 0),
        attempts=int(r[4] or 0), not_before=int(r[5] or 0), state=r[6] or QUEUE_PENDING, last_error=r[7] or "",
        include_notes=None if include is None else bool(int(include)),
        target_origin=target_origin,
    )


_MEETING_COLUMNS = (
    "id, title, participants, agenda, notes_user, source, model_id, vad, glossary, "
    "started_at, ended_at, status, deleted_at, audio_path, created_at"
)

_NOTE_METADATA_COLUMNS = ("template_id", "model", "json_payload", "generated_at", "duration_ms", "chunked", "user_edited")
_OWNED_AUDIO_SUFFIXES = frozenset({
    ".wav", ".f32", ".pcm", ".raw", ".ogg", ".opus", ".m4a", ".mp3", ".flac", ".aac", ".webm", ".tmp",
})
_CACHE_DIR_NAMES = frozenset({
    "audio-recovery",
    "meeting-audio",
    "meeting_audio",
    "recordings",
    "audio_cache",
    "sayink_audio_cache",
    "cache",
})
_JOURNAL_FILE_NAMES = frozenset({"audio.f32", "microphone.f32", "system.f32", "session.json"})


def _is_dedicated_journal_dir(directory: Path, allowed_roots: list[Path]) -> bool:
    try:
        if not directory.is_dir() or directory.is_symlink():
            return False
        if directory.name.lower() in _CACHE_DIR_NAMES:
            return False
        resolved = directory.resolve()
        if resolved in allowed_roots:
            return False
        entries = list(directory.iterdir())
        if not entries:
            return False
        if any(entry.is_symlink() for entry in entries):
            return False
        names = {entry.name.lower() for entry in entries}
        return bool(names & _JOURNAL_FILE_NAMES) and names.issubset(_JOURNAL_FILE_NAMES)
    except OSError:
        return False


def _allowed_cleanup_roots(db_root: Path, temp_root: Path) -> list[Path]:
    allowed_roots: list[Path] = [db_root]
    for extra in (Path.home() / ".sayink", temp_root / "SayInk", temp_root / "sayink"):
        try:
            allowed_roots.append(extra.resolve())
        except OSError:
            continue
    return allowed_roots


def _delete_recovery_sessions_batch(session_ids: Iterable[str], *, base_dir: Path) -> int:
    ids = [str(s).strip() for s in session_ids if str(s or "").strip()]
    if not ids:
        return 0
    batch_fn = getattr(_audio_recovery_mod, "delete_sessions_recovery_files", None)
    if callable(batch_fn):
        return int(batch_fn(ids, base_dir=base_dir) or 0)
    removed = 0
    for sid in dict.fromkeys(ids):
        removed += int(delete_session_recovery_files(sid, base_dir=base_dir) or 0)
    return removed


def _session_json_matches_any_meeting(meta_file: Path, meeting_ids: set[str]) -> bool:
    if not meeting_ids or not meta_file.is_file() or meta_file.is_symlink():
        return False
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    return any(
        str(meta.get(k) or "").strip() in meeting_ids
        for k in ("session_id", "meeting_id", "history_id", "id")
    )


def _session_json_matches_meeting(meta_file: Path, meeting_id: str) -> bool:
    return _session_json_matches_any_meeting(meta_file, {meeting_id} if meeting_id else set())


def _cleanup_recovery_journals_batch(
    recovery_root: Path,
    meeting_ids: set[str],
    raw_paths: Iterable[str],
) -> set[str]:
    journal_names: set[str] = set()
    clean_ids = {str(m).strip() for m in meeting_ids if str(m or "").strip()}
    if not clean_ids and not raw_paths:
        return journal_names
    try:
        if not recovery_root.is_dir() or recovery_root.is_symlink():
            return journal_names
        rec_resolved = recovery_root.resolve()
        for raw in raw_paths:
            if not raw:
                continue
            try:
                cand_resolved = Path(raw).resolve()
                if cand_resolved != rec_resolved and cand_resolved.is_relative_to(rec_resolved):
                    rel_parts = cand_resolved.relative_to(rec_resolved).parts
                    if rel_parts and len(rel_parts[0]) == 32:
                        journal_names.add(rel_parts[0])
            except OSError:
                pass
        lower_ids = {m.lower() for m in clean_ids}
        for child in list(recovery_root.iterdir()):
            if not child.is_dir() or child.is_symlink() or len(child.name) != 32:
                continue
            if (
                child.name in journal_names
                or child.name.lower() in lower_ids
                or _session_json_matches_any_meeting(child / "session.json", clean_ids)
            ):
                journal_names.add(child.name)
        _delete_recovery_sessions_batch(journal_names | clean_ids, base_dir=recovery_root)
    except OSError:
        pass
    return journal_names


def _cleanup_recovery_journals(recovery_root: Path, meeting_id: str, raw: str) -> set[str]:
    return _cleanup_recovery_journals_batch(
        recovery_root,
        {meeting_id} if meeting_id else set(),
        (raw,) if raw else (),
    )


def _remove_owned_audio_candidate(
    raw: str,
    *,
    db_resolved: Path,
    db_root: Path,
    allowed_roots: list[Path],
    journal_names: set[str],
) -> None:
    try:
        candidate = Path(raw)
        if candidate.is_symlink():
            return
        resolved = candidate.resolve()
        in_allowed = any(
            resolved != root and resolved.is_relative_to(root)
            for root in allowed_roots
        )
        if not in_allowed or resolved == db_resolved:
            return
        if candidate.is_file() and candidate.suffix.lower() in _OWNED_AUDIO_SUFFIXES:
            if (
                candidate.name.lower() == "audio.f32"
                and candidate.parent != db_root
                and _is_dedicated_journal_dir(candidate.parent, allowed_roots)
            ):
                journal_names.add(candidate.parent.name)
                quota_root = candidate.parent.parent
                remove_journal_tree(candidate.parent)
                _invalidate_pending_bytes_cache(quota_root)
                return
            if candidate.stem and candidate.stem.lower() not in _JOURNAL_FILE_NAMES:
                journal_names.add(candidate.stem)
            if candidate.parent != db_root and candidate.parent.name.lower() not in _CACHE_DIR_NAMES:
                journal_names.add(candidate.parent.name)
            candidate.unlink(missing_ok=True)
            if candidate.suffix.lower() == ".f32":
                _invalidate_pending_bytes_cache(candidate.parent)
        elif candidate.is_dir() and _is_dedicated_journal_dir(candidate, allowed_roots):
            journal_names.add(candidate.name)
            quota_root = candidate.parent
            remove_journal_tree(candidate)
            _invalidate_pending_bytes_cache(quota_root)
    except OSError:
        pass


def _cleanup_playback_wavs(temp_root: Path, journal_names: set[str]) -> None:
    if not journal_names:
        return
    playback_dir = temp_root / "sayink-playback"
    try:
        if not playback_dir.is_dir() or playback_dir.is_symlink():
            return
        for jname in journal_names:
            if not jname:
                continue
            for wav_file in list(playback_dir.glob(f"{glob.escape(jname)}-*.wav")):
                if wav_file.is_file() and not wav_file.is_symlink():
                    wav_file.unlink(missing_ok=True)
    except OSError:
        pass


_QUARANTINE_SUFFIX = ".sayink-deleting"


def _quarantine_path(path: Path) -> Path:
    return path.with_name(path.name + _QUARANTINE_SUFFIX)


def _path_still_has_owned_audio(raw: str) -> bool:
    if not raw:
        return False
    path = Path(raw)
    try:
        if path.is_symlink():
            return False
        candidate = path if path.exists() else _quarantine_path(path)
        if candidate.is_symlink() or not candidate.exists():
            return False
        if candidate.is_file():
            return path.suffix.lower() in _OWNED_AUDIO_SUFFIXES or candidate.suffix.lower() in _OWNED_AUDIO_SUFFIXES
        if candidate.is_dir():
            return any(
                child.is_file() and not child.is_symlink() and child.suffix.lower() in _OWNED_AUDIO_SUFFIXES
                for child in candidate.rglob("*")
            )
    except OSError:
        return True
    return False


def _owned_meeting_audio_remaining(db_path: Path, audio_rows: Iterable[tuple[str, str, str]]) -> bool:
    rows = list(audio_rows)
    meeting_ids = {meeting_id for meeting_id, _source, _path in rows if meeting_id}
    for _meeting_id, source, audio_path in rows:
        if source in (MEDIA_SOURCE, IMPORT_SOURCE):
            continue
        if _path_still_has_owned_audio(str(audio_path or "")):
            return True
    try:
        recovery_root = db_path.resolve().parent / "audio-recovery"
        if not recovery_root.is_dir() or recovery_root.is_symlink():
            return False
        for child in recovery_root.iterdir():
            if not child.is_dir() or child.is_symlink():
                continue
            journal_name = child.name[: -len(_QUARANTINE_SUFFIX)] if child.name.endswith(_QUARANTINE_SUFFIX) else child.name
            if len(journal_name) != 32:
                continue
            if journal_name in meeting_ids or journal_name.lower() in {item.lower() for item in meeting_ids}:
                if _path_still_has_owned_audio(str(child)):
                    return True
            if _session_json_matches_any_meeting(child / "session.json", meeting_ids) and _path_still_has_owned_audio(str(child)):
                return True
    except OSError:
        return True
    return False


def _cleanup_owned_meetings_audio(db_path: Path, audio_rows: Iterable[tuple[str, str, str]]) -> bool:
    """Remove SayInk-owned cached audio. False when any owned recording file remains.

    External user media/transcript files and symlinks are never touched.
    """
    rows = list(audio_rows)
    if not rows:
        return True
    try:
        db_resolved = db_path.resolve()
        db_root = db_resolved.parent
    except OSError:
        return False

    temp_root = Path(tempfile.gettempdir())
    allowed_roots = _allowed_cleanup_roots(db_root, temp_root)
    meeting_ids: set[str] = set()
    owned_raws: list[str] = []
    for meeting_id, source, audio_path in rows:
        if meeting_id:
            meeting_ids.add(meeting_id)
        # Media import records the user's original path even when it is inside
        # the app directory or a folder named "cache".
        raw = (audio_path or "").strip() if source not in (MEDIA_SOURCE, IMPORT_SOURCE) else ""
        if raw:
            owned_raws.append(raw)
    journal_names = _cleanup_recovery_journals_batch(db_root / "audio-recovery", meeting_ids, owned_raws)
    for raw in owned_raws:
        _remove_owned_audio_candidate(
            raw,
            db_resolved=db_resolved,
            db_root=db_root,
            allowed_roots=allowed_roots,
            journal_names=journal_names,
        )
    _cleanup_playback_wavs(temp_root, journal_names)
    return not _owned_meeting_audio_remaining(db_path, rows)


def _cleanup_owned_meeting_audio(db_path: Path, meeting_id: str, source: str, audio_path: str) -> None:
    """Best-effort removal of SayInk-owned cached audio for a deleted meeting."""
    _cleanup_owned_meetings_audio(db_path, ((meeting_id, source, audio_path),))


def _restore_quarantined_audio(pairs: list[tuple[Path, Path]]) -> None:
    for original, quarantined in reversed(pairs):
        try:
            if quarantined.exists() and not original.exists():
                quarantined.rename(original)
        except OSError:
            pass


def _iter_owned_audio_targets(db_path: Path, audio_rows: Iterable[tuple[str, str, str]]) -> list[Path]:
    rows = list(audio_rows)
    db_resolved = db_path.resolve()
    db_root = db_resolved.parent
    allowed_roots = _allowed_cleanup_roots(db_root, Path(tempfile.gettempdir()))
    meeting_ids = {meeting_id for meeting_id, _source, _path in rows if meeting_id}
    found: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        try:
            if path.is_symlink() or not path.exists():
                return
            key = str(path.resolve())
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            found.append(path)

    recovery_root = db_root / "audio-recovery"
    owned_raws = [
        str(audio_path or "")
        for _meeting_id, source, audio_path in rows
        if source not in (MEDIA_SOURCE, IMPORT_SOURCE) and str(audio_path or "").strip()
    ]
    if recovery_root.is_dir() and not recovery_root.is_symlink():
        rec_resolved = recovery_root.resolve()
        for raw in owned_raws:
            try:
                cand_resolved = Path(raw).resolve()
                if cand_resolved != rec_resolved and cand_resolved.is_relative_to(rec_resolved):
                    rel_parts = cand_resolved.relative_to(rec_resolved).parts
                    if rel_parts and len(rel_parts[0]) == 32:
                        add(recovery_root / rel_parts[0])
            except OSError:
                pass
        lower_ids = {item.lower() for item in meeting_ids}
        for child in list(recovery_root.iterdir()):
            if not child.is_dir() or child.is_symlink() or len(child.name) != 32:
                continue
            if child.name.lower() in lower_ids or _session_json_matches_any_meeting(child / "session.json", meeting_ids):
                add(child)

    for raw in owned_raws:
        candidate = Path(raw)
        try:
            if candidate.is_symlink() or not candidate.exists():
                continue
            resolved = candidate.resolve()
            in_allowed = any(
                resolved != root and resolved.is_relative_to(root)
                for root in allowed_roots
            )
            if not in_allowed or resolved == db_resolved:
                continue
            if candidate.is_file() and candidate.suffix.lower() in _OWNED_AUDIO_SUFFIXES:
                if (
                    candidate.name.lower() == "audio.f32"
                    and candidate.parent != db_root
                    and _is_dedicated_journal_dir(candidate.parent, allowed_roots)
                ):
                    add(candidate.parent)
                else:
                    add(candidate)
            elif candidate.is_dir() and _is_dedicated_journal_dir(candidate, allowed_roots):
                add(candidate)
        except OSError:
            continue
    return found


def _quarantine_owned_audio(
    db_path: Path, audio_rows: Iterable[tuple[str, str, str]]
) -> list[tuple[Path, Path]] | None:
    """Move owned recordings aside. None means a lock or IO error left them in place."""
    try:
        targets = _iter_owned_audio_targets(db_path, audio_rows)
    except OSError:
        return None
    moved: list[tuple[Path, Path]] = []
    for path in targets:
        dest = _quarantine_path(path)
        try:
            if dest.exists():
                if dest.is_dir() and not dest.is_symlink():
                    if not remove_journal_tree(dest):
                        _restore_quarantined_audio(moved)
                        return None
                elif dest.is_file() and not dest.is_symlink():
                    dest.unlink()
            path.rename(dest)
            moved.append((path, dest))
        except OSError:
            _restore_quarantined_audio(moved)
            return None
    return moved


def _segment_display_text(segment: SegmentRecord) -> str:
    return (segment.corrected_text or segment.polished_text or segment.raw_text or "").replace("\u200b", "").strip()


def _attribution_rows(segments: list[SegmentRecord]) -> list[tuple[int, int, str, str]]:
    rows: list[tuple[int, int, str, str]] = []
    for segment in segments:
        text = _segment_display_text(segment)
        if not text:
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        rows.append((int(segment.seq), int(segment.speaker_id), str(segment.speaker_review or ""), digest))
    return sorted(rows)


def _snapshot_rows(payload: str) -> list[tuple[int, int, str, str]] | None:
    try:
        data = json.loads(payload) if payload else {}
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("_attribution_snapshot"), list):
        return None
    rows: list[tuple[int, int, str, str]] = []
    for item in data["_attribution_snapshot"]:
        if not isinstance(item, dict):
            return None
        try:
            rows.append((
                int(item.get("seq")),
                int(item.get("speaker_id")),
                str(item.get("review") or ""),
                str(item.get("text_hash") or ""),
            ))
        except (TypeError, ValueError):
            return None
    return sorted(rows)


def snapshot_payload(segments: list[SegmentRecord], payload: str) -> str:
    try:
        data = json.loads(payload) if payload else {}
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        return payload
    data["_attribution_snapshot"] = [
        {"seq": seq, "speaker_id": speaker_id, "review": review, "text_hash": text_hash}
        for seq, speaker_id, review, text_hash in _attribution_rows(segments)
    ]
    return json.dumps(data, ensure_ascii=False)


def _note_metadata(conn: sqlite3.Connection, meeting_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT " + ", ".join(_NOTE_METADATA_COLUMNS) + " FROM meeting_notes WHERE meeting_id = ?", (meeting_id,)
    ).fetchone()
    return dict(zip(_NOTE_METADATA_COLUMNS, row, strict=True)) if row else {}


def _row_to_meeting(r: tuple) -> MeetingRecord:
    try:
        glossary = json.loads(r[8]) if r[8] else []
    except ValueError:
        glossary = []
    started = int(r[9] or 0)
    raw_created = int(r[14] or 0) if len(r) > 14 and r[14] is not None else 0
    return MeetingRecord(
        id=r[0],
        title=r[1] or "",
        participants=r[2] or "",
        agenda=r[3] or "",
        notes_user=r[4] or "",
        source=r[5] or "",
        model_id=r[6] or "",
        vad=r[7] or "",
        glossary=glossary if isinstance(glossary, list) else [],
        started_at=started,
        ended_at=int(r[10]) if r[10] is not None else None,
        status=r[11] or STATUS_LIVE,
        deleted_at=int(r[12]) if r[12] is not None else None,
        audio_path=(r[13] or "") if len(r) > 13 else "",
        created_at=raw_created if raw_created > 0 else started,
        capture_notice=str(r[15] or "") if len(r) > 15 else "",
        local_only=bool(int(r[16] or 0)) if len(r) > 16 and r[16] is not None else False,
    )


_SPEAKER_ID_RE = re.compile(r"^(?:说话人\s*|speaker[\s_-]*)(\d+)$", re.IGNORECASE)


def coerce_speaker_id(value: int | str | None) -> int:
    if isinstance(value, bool) or value is None:
        return -1
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if raw.isdigit():
            return int(raw)
        match = _SPEAKER_ID_RE.fullmatch(raw)
        if match:
            return int(match.group(1))
    return -1


def _replace_speaker_pairs_in_text(text: str, pairs: list[tuple[str, str]]) -> str:
    active = [(old, new) for old, new in pairs if old and new and old != new]
    if not text or not active:
        return text
    nonce = uuid.uuid4().hex
    staged: list[tuple[str, str]] = []
    out = text
    for idx, (old, new) in enumerate(active):
        sentinel = f"\x00__SAYINK_MERGE_{nonce}_{idx}__\x00"
        out, count = replace_names_in_markdown(out, old, sentinel)
        if count:
            staged.append((sentinel, new))
    for sentinel, new in staged:
        out = out.replace(sentinel, new)
    return out


def _patch_merged_json_payload(
    raw_json: str,
    *,
    source_sid: int,
    target_sid: int,
    old_source_label: str,
    new_target_label: str,
) -> str:
    if not raw_json:
        return raw_json
    try:
        payload = json.loads(raw_json)
    except (ValueError, TypeError):
        return raw_json
    if not isinstance(payload, dict):
        return raw_json
    src_num_label = speaker_label(source_sid)
    dst_num_label = speaker_label(target_sid)
    snapshot = payload.get("_speaker_names")
    if isinstance(snapshot, dict):
        src_snap = str(snapshot.pop(str(source_sid), "") or "").strip()
        pairs = [(src_num_label, dst_num_label), (old_source_label, dst_num_label)]
        if src_snap:
            pairs.append((src_snap, dst_num_label))
        snapshot[str(target_sid)] = new_target_label
    else:
        pairs = [(src_num_label, new_target_label), (old_source_label, new_target_label)]

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _replace_speaker_pairs_in_text(node, pairs)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, dict):
            updated: dict[str, Any] = {}
            for k, v in node.items():
                if k == "_speaker_names":
                    updated[k] = dict(v) if isinstance(v, dict) else v
                elif k in ("speaker_id", "speaker") and isinstance(v, int) and not isinstance(v, bool) and v == source_sid:
                    updated[k] = target_sid
                else:
                    updated[k] = _walk(v)
            return updated
        return node

    return json.dumps(_walk(payload), ensure_ascii=False)


class MeetingStore:
    """Thin API over the meeting tables; all writes go through ``history``."""

    def __init__(self, history: HistoryStore):
        self._history = history
        self._write_local = threading.local()
        self._created_clock_lock = threading.Lock()
        self._last_created_ms = 0

    def _next_created_ms(self, hint_ms: int | None = None) -> int:
        candidate = now_ms() if hint_ms is None else max(1, int(hint_ms))
        with self._created_clock_lock:
            if candidate <= self._last_created_ms:
                candidate = self._last_created_ms + 1
            self._last_created_ms = candidate
            return candidate

    @property
    def disabled(self) -> bool:
        return self._history.disabled

    # -- lifecycle -------------------------------------------------------

    def _pending_local_tickets(self) -> list[int]:
        tickets = getattr(self._write_local, "tickets", None)
        if tickets is None:
            tickets = []
            self._write_local.tickets = tickets
        return tickets

    def _record_ticket(self, ticket: int | None) -> int:
        resolved = int(ticket or 0)
        if resolved > 0:
            self._pending_local_tickets().append(resolved)
        return resolved

    def _write(self, fn, *, after_commit=None, after_fail=None) -> int:
        ticket = self._history.enqueue_write(
            fn,
            failure_notice=MEETING_WRITE_FAILED_NOTICE,
            after_commit=after_commit,
            after_fail=after_fail,
        )
        return self._record_ticket(ticket)

    def _verify_single_ticket(self, ticket: int, timeout: float | None) -> bool:
        if self.disabled or int(ticket or 0) <= 0:
            return False
        flush_ticket_fn = getattr(self._history, "flush_ticket", None)
        if callable(flush_ticket_fn):
            return bool(flush_ticket_fn(int(ticket), timeout=timeout))
        return bool(self._history.flush(timeout=timeout, since_ticket=int(ticket)))

    def flush_ticket(self, ticket: int, timeout: float = 10.0) -> bool:
        resolved = int(ticket or 0)
        pending = self._pending_local_tickets()
        if resolved in pending:
            pending[:] = [t for t in pending if t != resolved]
        return self._verify_single_ticket(resolved, timeout)

    def flush(self, timeout: float = 10.0, *, since_ticket: int | None = None) -> bool:
        if self.disabled:
            self._pending_local_tickets().clear()
            return False
        if since_ticket is not None:
            return self.flush_ticket(int(since_ticket), timeout=timeout)
        pending = self._pending_local_tickets()
        if pending:
            tickets = list(dict.fromkeys(pending))
            pending.clear()
            deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
            max_ticket = max(tickets)
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not self._verify_single_ticket(max_ticket, rem):
                return False
            for t in tickets:
                if t == max_ticket:
                    continue
                rem = None if deadline is None else max(0.0, deadline - time.monotonic())
                if not self._verify_single_ticket(t, rem):
                    return False
            return True
        return bool(self._history.flush(timeout=timeout))

    def create_meeting(
        self,
        *,
        title: str = "",
        participants: str = "",
        agenda: str = "",
        source: str = "",
        model_id: str = "",
        vad: str = "",
        glossary: list[dict[str, Any]] | None = None,
        started_at: int | None = None,
        meeting_id: str | None = None,
        audio_path: str = "",
        local_only: bool = False,
    ) -> MeetingRecord:
        now = now_ms()
        started = now if started_at is None else int(started_at)
        if started_at is not None and started < now:
            created = max(1, started)
        else:
            created = self._next_created_ms()
        record = MeetingRecord(
            id=meeting_id or uuid.uuid4().hex,
            title=title,
            participants=participants,
            agenda=agenda,
            source=source,
            model_id=model_id,
            vad=vad,
            glossary=list(glossary or []),
            started_at=started,
            status=STATUS_LIVE,
            audio_path=str(audio_path or ""),
            created_at=created,
            local_only=bool(local_only),
        )

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO meetings ({_MEETING_COLUMNS}, local_only) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.id, record.title, record.participants, record.agenda,
                    record.notes_user, record.source, record.model_id, record.vad,
                    json.dumps(record.glossary, ensure_ascii=False),
                    record.started_at, None, record.status, None, record.audio_path,
                    record.created_at, 1 if record.local_only else 0,
                ),
            )

        self._write(_insert)
        return record

    def create_meeting_from_sessions(
        self,
        session_ids: list[str],
        *,
        title: str = "",
        meeting_id: str | None = None,
    ) -> MeetingRecord | None:
        """Promote one or more dictation history sessions into a new ended meeting
        by copying their segments in chronological order (leaving the original
        dictation history untouched)."""
        if self.disabled:
            return None
        ids = list(dict.fromkeys(s for s in session_ids if s))
        if not ids:
            return None

        all_segments: list[SegmentRecord] = []
        for sid in ids:
            all_segments.extend(self._history.get_session_segments(sid))
        all_segments.sort(key=lambda s: (int(s.created_at), int(s.seq)))
        segments = [
            s for s in all_segments
            if (
                (s.corrected_text or "").strip()
                or (("" if s.polished_text == "\u200b" else s.polished_text)
                    or ("" if s.polished_text == "\u200b" else s.raw_text)).strip()
            )
        ]
        if not segments:
            return None
        if len(ids) > 1:
            # Each history session numbers speakers from 1. Copying those ids
            # unchanged would merge unrelated 「说话人1」 into one person.
            mapping: dict[tuple[str, int], int] = {}
            next_sid = 1
            remapped: list[SegmentRecord] = []
            for seg in segments:
                old_sid = int(seg.speaker_id or 0)
                if old_sid <= 0:
                    remapped.append(seg)
                    continue
                key = (seg.session_id, old_sid)
                if key not in mapping:
                    mapping[key] = next_sid
                    next_sid += 1
                remapped.append(replace(seg, speaker_id=mapping[key]))
            segments = remapped

        origin_pool = all_segments or segments
        started_candidates = [
            int(s.captured_at) if int(s.captured_at or 0) > 0 else int(s.created_at)
            for s in origin_pool
        ]
        ended_candidates = [
            int(s.captured_at) + max(0, int(s.duration_ms or 0))
            if int(s.captured_at or 0) > 0
            else int(s.created_at)
            for s in segments
        ]
        started_at = min(started_candidates)
        ended_at = max(started_at, max(ended_candidates))

        source = next((s.source for s in segments if s.source), "")
        model_id = next((s.model for s in segments if s.model), "")
        stamp_str = _format_local_ms("%m-%d %H:%M", started_at)
        if not title.strip():
            title = f"{stamp_str} 转写整理" if len(ids) == 1 else f"{stamp_str} 等 {len(ids)} 条转写整理"

        created = self._next_created_ms()
        record = MeetingRecord(
            id=meeting_id or uuid.uuid4().hex,
            title=title.strip(),
            source=source,
            model_id=model_id,
            vad=PROMOTED_DICTATION_VAD,
            started_at=started_at,
            ended_at=ended_at,
            status=STATUS_ENDED,
            created_at=created,
        )

        def _promote(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO meetings ({_MEETING_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.id, record.title, record.participants, record.agenda,
                    record.notes_user, record.source, record.model_id, record.vad,
                    json.dumps(record.glossary, ensure_ascii=False),
                    record.started_at, record.ended_at, record.status, None, record.audio_path,
                    record.created_at,
                ),
            )
            conn.executemany(
                """
                INSERT INTO history (
                  session_id, seq, created_at, raw_text, polished_text,
                  source, duration_ms, target_app, trigger_mode, model,
                  speaker_id, speaker_route, captured_at, corrected_text, speaker_locked,
                  speaker_review
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        record.id,
                        new_seq,
                        seg.created_at,
                        seg.raw_text,
                        "" if seg.polished_text == "\u200b" else seg.polished_text,
                        seg.source,
                        seg.duration_ms,
                        seg.target_app,
                        MEETING_TRIGGER_MODE,
                        seg.model,
                        int(seg.speaker_id),
                        seg.speaker_route or "",
                        int(seg.captured_at or 0),
                        seg.corrected_text or "",
                        int(seg.speaker_locked),
                        seg.speaker_review or "",
                    )
                    for new_seq, seg in enumerate(segments)
                ],
            )

        self._write(_promote)
        return record

    def create_meeting_from_transcript(
        self,
        transcript: ImportedTranscript,
        *,
        title: str = "",
        meeting_id: str | None = None,
        started_at: int | None = None,
    ) -> MeetingRecord | None:
        """Create an ended meeting from parsed text. One write covers rows and names.

        Timestamps are stored as ``captured_at``. A transcript without them
        still uses ``captured_at = started_at`` so the old offset fallback
        cannot invent a clock from ``created_at``. ``ended_at`` stays null
        in that case, which is how the UI knows not to show a duration.
        """
        if self.disabled or transcript is None:
            return None
        source_turns = tuple(turn for turn in transcript.turns if turn.text.strip())
        if not source_turns:
            return None
        if getattr(transcript, "wall_clock_offsets", False):
            source_turns = normalize_wall_clock_turns(source_turns)
        assigned, names = assign_speakers(source_turns)
        if not assigned:
            return None
        started = now_ms() if started_at is None else int(started_at)
        has_ts = any(turn.offset_ms is not None for _speaker_id, turn in assigned)
        if has_ts:
            span = 0
            for _speaker_id, turn in assigned:
                if turn.offset_ms is None:
                    continue
                span = max(span, int(turn.offset_ms) + int(turn.duration_ms or 0))
            ended: int | None = started + span
        else:
            ended = None
        meeting_title = title.strip() if title and title.strip() else transcript.title.strip()
        created = self._next_created_ms()
        record = MeetingRecord(
            id=meeting_id or uuid.uuid4().hex,
            title=meeting_title,
            source=IMPORT_SOURCE,
            started_at=started,
            ended_at=ended,
            status=STATUS_ENDED,
            created_at=created,
        )

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO meetings ({_MEETING_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.id, record.title, record.participants, record.agenda,
                    record.notes_user, record.source, record.model_id, record.vad,
                    json.dumps(record.glossary, ensure_ascii=False),
                    record.started_at, record.ended_at, record.status, None, record.audio_path,
                    record.created_at,
                ),
            )
            rows = []
            for seq, (speaker_id, turn) in enumerate(assigned):
                if has_ts and turn.offset_ms is not None:
                    captured = started + int(turn.offset_ms)
                    duration = int(turn.duration_ms or 0)
                elif has_ts:
                    # Negative captured_at means this paragraph has no clock.
                    # Zero would fall back to created_at and invent one.
                    captured = -1
                    duration = 0
                else:
                    captured = started
                    duration = 0
                rows.append((
                    record.id, seq, started + seq, turn.text.strip(), "", IMPORT_SOURCE, duration, "",
                    MEETING_TRIGGER_MODE, "", int(speaker_id), "", captured,
                ))
            conn.executemany(
                """
                INSERT INTO history (
                  session_id, seq, created_at, raw_text, polished_text,
                  source, duration_ms, target_app, trigger_mode, model,
                  speaker_id, speaker_route, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            if names:
                conn.executemany(
                    """
                    INSERT INTO meeting_speakers
                      (meeting_id, speaker_id, display_name, suggested_name, name_locked)
                    VALUES (?, ?, ?, '', 1)
                    """,
                    [(record.id, speaker_id, display_name) for speaker_id, display_name in names.items()],
                )

        self._write(_insert)
        return record

    def create_meeting_from_media(
        self,
        turns,
        *,
        title: str = "",
        status: str = STATUS_ENDED,
        audio_ms: int = 0,
        model_id: str = "",
        vad: str = "",
        glossary: list[dict[str, Any]] | None = None,
        meeting_id: str | None = None,
        audio_path: str = "",
        started_at: int | None = None,
    ) -> MeetingRecord | None:
        """Save recognized file turns. The source media itself is not stored.

        A cancelled import is ``interrupted`` and its duration stops at the
        last kept turn. A finished import can extend that to the file length.
        """
        usable = [turn for turn in turns or [] if str(getattr(turn, "text", "") or "").strip()]
        if self.disabled or not usable:
            return None
        if status not in (STATUS_ENDED, STATUS_INTERRUPTED):
            status = STATUS_ENDED
        started = now_ms() if started_at is None else int(started_at)
        span = 0
        for turn in usable:
            span = max(span, int(turn.offset_ms) + int(turn.duration_ms or 0))
        if status == STATUS_ENDED:
            span = max(span, int(audio_ms or 0))
        created = self._next_created_ms()
        record = MeetingRecord(
            id=meeting_id or uuid.uuid4().hex,
            title=title.strip(),
            source=MEDIA_SOURCE,
            model_id=model_id,
            vad=vad,
            glossary=list(glossary or []),
            started_at=started,
            ended_at=started + span,
            status=status,
            audio_path=str(audio_path or ""),
            created_at=created,
        )

        def _insert(conn: sqlite3.Connection) -> None:
            if conn.execute("SELECT 1 FROM meetings WHERE id = ?", (record.id,)).fetchone() is not None:
                return
            conn.execute(
                f"INSERT INTO meetings ({_MEETING_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.id, record.title, record.participants, record.agenda,
                    record.notes_user, record.source, record.model_id, record.vad,
                    json.dumps(record.glossary, ensure_ascii=False),
                    record.started_at, record.ended_at, record.status, None, record.audio_path,
                    record.created_at,
                ),
            )
            rows = []
            for seq, turn in enumerate(usable):
                rows.append((
                    record.id, seq, started + seq, str(turn.text).strip(), "", MEDIA_SOURCE,
                    int(turn.duration_ms or 0), "", MEETING_TRIGGER_MODE, model_id,
                    int(turn.speaker_id), "", started + int(turn.offset_ms),
                    str(getattr(turn, "review", "") or ""),
                ))
            conn.executemany(
                """
                INSERT INTO history (
                  session_id, seq, created_at, raw_text, polished_text,
                  source, duration_ms, target_app, trigger_mode, model,
                  speaker_id, speaker_route, captured_at, speaker_review
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

        self._write(_insert)
        return record

    def shift_meeting_start(self, meeting_id: str, started_at: int) -> None:
        """Move a meeting's clock. Relative speech offsets stay the same.

        A negative ``captured_at`` means that paragraph has no clock and stays
        put. Older rows store the clock only in ``created_at`` (``captured_at``
        is 0); those move with the meeting so their offset does not jump.
        """
        new = int(started_at)

        def _shift(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT started_at, ended_at FROM meetings WHERE id = ?",
                (meeting_id,),
            ).fetchone()
            if row is None:
                return
            old = int(row[0] or 0)
            delta = new - old
            ended = row[1]
            if ended is None:
                conn.execute(
                    "UPDATE meetings SET started_at = ? WHERE id = ?",
                    (new, meeting_id),
                )
            else:
                conn.execute(
                    "UPDATE meetings SET started_at = ?, ended_at = ? WHERE id = ?",
                    (new, int(ended) + delta, meeting_id),
                )
            if delta:
                conn.execute(
                    """
                    UPDATE history
                    SET captured_at = captured_at + ?, created_at = created_at + ?
                    WHERE session_id = ? AND captured_at > 0
                    """,
                    (delta, delta, meeting_id),
                )
                # Older rows have no captured_at. Their offset is derived from
                # created_at, so that clock has to move with the meeting start.
                # Negative captured_at means "this paragraph has no clock".
                conn.execute(
                    """
                    UPDATE history
                    SET created_at = created_at + ?
                    WHERE session_id = ? AND captured_at = 0
                    """,
                    (delta, meeting_id),
                )
            note_row = conn.execute(
                "SELECT markdown, previous_markdown, user_markdown FROM meeting_notes WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            if note_row is not None:
                cur_md = note_row[0] or ""
                prev_md = note_row[1] or ""
                usr_md = note_row[2] or ""
                new_md = _patch_markdown_started_at(cur_md, new)
                new_prev_md = _patch_markdown_started_at(prev_md, new)
                new_usr_md = _patch_markdown_started_at(usr_md, new)
                if (new_md, new_prev_md, new_usr_md) != (cur_md, prev_md, usr_md):
                    conn.execute(
                        "UPDATE meeting_notes SET markdown = ?, previous_markdown = ?, user_markdown = ? "
                        "WHERE meeting_id = ?",
                        (new_md, new_prev_md, new_usr_md, meeting_id),
                    )

        self._write(_shift)

    def end_meeting(
        self,
        meeting_id: str,
        ended_at: int | None = None,
        *,
        status: str = STATUS_ENDED,
        audio_path: str | None = None,
    ) -> int:
        stamp = now_ms() if ended_at is None else int(ended_at)
        if status not in (STATUS_ENDED, STATUS_INTERRUPTED):
            status = STATUS_ENDED

        def _end(conn: sqlite3.Connection) -> None:
            if audio_path:
                conn.execute(
                    "UPDATE meetings SET ended_at = ?, status = ?, "
                    "audio_path = CASE WHEN ? != '' THEN ? ELSE audio_path END "
                    "WHERE id = ? AND status != ?",
                    (stamp, status, str(audio_path), str(audio_path), meeting_id, STATUS_DELETED),
                )
            else:
                conn.execute(
                    "UPDATE meetings SET ended_at = ?, status = ? WHERE id = ? AND status != ?",
                    (stamp, status, meeting_id, STATUS_DELETED),
                )

        return self._write(_end)

    def set_capture_notice(self, meeting_id: str, notice: str) -> bool:
        ticket = self._write(lambda conn: conn.execute(
            "UPDATE meetings SET capture_notice = ? WHERE id = ? AND status != ?",
            (notice, meeting_id, STATUS_DELETED),
        ))
        return self.flush_ticket(ticket)

    def mark_interrupted_meetings(self) -> None:
        """Startup: any meeting still ``live`` did not end cleanly."""

        def _fix(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE meetings
                SET status = ?,
                    ended_at = MAX(
                        started_at,
                        COALESCE(
                            ended_at,
                            (
                                SELECT MAX(
                                    CASE
                                        WHEN captured_at > 0 THEN captured_at + CASE WHEN duration_ms > 0 THEN duration_ms ELSE 0 END
                                        ELSE created_at
                                    END
                                )
                                FROM history
                                WHERE history.session_id = meetings.id AND history.trigger_mode = ?
                            ),
                            started_at
                        )
                    )
                WHERE status = ?
                """,
                (STATUS_INTERRUPTED, MEETING_TRIGGER_MODE, STATUS_LIVE),
            )

        self._write(_fix)

    def update_meeting(
        self,
        meeting_id: str,
        *,
        title: str | None = None,
        participants: str | None = None,
        agenda: str | None = None,
        notes_user: str | None = None,
        audio_path: str | None = None,
        local_only: bool | None = None,
        after_commit: Callable[[], None] | None = None,
    ) -> int:
        fields: dict[str, Any] = {}
        if title is not None:
            fields["title"] = title
        if participants is not None:
            fields["participants"] = participants
        if agenda is not None:
            fields["agenda"] = agenda
        if notes_user is not None:
            fields["notes_user"] = notes_user
        if audio_path is not None:
            fields["audio_path"] = audio_path
        if local_only is not None:
            fields["local_only"] = 1 if local_only else 0
        if not fields:
            return 0
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [meeting_id]

        def _update(conn: sqlite3.Connection) -> None:
            conn.execute(f"UPDATE meetings SET {assignments} WHERE id = ?", values)

        return self._write(_update, after_commit=after_commit)

    def set_meeting_local_only(self, meeting_id: str, local_only: bool) -> int:
        flag = 1 if local_only else 0
        return self._write(
            lambda conn: conn.execute(
                "UPDATE meetings SET local_only = ? WHERE id = ? AND status != ?",
                (flag, meeting_id, STATUS_DELETED),
            )
        )

    def delete_meeting(self, meeting_id: str) -> int:
        """Hard-delete the meeting: metadata, transcript rows, marks, speakers, notes, and owned cached audio."""
        return self.delete_meetings([meeting_id])

    def delete_meetings(self, meeting_ids: list[str]) -> int:
        """Hard-delete every id in one writer transaction.

        A per-meeting delete would commit and pump the minutes queue between
        rows, so removing one meeting could start generation of the next.
        """
        ids = list(dict.fromkeys(meeting_id for meeting_id in meeting_ids if meeting_id))
        if not ids or self.disabled:
            return 0
        db_path = self._history.db_path
        audio_rows: list[tuple[str, str, str]] = []
        preview = self._history.read(
            lambda conn: [
                (str(row[0]), str(row[1] or ""), str(row[2] or ""))
                for row in conn.execute(
                    f"SELECT id, source, audio_path FROM meetings WHERE id IN ({','.join('?' for _ in ids)})",
                    tuple(ids),
                ).fetchall()
            ],
            default=[],
        )
        quarantined = _quarantine_owned_audio(db_path, preview) if preview else []
        if preview and quarantined is None:
            return 0

        def _delete_all(conn: sqlite3.Connection) -> None:
            for start in range(0, len(ids), 500):
                batch = ids[start : start + 500]
                placeholders = ",".join("?" for _ in batch)
                params = tuple(batch)
                found = {
                    str(row[0]): (str(row[1] or ""), str(row[2] or ""))
                    for row in conn.execute(
                        f"SELECT id, source, audio_path FROM meetings WHERE id IN ({placeholders})",
                        params,
                    ).fetchall()
                }
                for meeting_id in batch:
                    source, audio_path = found.get(meeting_id, ("", ""))
                    audio_rows.append((meeting_id, source, audio_path))
                conn.execute(f"DELETE FROM history WHERE session_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meeting_marks WHERE meeting_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meeting_speakers WHERE meeting_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meeting_notes WHERE meeting_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meeting_note_versions WHERE meeting_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meeting_generation_cache WHERE meeting_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meeting_generation_queue WHERE meeting_id IN ({placeholders})", params)
                conn.execute(f"DELETE FROM meetings WHERE id IN ({placeholders})", params)

        def _cleanup_audio() -> None:
            _restore_quarantined_audio(quarantined or [])
            _cleanup_owned_meetings_audio(db_path, audio_rows or preview)

        def _restore_audio() -> None:
            _restore_quarantined_audio(quarantined or [])

        ticket = self._write(_delete_all, after_commit=_cleanup_audio, after_fail=_restore_audio)
        if not ticket:
            _restore_audio()
        return ticket

    def clear_meeting_audio(self, meeting_id: str) -> int:
        """Delete SayInk-owned local recording cache for one ended meeting while keeping transcript and minutes."""
        mid = str(meeting_id or "").strip()
        if not mid or self.disabled:
            return 0
        db_path = self._history.db_path
        audio_rows: list[tuple[str, str, str]] = []
        preview = self._history.read(
            lambda conn: conn.execute(
                "SELECT source, audio_path, status FROM meetings WHERE id = ?",
                (mid,),
            ).fetchone(),
            default=None,
        )
        if preview is None:
            return 0
        source = str(preview[0] or "")
        audio_path = str(preview[1] or "")
        status = str(preview[2] or "")
        if status == STATUS_LIVE or source in (MEDIA_SOURCE, IMPORT_SOURCE):
            return 0
        quarantined = _quarantine_owned_audio(db_path, ((mid, source, audio_path),))
        if quarantined is None:
            return 0

        def _clear_one(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT source, audio_path, status FROM meetings WHERE id = ?",
                (mid,),
            ).fetchone()
            if row is None:
                return
            source = str(row[0] or "")
            audio_path = str(row[1] or "")
            status = str(row[2] or "")
            if status == STATUS_LIVE or source in (MEDIA_SOURCE, IMPORT_SOURCE):
                return
            audio_rows.append((mid, source, audio_path))
            conn.execute(
                "UPDATE meetings SET audio_path = '' WHERE id = ? AND status != ? AND source NOT IN (?, ?)",
                (mid, STATUS_LIVE, MEDIA_SOURCE, IMPORT_SOURCE),
            )

        def _cleanup_audio() -> None:
            _restore_quarantined_audio(quarantined)
            if audio_rows:
                _cleanup_owned_meetings_audio(db_path, audio_rows)

        def _restore_audio() -> None:
            _restore_quarantined_audio(quarantined)

        ticket = self._write(_clear_one, after_commit=_cleanup_audio, after_fail=_restore_audio)
        if not ticket:
            _restore_audio()
        return ticket

    def clear_all_saved_meeting_audio(
        self,
        *,
        active_meeting_id: str = "",
        recovery_root: Path | None = None,
    ) -> tuple[int, int]:
        """Clear all completed SayInk-owned local meeting recordings without deleting transcripts, notes, or external media."""
        if self.disabled:
            return 0, 0
        from sayink.audio_recovery import clear_saved_meeting_recordings, saved_meeting_recordings_stats

        db_path = self._history.db_path
        rec_root = recovery_root if recovery_root is not None else (db_path.resolve().parent / "audio-recovery")
        active_id = str(active_meeting_id or "").strip()
        excluded_ids = (active_id,) if active_id else ()
        before_count, before_bytes = saved_meeting_recordings_stats(
            rec_root, exclude_session_ids=excluded_ids
        )
        preview = self._history.read(
            lambda conn: [
                (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""))
                for row in conn.execute(
                    "SELECT id, source, audio_path FROM meetings WHERE status != ? AND source NOT IN (?, ?)",
                    (STATUS_LIVE, MEDIA_SOURCE, IMPORT_SOURCE),
                ).fetchall()
                if str(row[0] or "").strip() and str(row[0] or "").strip() != active_id
            ],
            default=[],
        )
        quarantined: list[tuple[Path, Path]] = []
        cleared_ids: set[str] = set()
        for meeting_id, source, audio_path in preview:
            moved = _quarantine_owned_audio(db_path, ((meeting_id, source, audio_path),))
            if moved is None:
                continue
            quarantined.extend(moved)
            cleared_ids.add(meeting_id)

        def _clear_many_verified(conn: sqlite3.Connection) -> None:
            target_ids = [meeting_id for meeting_id in cleared_ids if meeting_id]
            for start in range(0, len(target_ids), 500):
                batch = target_ids[start : start + 500]
                placeholders = ",".join("?" for _ in batch)
                conn.execute(
                    f"UPDATE meetings SET audio_path = '' WHERE id IN ({placeholders})",
                    tuple(batch),
                )

        def _cleanup_audio() -> None:
            _restore_quarantined_audio(quarantined)
            clear_saved_meeting_recordings(rec_root, exclude_session_ids=excluded_ids)

        def _restore_audio() -> None:
            _restore_quarantined_audio(quarantined)

        ticket = self._write(_clear_many_verified, after_commit=_cleanup_audio, after_fail=_restore_audio)
        if not ticket:
            _restore_audio()
        self.flush()
        after_count, after_bytes = saved_meeting_recordings_stats(
            rec_root, exclude_session_ids=excluded_ids
        )
        removed_count = max(0, before_count - after_count)
        freed_bytes = max(0, before_bytes - after_bytes)
        return removed_count, freed_bytes

    # -- marks / speakers --------------------------------------------------

    def add_mark(self, meeting_id: str, offset_ms: int, note: str = "") -> int:
        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO meeting_marks (meeting_id, offset_ms, note) VALUES (?, ?, ?)",
                (meeting_id, int(offset_ms), note),
            )

        return self._write(_insert)

    def set_speaker(
        self,
        meeting_id: str,
        speaker_id: int,
        *,
        display_name: str | None = None,
        suggested_name: str | None = None,
    ) -> int:
        sid = int(speaker_id)

        def _upsert(conn: sqlite3.Connection) -> None:
            if display_name == "" and suggested_name is None:
                has_seg = conn.execute(
                    "SELECT 1 FROM history WHERE session_id = ? AND trigger_mode = ? AND speaker_id = ? LIMIT 1",
                    (meeting_id, MEETING_TRIGGER_MODE, sid),
                ).fetchone()
                if has_seg is None:
                    conn.execute(
                        "DELETE FROM meeting_speakers WHERE meeting_id = ? AND speaker_id = ?",
                        (meeting_id, sid),
                    )
                    return
            conn.execute(
                """
                INSERT INTO meeting_speakers (meeting_id, speaker_id, display_name, suggested_name, name_locked)
                VALUES (?, ?, COALESCE(?, ''), COALESCE(?, ''), COALESCE(?, 0))
                ON CONFLICT(meeting_id, speaker_id) DO UPDATE SET
                  display_name = COALESCE(?, display_name),
                  suggested_name = COALESCE(?, suggested_name),
                  name_locked = COALESCE(?, name_locked)
                """,
                (
                    meeting_id, sid, display_name, suggested_name,
                    1 if display_name is not None else None,
                    display_name, suggested_name, 1 if display_name is not None else None,
                ),
            )

        return self._write(_upsert)

    def save_inferred_names(self, meeting_id: str, names: dict[int, str], *, markdown: str | None = None) -> int:
        """Commit validated automatic labels and their rendered notes together.

        Manual names (including an explicitly restored number) are protected.
        Renaming keeps notes metadata, edits and the previous version intact.
        """
        def _save(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if row is None or row[0] not in (STATUS_ENDED, STATUS_INTERRUPTED):
                return
            conn.execute(
                "UPDATE meeting_speakers SET suggested_name = '' WHERE meeting_id = ? "
                "AND display_name = '' AND name_locked = 0", (meeting_id,),
            )
            for sid, name in names.items():
                conn.execute(
                    "INSERT INTO meeting_speakers (meeting_id, speaker_id, suggested_name) VALUES (?, ?, ?) "
                    "ON CONFLICT(meeting_id, speaker_id) DO UPDATE SET suggested_name = excluded.suggested_name "
                    "WHERE meeting_speakers.display_name = '' AND meeting_speakers.name_locked = 0",
                    (meeting_id, sid, name),
                )
            if markdown is not None:
                conn.execute(
                    "UPDATE meeting_notes SET markdown = ?, "
                    "user_markdown = CASE WHEN user_edited = 1 THEN ? ELSE user_markdown END "
                    "WHERE meeting_id = ?",
                    (markdown, markdown, meeting_id),
                )
        return self._write(_save)

    def relabel_segments(self, meeting_id: str, mapping: dict[int, int]) -> int:
        """Recluster automatic meeting assignments; preserve manual corrections.

        Same SQL as continuous dictation (one implementation in the history
        store), restricted to this meeting's rows and to unlocked segments."""
        ticket = self._history.relabel_session_speakers(
            meeting_id, mapping, trigger_mode=MEETING_TRIGGER_MODE, respect_locks=True,
            failure_notice=MEETING_WRITE_FAILED_NOTICE,
        )
        return self._record_ticket(ticket)

    def set_segment_speakers(
        self,
        meeting_id: str,
        assignments: dict[int, int],
        *,
        locked: bool = False,
        mark_review: str = "",
    ) -> int:
        """Apply an end-of-meeting re-assignment ``{seq: speaker_id}``.

        Automatic numbers only by default: a segment the user locked keeps its speaker.
        """
        if not locked:
            ticket = self._history.relabel_session_segments(
                meeting_id, assignments, trigger_mode=MEETING_TRIGGER_MODE,
                failure_notice=MEETING_WRITE_FAILED_NOTICE,
                mark_review=mark_review,
            )
            return self._record_ticket(ticket)
        if not assignments or not meeting_id:
            return 0
        rows = [(int(speaker_id), meeting_id, int(seq), MEETING_TRIGGER_MODE) for seq, speaker_id in assignments.items()]

        def _lock_many(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "UPDATE history SET speaker_id = ?, speaker_locked = 1 "
                "WHERE session_id = ? AND seq = ? AND trigger_mode = ?",
                rows,
            )

        return self._write(_lock_many)

    def merge_scope(self, meeting_id: str, source: int, target: int) -> MergeScope | None:
        return self._history.read(lambda db: MergeScope.read(db, meeting_id, source, target), default=None)

    def undo_merge(self, undo: MergeUndo) -> bool:
        restored = []
        ticket = self._write(lambda conn: restored.append(undo.restore(conn)))
        return self.flush_ticket(ticket, timeout=5.0) and restored == [True]

    @staticmethod
    def _speaker_row_display_label(sid: int, info: tuple[str, str, bool] | None) -> str:
        if info is None:
            return speaker_label(sid)
        display_name, suggested_name, name_locked = info
        return display_name or (suggested_name if not name_locked else "") or speaker_label(sid)

    @staticmethod
    def _resolve_merged_target_speaker_fields(
        target_display_name: str | None,
        src_info: tuple[str, str, bool] | None,
        dst_info: tuple[str, str, bool] | None,
    ) -> tuple[str, str, int]:
        if target_display_name is not None:
            return target_display_name.strip(), (dst_info[1] if dst_info is not None else ""), 1
        if dst_info is not None and (dst_info[0] or dst_info[2]):
            return dst_info[0], dst_info[1], 1
        if src_info is not None and src_info[0]:
            return src_info[0], (dst_info[1] if dst_info is not None else ""), 1
        if dst_info is not None and dst_info[1]:
            return dst_info[1], dst_info[1], 1
        suggested = src_info[1] if src_info is not None and src_info[1] and not src_info[2] else ""
        return "", suggested, 0

    @staticmethod
    def _apply_inferred_names_after_merge(
        conn: sqlite3.Connection,
        meeting_id: str,
        src: int,
        inferred_names: dict[int, str],
    ) -> None:
        conn.execute(
            "UPDATE meeting_speakers SET suggested_name = '' "
            "WHERE meeting_id = ? AND display_name = '' AND name_locked = 0",
            (meeting_id,),
        )
        for inf_sid, inf_name in inferred_names.items():
            clean_sid = int(inf_sid)
            clean_inf = (inf_name or "").strip()
            if clean_sid <= 0 or clean_sid == src or not clean_inf:
                continue
            conn.execute(
                "INSERT INTO meeting_speakers (meeting_id, speaker_id, suggested_name) VALUES (?, ?, ?) "
                "ON CONFLICT(meeting_id, speaker_id) DO UPDATE SET suggested_name = excluded.suggested_name "
                "WHERE meeting_speakers.display_name = '' AND meeting_speakers.name_locked = 0",
                (meeting_id, clean_sid, clean_inf),
            )

    @staticmethod
    def _rewrite_notes_after_speaker_merge(
        conn: sqlite3.Connection,
        meeting_id: str,
        *,
        src: int,
        dst: int,
        old_src_label: str,
        old_dst_label: str,
        new_dst_label: str,
        moved_rowcount: int,
        notes_mode: str,
        notes_markdown: str | None,
        notes_json_payload: str | None,
        notes_user_markdown: str | None,
    ) -> None:
        notes_row = conn.execute(
            "SELECT json_payload, markdown, previous_markdown, user_edited, user_markdown "
            "FROM meeting_notes WHERE meeting_id = ?",
            (meeting_id,),
        ).fetchone()
        if notes_row is None:
            return
        cur_json = str(notes_row[0] or "")
        cur_md = str(notes_row[1] or "")
        cur_prev_md = str(notes_row[2] or "")
        cur_user_edited = bool(notes_row[3])
        cur_user_md = str(notes_row[4] or "")

        if notes_mode == "rendered" and notes_markdown is not None:
            next_md = notes_markdown
            next_json = notes_json_payload if notes_json_payload is not None else cur_json
            next_user_md = notes_user_markdown if notes_user_markdown is not None else cur_user_md
        elif notes_mode == "user_edited" and notes_markdown is not None:
            next_md = notes_markdown
            next_json = notes_json_payload if notes_json_payload is not None else cur_json
            next_user_md = notes_user_markdown if notes_user_markdown is not None else notes_markdown
        else:
            pairs = [
                (old_src_label, new_dst_label),
                (speaker_label(src), new_dst_label),
                (old_dst_label, new_dst_label),
            ]
            next_md = _replace_speaker_pairs_in_text(cur_md, pairs) if cur_md else cur_md
            next_user_md = _replace_speaker_pairs_in_text(cur_user_md, pairs) if cur_user_md else cur_user_md
            if cur_user_edited and next_md:
                next_user_md = next_md
            next_json = _patch_merged_json_payload(
                cur_json,
                source_sid=src,
                target_sid=dst,
                old_source_label=old_src_label,
                new_target_label=new_dst_label,
            )

        if moved_rowcount:
            conn.execute(
                "UPDATE meeting_notes SET json_payload = ?, markdown = ?, user_markdown = ?, "
                "transcript_changed = 1, "
                "previous_transcript_changed = CASE WHEN ? != '' THEN 1 ELSE previous_transcript_changed END, "
                "user_transcript_changed = CASE WHEN ? != '' THEN 1 ELSE user_transcript_changed END "
                "WHERE meeting_id = ?",
                (next_json, next_md, next_user_md, cur_prev_md, next_user_md, meeting_id),
            )
        else:
            conn.execute(
                "UPDATE meeting_notes SET json_payload = ?, markdown = ?, user_markdown = ? "
                "WHERE meeting_id = ?",
                (next_json, next_md, next_user_md, meeting_id),
            )

    def merge_speakers(
        self,
        meeting_id: str,
        source_speaker_id: int | str,
        target_speaker_id: int | str,
        *,
        target_display_name: str | None = None,
        inferred_names: dict[int, str] | None = None,
        notes_markdown: str | None = None,
        notes_json_payload: str | None = None,
        notes_user_markdown: str | None = None,
        notes_mode: str = "auto",
        expected_scope: MergeScope | None = None,
        undo_out: list[MergeUndo] | None = None,
    ) -> bool:
        """Atomically merge ``source_speaker_id`` into ``target_speaker_id`` in one transaction."""
        src = coerce_speaker_id(source_speaker_id)
        dst = coerce_speaker_id(target_speaker_id)
        if not meeting_id or src <= 0 or dst <= 0 or src == dst or self.disabled:
            return False

        applied: list[bool] = []

        def _merge(conn: sqlite3.Connection) -> None:
            if expected_scope is not None and MergeScope.read(conn, meeting_id, src, dst) != expected_scope:
                applied.append(False)
                return
            m_row = conn.execute("SELECT status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if m_row is None or m_row[0] not in (STATUS_LIVE, STATUS_ENDED, STATUS_INTERRUPTED):
                applied.append(False)
                return

            undo = None
            if undo_out is not None and m_row[0] != STATUS_LIVE:
                scope = expected_scope or MergeScope.read(conn, meeting_id, src, dst)
                undo = MergeUndo.capture(conn, scope)
            existing_rows = {
                int(r[0]): (str(r[1] or ""), str(r[2] or ""), bool(r[3]))
                for r in conn.execute(
                    "SELECT speaker_id, display_name, suggested_name, name_locked "
                    "FROM meeting_speakers WHERE meeting_id = ?",
                    (meeting_id,),
                ).fetchall()
            }
            src_seg = conn.execute(
                "SELECT 1 FROM history WHERE session_id = ? AND trigger_mode = ? AND speaker_id = ? LIMIT 1",
                (meeting_id, MEETING_TRIGGER_MODE, src),
            ).fetchone()
            if src_seg is None and src not in existing_rows:
                applied.append(False)
                return

            src_info = existing_rows.get(src)
            dst_info = existing_rows.get(dst)
            old_src_label = self._speaker_row_display_label(src, src_info)
            old_dst_label = self._speaker_row_display_label(dst, dst_info)
            final_dst_display, final_dst_suggested, final_dst_locked = (
                self._resolve_merged_target_speaker_fields(target_display_name, src_info, dst_info)
            )

            moved = conn.execute(
                "UPDATE history SET speaker_id = ?, speaker_locked = 1 "
                "WHERE session_id = ? AND trigger_mode = ? AND speaker_id = ?",
                (dst, meeting_id, MEETING_TRIGGER_MODE, src),
            )
            conn.execute(
                "DELETE FROM meeting_speakers WHERE meeting_id = ? AND speaker_id = ?",
                (meeting_id, src),
            )
            if final_dst_display or final_dst_suggested or final_dst_locked or dst in existing_rows:
                conn.execute(
                    """
                    INSERT INTO meeting_speakers (meeting_id, speaker_id, display_name, suggested_name, name_locked)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(meeting_id, speaker_id) DO UPDATE SET
                      display_name = excluded.display_name,
                      suggested_name = excluded.suggested_name,
                      name_locked = excluded.name_locked
                    """,
                    (meeting_id, dst, final_dst_display, final_dst_suggested, final_dst_locked),
                )

            if inferred_names is not None:
                self._apply_inferred_names_after_merge(conn, meeting_id, src, inferred_names)

            dst_cur = conn.execute(
                "SELECT display_name, suggested_name, name_locked FROM meeting_speakers "
                "WHERE meeting_id = ? AND speaker_id = ?",
                (meeting_id, dst),
            ).fetchone()
            cur_info = (str(dst_cur[0] or ""), str(dst_cur[1] or ""), bool(dst_cur[2])) if dst_cur is not None else None
            new_dst_label = self._speaker_row_display_label(dst, cur_info)

            if moved.rowcount:
                conn.execute(
                    "UPDATE meeting_note_versions SET transcript_changed = 1 WHERE meeting_id = ?", (meeting_id,),
                )
            self._rewrite_notes_after_speaker_merge(
                conn,
                meeting_id,
                src=src,
                dst=dst,
                old_src_label=old_src_label,
                old_dst_label=old_dst_label,
                new_dst_label=new_dst_label,
                moved_rowcount=int(moved.rowcount or 0),
                notes_mode=notes_mode,
                notes_markdown=notes_markdown,
                notes_json_payload=notes_json_payload,
                notes_user_markdown=notes_user_markdown,
            )

            if undo is not None and undo_out is not None:
                undo_out.append(replace(undo, after=_merge_version(conn, meeting_id)))
            applied.append(True)

        ticket = self._write(_merge)
        if not self.flush_ticket(ticket, timeout=5.0) or not applied or not applied[0]:
            return False
        if self.speaker_has_segments(meeting_id, src):
            return False
        return not any(s.speaker_id == src for s in self.get_speakers(meeting_id))

    def set_segment_speaker(self, meeting_id: str, seq: int, speaker_id: int) -> None:
        """Lock one already-transcribed segment to the user's chosen speaker."""
        def _update(conn: sqlite3.Connection) -> None:
            changed = conn.execute(
                "UPDATE history SET speaker_id = ?, speaker_locked = 1, speaker_review = '' "
                "WHERE session_id = ? AND seq = ? AND trigger_mode = ? "
                "AND (speaker_id != ? OR speaker_locked = 0) "
                "AND EXISTS (SELECT 1 FROM meetings WHERE id = ? AND status IN (?, ?, ?))",
                (int(speaker_id), meeting_id, int(seq), MEETING_TRIGGER_MODE, int(speaker_id),
                 meeting_id, STATUS_LIVE, STATUS_ENDED, STATUS_INTERRUPTED),
            )
            if changed.rowcount:
                conn.execute(
                    "UPDATE meeting_notes SET transcript_changed = 1, "
                    "previous_transcript_changed = CASE WHEN previous_markdown != '' THEN 1 "
                    "ELSE previous_transcript_changed END, "
                    "user_transcript_changed = CASE WHEN user_markdown != '' THEN 1 "
                    "ELSE user_transcript_changed END "
                    "WHERE meeting_id = ?",
                    (meeting_id,),
                )
                conn.execute(
                    "UPDATE meeting_note_versions SET transcript_changed = 1 WHERE meeting_id = ?",
                    (meeting_id,),
                )

        self._write(_update)

    def restore_segment_speaker(self, meeting_id: str, seq: int) -> None:
        """Return one segment to 待确认 so a later pass can assign it again."""
        def _update(conn: sqlite3.Connection) -> None:
            changed = conn.execute(
                "UPDATE history SET speaker_id = 0, speaker_locked = 0, speaker_review = '' "
                "WHERE session_id = ? AND seq = ? AND trigger_mode = ? "
                "AND (speaker_id != 0 OR speaker_locked != 0) "
                "AND EXISTS (SELECT 1 FROM meetings WHERE id = ? AND status IN (?, ?, ?))",
                (meeting_id, int(seq), MEETING_TRIGGER_MODE,
                 meeting_id, STATUS_LIVE, STATUS_ENDED, STATUS_INTERRUPTED),
            )
            if changed.rowcount:
                conn.execute(
                    "UPDATE meeting_note_versions SET transcript_changed = 1 WHERE meeting_id = ?", (meeting_id,),
                )
                conn.execute(
                    "UPDATE meeting_notes SET transcript_changed = 1 "
                    "WHERE meeting_id = ?",
                    (meeting_id,),
                )

        self._write(_update)

    def confirm_segment_speaker_lock(
        self, meeting_id: str, seq: int, expected_speaker_id: int | None = None,
    ) -> None:
        """Lock the current speaker without renumbering or marking the minutes stale.

        When ``expected_speaker_id`` is set, a concurrent regroup that already
        changed the row does not get locked.
        """
        def _update(conn: sqlite3.Connection) -> None:
            sql = (
                "UPDATE history SET speaker_locked = 1, speaker_review = '' "
                "WHERE session_id = ? AND seq = ? AND trigger_mode = ? AND speaker_id > 0 "
                "AND EXISTS (SELECT 1 FROM meetings WHERE id = ? AND status IN (?, ?, ?))"
            )
            params: list = [
                meeting_id, int(seq), MEETING_TRIGGER_MODE,
                meeting_id, STATUS_LIVE, STATUS_ENDED, STATUS_INTERRUPTED,
            ]
            if expected_speaker_id is not None:
                sql += " AND speaker_id = ?"
                params.append(int(expected_speaker_id))
            conn.execute(sql, params)

        self._write(_update)

    def write_split(self, split: TurnSplit, *, undo: bool = False) -> bool:
        applied = []
        ticket = self._write(lambda conn: applied.append(apply_split(conn, split, undo=undo)))
        if not self.flush_ticket(ticket) or not applied or not applied[0]:
            return False
        mid = split.original.session_id
        return (
            self.get_segment(mid, split.left.seq) == (split.original if undo else split.left)
            and self.get_segment(mid, split.right.seq) == (None if undo else split.right)
        )

    def write_segment_speaker_state(
        self,
        meeting_id: str,
        seq: int,
        speaker_id: int,
        locked: bool,
        review: str = "",
        *,
        expected: SegmentRecord | None = None,
    ) -> None:
        """Restore a segment's speaker fields after the user undoes a correction."""
        def _update(conn: sqlite3.Connection) -> None:
            if expected is not None and self._read_segment(conn, meeting_id, seq) != expected:
                return
            changed = conn.execute(
                "UPDATE history SET speaker_id = ?, speaker_locked = ?, speaker_review = ? "
                "WHERE session_id = ? AND seq = ? AND trigger_mode = ? "
                "AND EXISTS (SELECT 1 FROM meetings WHERE id = ? AND status IN (?, ?, ?))",
                (int(speaker_id), 1 if locked else 0, str(review or ""),
                 meeting_id, int(seq), MEETING_TRIGGER_MODE,
                 meeting_id, STATUS_LIVE, STATUS_ENDED, STATUS_INTERRUPTED),
            )
            if changed.rowcount:
                conn.execute(
                    "UPDATE meeting_note_versions SET transcript_changed = 1 WHERE meeting_id = ?", (meeting_id,),
                )
                # The current notes may have been replaced since the correction.
                # Only a matching snapshot can prove this undo restores them.
                conn.execute(
                    "UPDATE meeting_notes SET transcript_changed = 1 WHERE meeting_id = ? AND markdown != ''",
                    (meeting_id,),
                )

        self._write(_update)

    # -- notes -------------------------------------------------------------

    def set_segment_text(self, meeting_id: str, seq: int, text: str | None) -> None:
        """Save a manual override, or clear it to restore the original transcript."""
        if text is not None and not text.strip():
            raise ValueError("文字稿内容不能为空")
        corrected = text.strip() if text is not None else ""

        def _update(conn: sqlite3.Connection) -> None:
            changed = conn.execute(
                "UPDATE history SET corrected_text = ? "
                "WHERE session_id = ? AND seq = ? AND trigger_mode = ? AND corrected_text != ? "
                "AND EXISTS (SELECT 1 FROM meetings WHERE id = ? AND status IN (?, ?, ?))",
                (corrected, meeting_id, int(seq), MEETING_TRIGGER_MODE, corrected,
                 meeting_id, STATUS_LIVE, STATUS_ENDED, STATUS_INTERRUPTED),
            )
            if changed.rowcount:
                conn.execute(
                    "UPDATE meeting_notes SET transcript_changed = 1, "
                    "previous_transcript_changed = CASE WHEN previous_markdown != '' THEN 1 "
                    "ELSE previous_transcript_changed END, "
                    "user_transcript_changed = CASE WHEN user_markdown != '' THEN 1 "
                    "ELSE user_transcript_changed END "
                    "WHERE meeting_id = ?",
                    (meeting_id,),
                )
                conn.execute(
                    "UPDATE meeting_note_versions SET transcript_changed = 1 WHERE meeting_id = ?",
                    (meeting_id,),
                )

        self._write(_update)

    def set_transcript_changed(self, meeting_id: str, changed: bool) -> None:
        """Set whether the current minutes still match the transcript they were built from."""
        def _update(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE meeting_notes SET transcript_changed = ? WHERE meeting_id = ?",
                (1 if changed else 0, meeting_id),
            )

        self._write(_update)

    def replace_notes_payload(self, meeting_id: str, json_payload: str) -> None:
        def _update(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE meeting_notes SET json_payload = ? WHERE meeting_id = ?",
                (json_payload, meeting_id),
            )

        self._write(_update)

    def generation_checkpoints(self, meeting_id: str, fingerprint: str) -> dict[str, str]:
        def _query(conn):
            return dict(conn.execute(
                "SELECT step_key, payload FROM meeting_generation_cache WHERE meeting_id = ? AND fingerprint = ?",
                (meeting_id, fingerprint),
            ).fetchall())
        return self._history.read(_query, default={}) or {}

    def _checkpoint_payload(self, meeting_id: str, fingerprint: str, step_key: str) -> str | None:
        def _query(conn):
            row = conn.execute(
                "SELECT payload FROM meeting_generation_cache "
                "WHERE meeting_id = ? AND fingerprint = ? AND step_key = ?",
                (meeting_id, fingerprint, step_key),
            ).fetchone()
            return str(row[0]) if row is not None and row[0] is not None else None
        return self._history.read(_query, default=None)

    def save_generation_checkpoint(
        self,
        meeting_id: str,
        fingerprint: str,
        step_key: str,
        payload: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if cancel_check is not None and cancel_check():
            return
        saved: list[bool] = []
        skipped: list[bool] = []

        def _save(conn: sqlite3.Connection) -> None:
            if cancel_check is not None and cancel_check():
                skipped.append(True)
                return
            # A deleted meeting must never be resurrected by an old worker.
            row = conn.execute("SELECT status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if row is None or row[0] == STATUS_DELETED:
                saved.append(False)
                return
            # Steps saved under an earlier fingerprint stay until the minutes are
            # saved (``clear_generation_checkpoints``): a retry that switches back
            # to the earlier model or settings can still reuse them. Only the most
            # recently used configurations are kept.
            conn.execute("INSERT OR REPLACE INTO meeting_generation_cache VALUES (?, ?, ?, ?)",
                         (meeting_id, fingerprint, step_key, payload))
            conn.execute(
                "DELETE FROM meeting_generation_cache WHERE meeting_id = ? AND fingerprint NOT IN ("
                "SELECT fingerprint FROM meeting_generation_cache WHERE meeting_id = ? "
                "GROUP BY fingerprint ORDER BY MAX(rowid) DESC LIMIT ?)",
                (meeting_id, meeting_id, _CHECKPOINT_FINGERPRINTS_KEPT),
            )
            saved.append(True)

        ticket = self._write(_save)
        if not self.flush_ticket(ticket, timeout=2.0):
            raise RuntimeError("分段进度未能保存，请重试")
        if skipped:
            return
        if not saved or (saved[0] and self._checkpoint_payload(meeting_id, fingerprint, step_key) != payload):
            raise RuntimeError("分段进度保存失败，请重试")

    def clear_generation_checkpoints(self, meeting_id: str) -> None:
        self._write(lambda conn: conn.execute("DELETE FROM meeting_generation_cache WHERE meeting_id = ?", (meeting_id,)))

    # -- minutes queue -----------------------------------------------------

    def enqueue_generation(self, meeting_id: str, template_id: str, *, priority: int,
                           enqueued_at: int | None = None,
                           include_notes: bool | None = None,
                           target_origin: str = "") -> None:
        """Queue an ended meeting. A user request replaces any earlier job for
        the meeting (failed ones included); an automatic job never displaces
        an existing one."""
        stamp = now_ms() if enqueued_at is None else int(enqueued_at)
        user = priority != QUEUE_PRIORITY_AUTO
        notes_flag = None if include_notes is None else (1 if include_notes else 0)
        clean_target = str(target_origin or "").strip()

        def _enqueue(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if row is None or row[0] not in (STATUS_ENDED, STATUS_INTERRUPTED):
                return
            conn.execute(
                f"INSERT INTO meeting_generation_queue ({_QUEUE_COLUMNS}) VALUES (?, ?, ?, ?, 0, 0, ?, '', ?, ?) "
                + ("ON CONFLICT(meeting_id) DO UPDATE SET template_id = excluded.template_id, "
                   "priority = excluded.priority, enqueued_at = excluded.enqueued_at, attempts = 0, "
                   "not_before = 0, state = excluded.state, last_error = '', "
                   "include_notes = excluded.include_notes, "
                   "target_origin = excluded.target_origin" if user else
                   "ON CONFLICT(meeting_id) DO NOTHING"),
                (meeting_id, template_id, int(priority), stamp, QUEUE_PENDING, notes_flag, clean_target),
            )

        self._write(_enqueue)

    def reschedule_generation(self, meeting_id: str, *, attempts: int, not_before: int, last_error: str) -> None:
        self._write(lambda conn: conn.execute(
            "UPDATE meeting_generation_queue SET attempts = ?, not_before = ?, last_error = ?, state = ? "
            "WHERE meeting_id = ?", (int(attempts), int(not_before), last_error, QUEUE_PENDING, meeting_id),
        ))

    def fail_generation(self, meeting_id: str, last_error: str) -> None:
        self._write(lambda conn: conn.execute(
            "UPDATE meeting_generation_queue SET state = ?, last_error = ? WHERE meeting_id = ?",
            (QUEUE_FAILED, last_error, meeting_id),
        ))

    def dequeue_generation(self, meeting_id: str) -> None:
        self._write(lambda conn: conn.execute(
            "DELETE FROM meeting_generation_queue WHERE meeting_id = ?", (meeting_id,)
        ))

    def generation_queue(self) -> list[QueuedGeneration]:
        """Every queued job, in the order they should run (failed rows included)."""
        def _q(conn: sqlite3.Connection) -> list[QueuedGeneration]:
            rows = conn.execute(
                f"SELECT {_QUEUE_COLUMNS} FROM meeting_generation_queue "
                "ORDER BY priority DESC, enqueued_at ASC, meeting_id ASC"
            ).fetchall()
            return [_row_to_queued(r) for r in rows]

        return self._history.read(_q, default=[]) or []

    def queued_generation(self, meeting_id: str) -> QueuedGeneration | None:
        def _q(conn: sqlite3.Connection) -> QueuedGeneration | None:
            row = conn.execute(
                f"SELECT {_QUEUE_COLUMNS} FROM meeting_generation_queue WHERE meeting_id = ?", (meeting_id,)
            ).fetchone()
            return _row_to_queued(row) if row else None

        return self._history.read(_q, default=None)

    def save_notes(
        self,
        meeting_id: str,
        *,
        template_id: str,
        model: str,
        json_payload: str,
        markdown: str,
        duration_ms: int = 0,
        chunked: bool = False,
        generated_at: int | None = None,
        keep_previous: bool = False,
        user_markdown: str | None = None,
    ) -> None:
        """Upsert the notes. The replaced markdown becomes ``previous_markdown``
        unless ``keep_previous`` (a re-render of the same version, e.g. after a
        speaker rename, must not push the real previous version out) or a
        protected hand-edited backup already sits in ``previous_markdown``."""
        stamp = now_ms() if generated_at is None else int(generated_at)

        def _upsert(conn: sqlite3.Connection) -> None:
            existing_row = conn.execute(
                "SELECT markdown, previous_markdown, user_edited, transcript_changed, "
                "previous_transcript_changed, previous_metadata, user_markdown "
                "FROM meeting_notes WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            preserve_prev = bool(keep_previous)
            if not preserve_prev and existing_row is not None:
                ex_user_edited = bool(existing_row[2])
                ex_prev_md = existing_row[1] or ""
                ex_user_md = existing_row[6] or ""
                if not ex_user_edited and ex_user_md and ex_prev_md:
                    try:
                        prev_meta = json.loads(existing_row[5] or "{}")
                    except (ValueError, TypeError):
                        prev_meta = {}
                    if isinstance(prev_meta, dict) and prev_meta.get("user_edited"):
                        # Keep the user's hand-edited draft in previous_markdown across
                        # multiple consecutive template trials so 恢复上一版 never loses it.
                        preserve_prev = True
            previous_metadata = json.dumps(_note_metadata(conn, meeting_id), ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO meeting_notes (
                  meeting_id, template_id, model, json_payload, markdown,
                  previous_markdown, user_edited, generated_at, duration_ms, chunked
                ) VALUES (?, ?, ?, ?, ?, '', 0, ?, ?, ?)
                ON CONFLICT(meeting_id) DO UPDATE SET
                  previous_markdown = CASE WHEN ? THEN meeting_notes.previous_markdown
                                           ELSE meeting_notes.markdown END,
                  previous_transcript_changed = CASE WHEN ? THEN meeting_notes.previous_transcript_changed
                                                     ELSE meeting_notes.transcript_changed END,
                  previous_metadata = CASE WHEN ? THEN meeting_notes.previous_metadata ELSE ? END,
                  transcript_changed = CASE WHEN ? THEN meeting_notes.transcript_changed ELSE 0 END,
                  user_markdown = COALESCE(?, meeting_notes.user_markdown),
                  template_id = excluded.template_id,
                  model = excluded.model,
                  json_payload = excluded.json_payload,
                  markdown = excluded.markdown,
                  user_edited = 0,
                  generated_at = excluded.generated_at,
                  duration_ms = excluded.duration_ms,
                  chunked = excluded.chunked
                """,
                (
                    meeting_id, template_id, model, json_payload, markdown,
                    stamp, int(duration_ms), 1 if chunked else 0,
                    1 if preserve_prev else 0,
                    1 if preserve_prev else 0,
                    1 if preserve_prev else 0, previous_metadata,
                    1 if keep_previous else 0,
                    user_markdown,
                ),
            )
            _record_note_version_row(
                conn,
                meeting_id,
                template_id=template_id,
                model=model,
                json_payload=json_payload,
                markdown=markdown,
                user_edited=False,
                generated_at=stamp,
                duration_ms=int(duration_ms),
                chunked=bool(chunked),
                in_place=bool(keep_previous),
            )

        self._write(_upsert)

    def restore_previous_notes(self, meeting_id: str) -> None:
        """Swap the current and previous markdown, so restoring twice is a no-op.

        The metadata (template, payload, and whether that version was hand
        edited) travels with each version, so a restored AI version reads
        「AI 生成」 again and can be re-rendered on a speaker rename. Rows
        written before the flag was recorded are treated as edited, which
        makes renames patch the text instead of re-rendering it.
        """

        def _swap(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT previous_metadata FROM meeting_notes WHERE meeting_id = ?", (meeting_id,)
            ).fetchone()
            if row is None:
                return
            current = _note_metadata(conn, meeting_id)
            try:
                previous = json.loads(row[0] or "{}")
            except (ValueError, TypeError):
                previous = {}
            if not isinstance(previous, dict):
                previous = {}
            restored = {key: previous.get(key, current[key]) for key in _NOTE_METADATA_COLUMNS}
            restored["user_edited"] = 1 if previous.get("user_edited", 1) else 0
            conn.execute(
                """
                UPDATE meeting_notes
                SET markdown = previous_markdown, previous_markdown = markdown,
                    transcript_changed = previous_transcript_changed,
                    previous_transcript_changed = transcript_changed,
                    template_id = ?, model = ?, json_payload = ?, generated_at = ?, duration_ms = ?, chunked = ?,
                    user_edited = ?, previous_metadata = ?
                WHERE meeting_id = ? AND previous_markdown != ''
                """,
                (*restored.values(), json.dumps(current, ensure_ascii=False), meeting_id),
            )

        self._write(_swap)

    def save_user_markdown(
        self, meeting_id: str, markdown: str, *, keep_backup: bool = False,
    ) -> None:
        """The user edited the rendered notes; keep the edit, mark it as such,
        and back up an unbacked-up initial AI draft before overwriting it."""

        def _update(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT markdown, previous_markdown, user_edited, transcript_changed "
                "FROM meeting_notes WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            stamp = now_ms()
            if row is None:
                user_meta = json.dumps(
                    {
                        "template_id": "", "model": "", "json_payload": "",
                        "generated_at": stamp, "duration_ms": 0, "chunked": 0, "user_edited": 1,
                    },
                    ensure_ascii=False,
                )
                conn.execute(
                    """
                    INSERT INTO meeting_notes (
                      meeting_id, markdown, user_edited, generated_at,
                      user_markdown, user_metadata, user_transcript_changed
                    ) VALUES (?, ?, 1, ?, ?, ?, 0)
                    """,
                    (meeting_id, markdown, stamp, markdown, user_meta),
                )
                _record_note_version_row(
                    conn,
                    meeting_id,
                    template_id="",
                    model="",
                    json_payload="",
                    markdown=markdown,
                    user_edited=True,
                    generated_at=stamp,
                    duration_ms=0,
                    chunked=False,
                )
                return

            ex_markdown, ex_prev_markdown, ex_user_edited, ex_tx_changed = (
                row[0] or "", row[1] or "", bool(row[2]), int(row[3] or 0)
            )
            current_meta = _note_metadata(conn, meeting_id)
            user_version = {**current_meta, "user_edited": 1}
            # Freeze the attribution of the hand edit in the SAME transaction.
            # Never reuse the generated version's baseline after editing its text.
            payload = current_meta.get("json_payload") or ""
            updated = None
            if not keep_backup and "_attribution_snapshot" in payload:
                rows = conn.execute(
                    "SELECT session_id, seq, created_at, raw_text, polished_text, source, duration_ms, "
                    "target_app, trigger_mode, model, speaker_id, speaker_route, captured_at, corrected_text, "
                    "speaker_locked, speaker_review FROM history WHERE session_id=? AND trigger_mode='meeting'",
                    (meeting_id,),
                )
                updated = snapshot_payload([row_to_segment(row) for row in rows], payload)
                user_version["json_payload"] = updated
            user_meta = json.dumps(user_version, ensure_ascii=False)
            # Back up the text being replaced when previous is empty, and also
            # when the current text is already a hand edit (so a second edit can
            # still restore the previous hand version). An existing AI backup is
            # left in place: 恢复上一版 keeps that older draft, and the new hand
            # edit is stored in user_markdown. keep_backup is a re-render.
            rotate = (
                (not keep_backup)
                and bool(ex_markdown)
                and ex_markdown != markdown
                and (not ex_prev_markdown or ex_user_edited)
            )
            kept_flag = ex_tx_changed if keep_backup else 0
            if rotate:
                conn.execute(
                    """
                    UPDATE meeting_notes
                    SET previous_markdown = ?,
                        previous_metadata = ?,
                        previous_transcript_changed = ?,
                        markdown = ?,
                        transcript_changed = 0,
                        user_edited = 1,
                        user_markdown = ?,
                        user_metadata = ?,
                        user_transcript_changed = 0
                    WHERE meeting_id = ?
                    """,
                    (
                        ex_markdown,
                        json.dumps(current_meta, ensure_ascii=False),
                        ex_tx_changed,
                        markdown,
                        markdown,
                        user_meta,
                        meeting_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE meeting_notes
                    SET markdown = ?,
                        transcript_changed = ?,
                        user_edited = 1,
                        user_markdown = ?,
                        user_metadata = ?,
                        user_transcript_changed = ?
                    WHERE meeting_id = ?
                    """,
                    (markdown, kept_flag, markdown, user_meta, kept_flag, meeting_id),
                )
            if updated is not None:
                conn.execute("UPDATE meeting_notes SET json_payload = ? WHERE meeting_id = ?",
                             (updated, meeting_id))
            _record_note_version_row(
                conn,
                meeting_id,
                template_id=str(user_version.get("template_id") or ""),
                model=str(user_version.get("model") or ""),
                json_payload=str(user_version.get("json_payload") or ""),
                markdown=markdown,
                user_edited=True,
                generated_at=int(user_version.get("generated_at") or stamp),
                duration_ms=int(user_version.get("duration_ms") or 0),
                chunked=bool(user_version.get("chunked")),
                transcript_changed=bool(kept_flag),
                in_place=bool(keep_backup),
            )

        self._write(_update)

    def retitle_notes_heading(self, meeting_id: str, old_titles: list[str], new_title: str) -> None:
        """Replace a leading ``# old title`` so the page header and the notes stay in sync.

        Does not mark the notes hand-edited and does not rotate the backup slot.
        """
        new = (new_title or "").strip()
        olds = {item.strip() for item in old_titles if item and item.strip() and item.strip() != new}
        if not new or not olds:
            return

        def _swap(text: str) -> str:
            lines = text.splitlines()
            for index, line in enumerate(lines):
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("# ") and stripped[2:].strip() in olds:
                    lines[index] = f"# {new}"
                    joined = "\n".join(lines)
                    if text.endswith("\n"):
                        joined += "\n"
                    return joined
                break
            return text

        def _update(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT markdown, user_markdown, json_payload FROM meeting_notes WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            if row is None:
                return
            markdown = _swap(row[0] or "")
            user_markdown = _swap(row[1] or "") if row[1] else row[1]
            payload = row[2] or ""
            new_payload = payload
            if payload:
                try:
                    data = json.loads(payload)
                except (TypeError, ValueError):
                    data = None
                if isinstance(data, dict) and str(data.get("title") or "").strip() in olds:
                    data["title"] = new
                    new_payload = json.dumps(data, ensure_ascii=False)
            if (
                markdown == (row[0] or "")
                and user_markdown == row[1]
                and new_payload == payload
            ):
                return
            conn.execute(
                "UPDATE meeting_notes SET markdown = ?, user_markdown = ?, json_payload = ? WHERE meeting_id = ?",
                (markdown, user_markdown or "", new_payload, meeting_id),
            )

        self._write(_update)

    def restore_user_markdown(self, meeting_id: str) -> None:
        """Restore the dedicated hand-edited minutes slot regardless of how many
        AI template regenerations occurred afterwards."""

        def _restore(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT markdown, user_edited, transcript_changed, "
                "user_markdown, user_metadata, user_transcript_changed "
                "FROM meeting_notes WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            if row is None or not (row[3] or ""):
                return
            cur_md, cur_edited, cur_tx_changed, user_md, raw_user_meta, user_tx_changed = (
                row[0] or "", bool(row[1]), int(row[2] or 0),
                row[3] or "", row[4] or "", int(row[5] or 0),
            )
            if cur_edited and cur_md == user_md:
                return
            current_meta = _note_metadata(conn, meeting_id)
            try:
                parsed_user_meta = json.loads(raw_user_meta or "{}")
            except (ValueError, TypeError):
                parsed_user_meta = {}
            if not isinstance(parsed_user_meta, dict):
                parsed_user_meta = {}
            restored = {key: parsed_user_meta.get(key, current_meta.get(key)) for key in _NOTE_METADATA_COLUMNS}
            restored["user_edited"] = 1
            if cur_md:
                conn.execute(
                    """
                    UPDATE meeting_notes
                    SET previous_markdown = ?,
                        previous_transcript_changed = ?,
                        previous_metadata = ?,
                        markdown = ?,
                        transcript_changed = ?,
                        template_id = ?, model = ?, json_payload = ?, generated_at = ?, duration_ms = ?, chunked = ?,
                        user_edited = ?
                    WHERE meeting_id = ?
                    """,
                    (
                        cur_md,
                        cur_tx_changed,
                        json.dumps(current_meta, ensure_ascii=False),
                        user_md,
                        user_tx_changed,
                        *restored.values(),
                        meeting_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE meeting_notes
                    SET markdown = ?,
                        transcript_changed = ?,
                        template_id = ?, model = ?, json_payload = ?, generated_at = ?, duration_ms = ?, chunked = ?,
                        user_edited = ?
                    WHERE meeting_id = ?
                    """,
                    (user_md, user_tx_changed, *restored.values(), meeting_id),
                )

        self._write(_restore)

    # -- reads -------------------------------------------------------------

    @staticmethod
    def _order_by_sql(sort_by: str, alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        created_expr = f"COALESCE(NULLIF({prefix}created_at, 0), {prefix}started_at)"
        if sort_by == SORT_STARTED_AT:
            return f"{prefix}started_at DESC, {created_expr} DESC, {prefix}rowid DESC"
        return f"{created_expr} DESC, {prefix}started_at DESC, {prefix}rowid DESC"

    def list_meetings(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        sort_by: str = SORT_RECENT,
    ) -> list[MeetingRecord]:
        order_sql = self._order_by_sql(sort_by)

        def _q(conn: sqlite3.Connection) -> list[MeetingRecord]:
            rows = conn.execute(
                f"""
                SELECT {_MEETING_COLUMNS}, capture_notice, local_only FROM meetings
                WHERE status != ?
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                (STATUS_DELETED, limit, offset),
            ).fetchall()
            return [_row_to_meeting(r) for r in rows]

        return self._history.read(_q, default=[]) or []

    def count_meetings(self) -> int:
        """Meetings the default list can show, excluding deleted rows."""

        def _q(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT COUNT(*) FROM meetings WHERE status != ?",
                (STATUS_DELETED,),
            ).fetchone()
            return int(row[0]) if row else 0

        return int(self._history.read(_q, default=0) or 0)

    def search_meetings(
        self,
        q: str,
        limit: int = 200,
        *,
        sort_by: str = SORT_RECENT,
    ) -> list[MeetingRecord]:
        raw_q = q.strip()
        if not raw_q:
            return self.list_meetings(limit=limit, sort_by=sort_by)
        q = raw_q.replace("\u200b", "").strip()
        if not q or limit <= 0:
            return []

        pattern = f"%{escape_like(q)}%"
        order_sql = self._order_by_sql(sort_by, alias="m")

        def _q(conn: sqlite3.Connection) -> list[MeetingRecord]:
            rows = conn.execute(
                f"""
                SELECT {_MEETING_COLUMNS}, capture_notice, local_only FROM meetings m
                WHERE m.status != ?
                  AND (
                    m.title LIKE ? ESCAPE '\\' OR m.participants LIKE ? ESCAPE '\\' OR m.agenda LIKE ? ESCAPE '\\'
                    OR m.notes_user LIKE ? ESCAPE '\\'
                    OR m.id IN (
                      SELECT session_id FROM history
                      WHERE trigger_mode = ?
                        AND polished_text != '\u200b'
                        AND (
                          corrected_text LIKE ? ESCAPE '\\'
                          OR (
                            corrected_text = ''
                            AND (raw_text LIKE ? ESCAPE '\\' OR polished_text LIKE ? ESCAPE '\\')
                          )
                        )
                    )
                    OR m.id IN (
                      SELECT meeting_id FROM meeting_notes
                      WHERE markdown LIKE ? ESCAPE '\\'
                         OR previous_markdown LIKE ? ESCAPE '\\'
                         OR user_markdown LIKE ? ESCAPE '\\'
                    )
                    OR m.id IN (
                      SELECT meeting_id FROM meeting_note_versions
                      WHERE markdown LIKE ? ESCAPE '\\'
                    )
                    OR m.id IN (SELECT meeting_id FROM meeting_marks WHERE note LIKE ? ESCAPE '\\')
                    OR m.id IN (
                      SELECT meeting_id FROM meeting_speakers
                      WHERE display_name LIKE ? ESCAPE '\\'
                         OR (display_name = '' AND name_locked = 0 AND suggested_name LIKE ? ESCAPE '\\')
                    )
                  )
                ORDER BY {order_sql}
                LIMIT ?
                """,
                (
                    STATUS_DELETED,
                    pattern, pattern, pattern, pattern,
                    MEETING_TRIGGER_MODE, pattern, pattern, pattern,
                    pattern, pattern, pattern, pattern, pattern,
                    pattern, pattern,
                    int(limit),
                ),
            ).fetchall()
            return [_row_to_meeting(r) for r in rows]

        return self._history.read(_q, default=[]) or []

    def get_meeting(self, meeting_id: str) -> MeetingRecord | None:
        def _q(conn: sqlite3.Connection) -> MeetingRecord | None:
            row = conn.execute(
                f"SELECT {_MEETING_COLUMNS}, capture_notice, local_only FROM meetings WHERE id = ?", (meeting_id,)
            ).fetchone()
            return _row_to_meeting(row) if row else None

        return self._history.read(_q, default=None)

    @staticmethod
    def _read_segments(conn: sqlite3.Connection, meeting_id: str) -> list[SegmentRecord]:
        rows = conn.execute(
            """
            SELECT session_id, seq, created_at, raw_text, polished_text,
                   source, duration_ms, target_app, trigger_mode, model,
                   speaker_id, speaker_route, captured_at, corrected_text, speaker_locked,
                   speaker_review, recording_key
            FROM history
            WHERE session_id = ? AND trigger_mode = ?
            ORDER BY COALESCE(display_order, seq), seq
            """,
            (meeting_id, MEETING_TRIGGER_MODE),
        ).fetchall()
        segments = [row_to_segment(r) for r in rows]
        # A save time is not a speech timestamp. Keep legacy and imported
        # paragraphs at their logical positions, sorting only timed turns.
        timed = sorted((s for s in segments if s.captured_at > 0 and s.source != IMPORT_SOURCE),
                       key=lambda s: s.captured_at)
        ordered = iter(timed)
        return [next(ordered) if s.captured_at > 0 and s.source != IMPORT_SOURCE else s for s in segments]

    def get_segments(self, meeting_id: str) -> list[SegmentRecord]:
        return self._history.read(lambda conn: self._read_segments(conn, meeting_id), default=[]) or []

    @staticmethod
    def _read_segment(conn: sqlite3.Connection, meeting_id: str, seq: int) -> SegmentRecord | None:
        row = conn.execute(
            """
            SELECT session_id, seq, created_at, raw_text, polished_text,
                   source, duration_ms, target_app, trigger_mode, model,
                   speaker_id, speaker_route, captured_at, corrected_text, speaker_locked,
                   speaker_review, recording_key
            FROM history
            WHERE session_id = ? AND seq = ? AND trigger_mode = ?
            LIMIT 1
            """,
            (meeting_id, int(seq), MEETING_TRIGGER_MODE),
        ).fetchone()
        return row_to_segment(row) if row else None

    def get_segment(self, meeting_id: str, seq: int) -> SegmentRecord | None:
        return self._history.read(lambda conn: self._read_segment(conn, meeting_id, seq), default=None)

    def speaker_has_segments(self, meeting_id: str, speaker_id: int) -> bool:
        def _q(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM history WHERE session_id = ? AND trigger_mode = ? AND speaker_id = ? LIMIT 1",
                (meeting_id, MEETING_TRIGGER_MODE, int(speaker_id)),
            ).fetchone()
            return row is not None

        return bool(self._history.read(_q, default=False))

    def has_speaker(self, meeting_id: str, speaker_id: int) -> bool:
        sid = int(speaker_id)

        def _q(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM history WHERE session_id = ? AND trigger_mode = ? AND speaker_id = ? "
                "UNION ALL "
                "SELECT 1 FROM meeting_speakers WHERE meeting_id = ? AND speaker_id = ? "
                "LIMIT 1",
                (meeting_id, MEETING_TRIGGER_MODE, sid, meeting_id, sid),
            ).fetchone()
            return row is not None

        return bool(self._history.read(_q, default=False))

    def speaker_ids_in_segments(self, meeting_id: str) -> set[int]:
        def _q(conn: sqlite3.Connection) -> set[int]:
            rows = conn.execute(
                "SELECT DISTINCT speaker_id FROM history WHERE session_id = ? AND trigger_mode = ?",
                (meeting_id, MEETING_TRIGGER_MODE),
            ).fetchall()
            return {int(r[0]) for r in rows if r[0] is not None}

        return self._history.read(_q, default=set()) or set()

    def get_marks(self, meeting_id: str) -> list[MeetingMark]:
        def _q(conn: sqlite3.Connection) -> list[MeetingMark]:
            rows = conn.execute(
                "SELECT id, meeting_id, offset_ms, note FROM meeting_marks "
                "WHERE meeting_id = ? ORDER BY offset_ms ASC",
                (meeting_id,),
            ).fetchall()
            return [MeetingMark(int(r[0]), r[1], int(r[2]), r[3] or "") for r in rows]

        return self._history.read(_q, default=[]) or []

    def get_speakers(self, meeting_id: str) -> list[MeetingSpeaker]:
        def _q(conn: sqlite3.Connection) -> list[MeetingSpeaker]:
            rows = conn.execute(
                "SELECT meeting_id, speaker_id, display_name, suggested_name, name_locked FROM meeting_speakers "
                "WHERE meeting_id = ? ORDER BY speaker_id ASC",
                (meeting_id,),
            ).fetchall()
            return [MeetingSpeaker(r[0], int(r[1]), r[2] or "", r[3] or "", bool(r[4])) for r in rows]

        return self._history.read(_q, default=[]) or []

    def list_note_versions(
        self,
        meeting_id: str,
        *,
        artifact_kind: str | None = None,
    ) -> list[NoteVersionRecord]:
        def _q(conn: sqlite3.Connection) -> list[NoteVersionRecord]:
            if artifact_kind:
                rows = conn.execute(
                    """
                    SELECT id, meeting_id, artifact_kind, template_id, model, json_payload,
                           markdown, user_edited, generated_at, duration_ms, chunked, transcript_changed
                    FROM meeting_note_versions
                    WHERE meeting_id = ? AND artifact_kind = ? AND markdown != ''
                    ORDER BY id DESC
                    """,
                    (meeting_id, artifact_kind),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, meeting_id, artifact_kind, template_id, model, json_payload,
                           markdown, user_edited, generated_at, duration_ms, chunked, transcript_changed
                    FROM meeting_note_versions
                    WHERE meeting_id = ? AND markdown != ''
                    ORDER BY id DESC
                    """,
                    (meeting_id,),
                ).fetchall()
            return [
                NoteVersionRecord(
                    id=int(r[0]),
                    meeting_id=str(r[1]),
                    artifact_kind=str(r[2] or "minutes"),
                    template_id=str(r[3] or ""),
                    model=str(r[4] or ""),
                    json_payload=str(r[5] or ""),
                    markdown=str(r[6] or ""),
                    user_edited=bool(r[7]),
                    generated_at=int(r[8] or 0),
                    duration_ms=int(r[9] or 0),
                    chunked=bool(r[10]),
                    transcript_changed=bool(r[11]),
                )
                for r in rows
            ]

        return self._history.read(_q, default=[]) or []

    def get_latest_artifact(self, meeting_id: str, artifact_kind: str) -> NoteVersionRecord | None:
        versions = self.list_note_versions(meeting_id, artifact_kind=artifact_kind)
        return versions[0] if versions else None

    def has_artifact(self, meeting_id: str, artifact_kind: str) -> bool:
        if self.get_latest_artifact(meeting_id, artifact_kind) is not None:
            return True
        notes = self.get_notes(meeting_id)
        if notes is None or not notes.markdown.strip():
            return False
        return note_artifact_kind(notes.template_id, notes.json_payload) == artifact_kind

    def activate_note_version(self, meeting_id: str, version_id: int) -> bool:
        """Load a historical ``meeting_note_versions`` row into active ``meeting_notes``."""
        applied: list[bool] = []

        def _activate(conn: sqlite3.Connection) -> None:
            vrow = conn.execute(
                """
                SELECT template_id, model, json_payload, markdown, user_edited,
                       generated_at, duration_ms, chunked, transcript_changed
                FROM meeting_note_versions
                WHERE meeting_id = ? AND id = ?
                """,
                (meeting_id, int(version_id)),
            ).fetchone()
            if vrow is None or not str(vrow[3] or "").strip():
                applied.append(False)
                return
            # Check the selected version against the current turns in the SAME
            # transaction. An archived flag can predate a split, merge or undo.
            baseline = _snapshot_rows(vrow[2])
            stale = bool(vrow[8]) if baseline is None else (
                baseline != _attribution_rows(self._read_segments(conn, meeting_id))
            )
            conn.execute(
                "UPDATE meeting_note_versions SET transcript_changed = ? WHERE id = ? AND meeting_id = ?",
                (int(stale), int(version_id), meeting_id),
            )
            current_meta = json.dumps(_note_metadata(conn, meeting_id), ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO meeting_notes (
                  meeting_id, template_id, model, json_payload, markdown,
                  previous_markdown, user_edited, generated_at, duration_ms, chunked, transcript_changed
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?)
                ON CONFLICT(meeting_id) DO UPDATE SET
                  previous_markdown = CASE WHEN meeting_notes.markdown != '' AND meeting_notes.markdown != excluded.markdown
                                           THEN meeting_notes.markdown ELSE meeting_notes.previous_markdown END,
                  previous_transcript_changed = CASE WHEN meeting_notes.markdown != '' AND meeting_notes.markdown != excluded.markdown
                                                     THEN meeting_notes.transcript_changed ELSE meeting_notes.previous_transcript_changed END,
                  previous_metadata = CASE WHEN meeting_notes.markdown != '' AND meeting_notes.markdown != excluded.markdown
                                           THEN ? ELSE meeting_notes.previous_metadata END,
                  template_id = excluded.template_id,
                  model = excluded.model,
                  json_payload = excluded.json_payload,
                  markdown = excluded.markdown,
                  user_edited = excluded.user_edited,
                  generated_at = excluded.generated_at,
                  duration_ms = excluded.duration_ms,
                  chunked = excluded.chunked,
                  transcript_changed = excluded.transcript_changed
                """,
                (
                    meeting_id,
                    str(vrow[0] or ""),
                    str(vrow[1] or ""),
                    str(vrow[2] or ""),
                    str(vrow[3] or ""),
                    1 if vrow[4] else 0,
                    int(vrow[5] or 0),
                    int(vrow[6] or 0),
                    1 if vrow[7] else 0,
                    int(stale),
                    current_meta,
                ),
            )
            applied.append(True)

        ticket = self._write(_activate)
        return self.flush_ticket(ticket, timeout=2.0) and bool(applied and applied[0])

    def get_notes(self, meeting_id: str) -> MeetingNotes | None:
        def _q(conn: sqlite3.Connection) -> MeetingNotes | None:
            r = conn.execute(
                """
                SELECT meeting_id, template_id, model, json_payload, markdown,
                       previous_markdown, user_edited, generated_at, duration_ms, chunked,
                       transcript_changed, previous_transcript_changed, previous_metadata,
                       user_markdown, user_metadata, user_transcript_changed
                FROM meeting_notes WHERE meeting_id = ?
                """,
                (meeting_id,),
            ).fetchone()
            if not r:
                return None
            return MeetingNotes(
                meeting_id=r[0],
                template_id=r[1] or "",
                model=r[2] or "",
                json_payload=r[3] or "",
                markdown=r[4] or "",
                previous_markdown=r[5] or "",
                user_edited=bool(r[6]),
                generated_at=int(r[7] or 0),
                duration_ms=int(r[8] or 0),
                chunked=bool(r[9]),
                transcript_changed=bool(r[10]),
                previous_transcript_changed=bool(r[11]),
                previous_metadata=r[12] or "",
                user_markdown=r[13] or "",
                user_metadata=r[14] or "",
                user_transcript_changed=bool(r[15]),
            )

        return self._history.read(_q, default=None)
