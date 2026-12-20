"""Local voice-history store: SQLite + single background writer thread."""

from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
_SUPPRESSED_POLISHED_MARKER = "\u200b"
_MAX_TRACKED_FAILED_TICKETS = 512

_DDL = """
CREATE TABLE IF NOT EXISTS history (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT    NOT NULL,
  seq           INTEGER NOT NULL,
  created_at    INTEGER NOT NULL,
  raw_text      TEXT    NOT NULL DEFAULT '',
  polished_text TEXT    NOT NULL DEFAULT '',
  source        TEXT    NOT NULL DEFAULT '',
  duration_ms   INTEGER NOT NULL DEFAULT 0,
  target_app    TEXT    NOT NULL DEFAULT '',
  trigger_mode  TEXT    NOT NULL DEFAULT '',
  model         TEXT    NOT NULL DEFAULT '',
  speaker_id    INTEGER NOT NULL DEFAULT 0,
  speaker_route TEXT    NOT NULL DEFAULT '',
  captured_at   INTEGER NOT NULL DEFAULT 0,
  corrected_text TEXT NOT NULL DEFAULT '',
  speaker_review TEXT NOT NULL DEFAULT '',
  recording_key TEXT NOT NULL DEFAULT '',
  display_order INTEGER,
  speaker_locked INTEGER NOT NULL DEFAULT 0
);
DROP INDEX IF EXISTS idx_history_session;
CREATE INDEX IF NOT EXISTS idx_history_session_seq ON history(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_history_created ON history(created_at);

-- Meetings (docs/meeting-notes-design.md §5.2). Transcript rows stay in
-- ``history`` with session_id = meetings.id and trigger_mode = 'meeting'.
CREATE TABLE IF NOT EXISTS meetings (
  id            TEXT PRIMARY KEY,
  title         TEXT NOT NULL DEFAULT '',
  participants  TEXT NOT NULL DEFAULT '',
  agenda        TEXT NOT NULL DEFAULT '',
  notes_user    TEXT NOT NULL DEFAULT '',
  source        TEXT NOT NULL DEFAULT '',
  model_id      TEXT NOT NULL DEFAULT '',
  vad           TEXT NOT NULL DEFAULT '',
  glossary      TEXT NOT NULL DEFAULT '',
  started_at    INTEGER NOT NULL,
  ended_at      INTEGER,
  status        TEXT NOT NULL DEFAULT 'live',
  deleted_at    INTEGER,
  audio_path    TEXT NOT NULL DEFAULT '',
  capture_notice TEXT NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL DEFAULT 0,
  local_only    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_meetings_started ON meetings(started_at);
CREATE TABLE IF NOT EXISTS meeting_marks (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  meeting_id TEXT    NOT NULL,
  offset_ms  INTEGER NOT NULL,
  note       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_meeting_marks_meeting_offset ON meeting_marks(meeting_id, offset_ms);
CREATE TABLE IF NOT EXISTS meeting_speakers (
  meeting_id     TEXT    NOT NULL,
  speaker_id     INTEGER NOT NULL,
  display_name   TEXT    NOT NULL DEFAULT '',
  suggested_name TEXT    NOT NULL DEFAULT '',
  name_locked    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (meeting_id, speaker_id)
);
CREATE TABLE IF NOT EXISTS meeting_notes (
  meeting_id        TEXT PRIMARY KEY,
  template_id       TEXT    NOT NULL DEFAULT '',
  model             TEXT    NOT NULL DEFAULT '',
  json_payload      TEXT    NOT NULL DEFAULT '',
  markdown          TEXT    NOT NULL DEFAULT '',
  previous_markdown TEXT    NOT NULL DEFAULT '',
  user_edited       INTEGER NOT NULL DEFAULT 0,
  generated_at      INTEGER NOT NULL DEFAULT 0,
  duration_ms       INTEGER NOT NULL DEFAULT 0,
  chunked           INTEGER NOT NULL DEFAULT 0,
  transcript_changed INTEGER NOT NULL DEFAULT 0,
  previous_transcript_changed INTEGER NOT NULL DEFAULT 0,
  previous_metadata TEXT NOT NULL DEFAULT '',
  user_markdown     TEXT NOT NULL DEFAULT '',
  user_metadata     TEXT NOT NULL DEFAULT '',
  user_transcript_changed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meeting_note_versions (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  meeting_id         TEXT    NOT NULL,
  artifact_kind      TEXT    NOT NULL DEFAULT 'minutes',
  template_id        TEXT    NOT NULL DEFAULT '',
  model              TEXT    NOT NULL DEFAULT '',
  json_payload       TEXT    NOT NULL DEFAULT '',
  markdown           TEXT    NOT NULL DEFAULT '',
  user_edited        INTEGER NOT NULL DEFAULT 0,
  generated_at       INTEGER NOT NULL DEFAULT 0,
  duration_ms        INTEGER NOT NULL DEFAULT 0,
  chunked            INTEGER NOT NULL DEFAULT 0,
  transcript_changed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_meeting_note_versions_lookup
  ON meeting_note_versions(meeting_id, artifact_kind, id DESC);
CREATE TABLE IF NOT EXISTS meeting_generation_cache (
  meeting_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  step_key TEXT NOT NULL,
  payload TEXT NOT NULL,
  PRIMARY KEY (meeting_id, fingerprint, step_key)
);
-- Minutes jobs waiting, running or failed; a row outlives a restart so the
-- job resumes (docs/meeting-generation-reliability.md「排队与自动生成」).
CREATE TABLE IF NOT EXISTS meeting_generation_queue (
  meeting_id    TEXT PRIMARY KEY,
  template_id   TEXT    NOT NULL DEFAULT '',
  priority      INTEGER NOT NULL DEFAULT 0,
  enqueued_at   INTEGER NOT NULL DEFAULT 0,
  attempts      INTEGER NOT NULL DEFAULT 0,
  not_before    INTEGER NOT NULL DEFAULT 0,
  state         TEXT    NOT NULL DEFAULT 'pending',
  last_error    TEXT    NOT NULL DEFAULT '',
  include_notes INTEGER,
  target_origin TEXT    NOT NULL DEFAULT ''
);
"""

# Sessions that belong to a meeting are kept out of the dictation history
# list and never touched by retention cleanup (the meeting page owns them).
_PROTECTED_SESSIONS_SQL = "SELECT id FROM meetings WHERE status != 'deleted'"
MEETING_TRIGGER_MODE = "meeting"


def _ensure_speaker_columns(conn: sqlite3.Connection) -> None:
    """Add columns on databases created before continuous diarization / meetings."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(history)")}
    if "speaker_id" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN speaker_id INTEGER NOT NULL DEFAULT 0")
    if "speaker_route" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN speaker_route TEXT NOT NULL DEFAULT ''")
    if "captured_at" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN captured_at INTEGER NOT NULL DEFAULT 0")
    if "corrected_text" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN corrected_text TEXT NOT NULL DEFAULT ''")
    if "speaker_locked" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN speaker_locked INTEGER NOT NULL DEFAULT 0")
    if "display_order" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN display_order INTEGER")
    if "recording_key" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN recording_key TEXT NOT NULL DEFAULT ''")
    if "speaker_review" not in present:
        conn.execute("ALTER TABLE history ADD COLUMN speaker_review TEXT NOT NULL DEFAULT ''")


def _ensure_meeting_note_columns(conn: sqlite3.Connection) -> None:
    meeting_columns = {row[1] for row in conn.execute("PRAGMA table_info(meetings)")}
    if meeting_columns and "audio_path" not in meeting_columns:
        conn.execute("ALTER TABLE meetings ADD COLUMN audio_path TEXT NOT NULL DEFAULT ''")
    if meeting_columns and "capture_notice" not in meeting_columns:
        conn.execute("ALTER TABLE meetings ADD COLUMN capture_notice TEXT NOT NULL DEFAULT ''")
    if meeting_columns and "created_at" not in meeting_columns:
        conn.execute("ALTER TABLE meetings ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
    if meeting_columns and "local_only" not in meeting_columns:
        conn.execute("ALTER TABLE meetings ADD COLUMN local_only INTEGER NOT NULL DEFAULT 0")
    if meeting_columns:
        conn.execute("UPDATE meetings SET created_at = started_at WHERE created_at = 0 AND started_at > 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meetings_created ON meetings(created_at)")
    speaker_columns = {row[1] for row in conn.execute("PRAGMA table_info(meeting_speakers)")}
    if speaker_columns and "name_locked" not in speaker_columns:
        conn.execute("ALTER TABLE meeting_speakers ADD COLUMN name_locked INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE meeting_speakers SET name_locked = 1 WHERE display_name != ''")
    present = {row[1] for row in conn.execute("PRAGMA table_info(meeting_notes)")}
    if not present:
        return
    for name in ("transcript_changed", "previous_transcript_changed", "user_transcript_changed"):
        if name not in present:
            conn.execute(f"ALTER TABLE meeting_notes ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    for name in ("previous_metadata", "user_markdown", "user_metadata"):
        if name not in present:
            conn.execute(f"ALTER TABLE meeting_notes ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        UPDATE meeting_notes
        SET user_markdown = markdown,
            user_transcript_changed = transcript_changed
        WHERE user_edited = 1
          AND markdown != ''
          AND (user_markdown IS NULL OR user_markdown = '')
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meeting_note_versions (
          id                 INTEGER PRIMARY KEY AUTOINCREMENT,
          meeting_id         TEXT    NOT NULL,
          artifact_kind      TEXT    NOT NULL DEFAULT 'minutes',
          template_id        TEXT    NOT NULL DEFAULT '',
          model              TEXT    NOT NULL DEFAULT '',
          json_payload       TEXT    NOT NULL DEFAULT '',
          markdown           TEXT    NOT NULL DEFAULT '',
          user_edited        INTEGER NOT NULL DEFAULT 0,
          generated_at       INTEGER NOT NULL DEFAULT 0,
          duration_ms        INTEGER NOT NULL DEFAULT 0,
          chunked            INTEGER NOT NULL DEFAULT 0,
          transcript_changed INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_meeting_note_versions_lookup "
        "ON meeting_note_versions(meeting_id, artifact_kind, id DESC)"
    )
    conn.execute(
        """
        INSERT INTO meeting_note_versions (
          meeting_id, artifact_kind, template_id, model, json_payload, markdown,
          user_edited, generated_at, duration_ms, chunked, transcript_changed
        )
        SELECT
          n.meeting_id,
          CASE WHEN n.template_id = 'refine' OR n.json_payload LIKE '%"kind": "refine"%' OR n.json_payload LIKE '%"kind":"refine"%'
               THEN 'refine' ELSE 'minutes' END,
          n.template_id, n.model, n.json_payload, n.markdown,
          n.user_edited, n.generated_at, n.duration_ms, n.chunked, n.transcript_changed
        FROM meeting_notes n
        WHERE n.markdown != ''
          AND NOT EXISTS (
            SELECT 1 FROM meeting_note_versions v WHERE v.meeting_id = n.meeting_id
          )
        """
    )


def _ensure_generation_queue_columns(conn: sqlite3.Connection) -> None:
    present = {row[1] for row in conn.execute("PRAGMA table_info(meeting_generation_queue)")}
    if present and "include_notes" not in present:
        conn.execute("ALTER TABLE meeting_generation_queue ADD COLUMN include_notes INTEGER")
    if present and "target_origin" not in present:
        conn.execute("ALTER TABLE meeting_generation_queue ADD COLUMN target_origin TEXT NOT NULL DEFAULT ''")


_PAGED_SESSION_SUMMARY_SQL = """
WITH paged AS (
  SELECT
    h.session_id,
    MIN(CASE WHEN h.captured_at > 0 THEN h.captured_at ELSE h.created_at END) AS session_created,
    COUNT(*) AS segment_count,
    MIN(NULLIF(h.speaker_id, 0)) < MAX(h.speaker_id) AS has_speaker_labels
  FROM history h
  WHERE h.trigger_mode != ?
  GROUP BY h.session_id
  ORDER BY session_created DESC
  LIMIT ? OFFSET ?
),
ranked AS (
  SELECT
    h.session_id,
    h.source,
    h.target_app,
    CASE WHEN h.polished_text != '' THEN h.polished_text ELSE h.raw_text END AS eff_text,
    h.polished_text,
    ROW_NUMBER() OVER (PARTITION BY h.session_id ORDER BY h.seq ASC, h.id ASC) AS rn_all,
    ROW_NUMBER() OVER (
      PARTITION BY h.session_id, (h.target_app != '')
      ORDER BY h.seq ASC, h.id ASC
    ) AS rn_app,
    ROW_NUMBER() OVER (
      PARTITION BY h.session_id, (h.polished_text != ?)
      ORDER BY h.seq ASC, h.id ASC
    ) AS rn_vis
  FROM history h
  INNER JOIN paged p ON p.session_id = h.session_id
)
SELECT
  p.session_id,
  p.session_created,
  p.segment_count,
  COALESCE(MAX(CASE WHEN r.rn_all = 1 THEN r.source END), '') AS source,
  COALESCE(MAX(CASE WHEN r.target_app != '' AND r.rn_app = 1 THEN r.target_app END), '') AS target_app,
  COALESCE(
    MAX(CASE WHEN r.polished_text != ? AND r.rn_vis = 1 THEN r.eff_text END),
    ''
  ) AS preview,
  p.has_speaker_labels
FROM paged p
LEFT JOIN ranked r ON r.session_id = p.session_id
GROUP BY p.session_id, p.session_created, p.segment_count
ORDER BY p.session_created DESC
"""


@dataclass(frozen=True)
class SegmentRecord:
    session_id: str
    seq: int
    created_at: int
    raw_text: str = ""
    polished_text: str = ""
    source: str = ""
    duration_ms: int = 0
    target_app: str = ""
    trigger_mode: str = ""
    model: str = ""
    speaker_id: int = 0
    speaker_route: str = ""
    # Wall-clock ms when the segment's speech started (0 for rows written by
    # older versions, which only know when recognition finished).
    captured_at: int = 0
    # A manual meeting correction; empty means use the untouched ASR text.
    corrected_text: str = ""
    speaker_locked: bool = False
    # Comma-separated review tokens: adjusted, overlap, unlearnable.
    speaker_review: str = ""
    recording_key: str = ""


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    created_at: int
    segment_count: int
    source: str
    target_app: str
    preview: str
    has_speaker_labels: bool = False


def row_to_segment(r: tuple) -> SegmentRecord:
    return SegmentRecord(
        session_id=r[0],
        seq=r[1],
        created_at=r[2],
        raw_text=r[3],
        polished_text=r[4],
        source=r[5],
        duration_ms=r[6],
        target_app=r[7],
        trigger_mode=r[8],
        model=r[9],
        speaker_id=int(r[10] or 0),
        speaker_route=r[11] or "",
        captured_at=int(r[12] or 0) if len(r) > 12 else 0,
        corrected_text=(r[13] or "") if len(r) > 13 else "",
        speaker_locked=bool(r[14]) if len(r) > 14 else False,
        speaker_review=(r[15] or "") if len(r) > 15 else "",
        recording_key=(r[16] or "") if len(r) > 16 else "",
    )


def _rows_to_summaries(rows: list[tuple]) -> list[SessionSummary]:
    return [
        SessionSummary(
            session_id=r[0],
            created_at=r[1],
            segment_count=r[2],
            source=r[3] or "",
            target_app=r[4] or "",
            preview=r[5] or "",
            has_speaker_labels=bool(r[6]),
        )
        for r in rows
    ]


DISABLED_NOTICE = "历史记录数据库无法打开，本次运行不会保存转写历史。"
RECOVERED_NOTICE = "历史记录数据库已损坏，原文件已备份为 {name}，已重新建库（之前的记录不会显示）。"
WRITE_FAILED_NOTICE = "历史记录保存失败，最近的转写可能未写入本机历史。"
DELETE_FAILED_NOTICE = "历史记录删除或清理失败，相关记录可能仍保留在本机。"


# How long a reader / writer waits on a locked database before giving up.
BUSY_TIMEOUT_MS = 5000
# Exiting waits this long for queued history writes; the writer is a daemon
# thread, so anything still pending after that is lost.
CLOSE_TIMEOUT_SEC = 10.0


def escape_like(text: str) -> str:
    """Make ``%`` and ``_`` literal in a LIKE pattern (searching 100% or a_b)."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_corruption_error(exc: BaseException) -> bool:
    """SQLITE_CORRUPT / SQLITE_NOTADB surface as a bare ``sqlite3.DatabaseError``.

    Locked, read-only or unopenable files raise ``OperationalError`` instead and
    must not be quarantined: the file itself is fine.
    """
    if type(exc) is sqlite3.DatabaseError:
        return True
    msg = str(exc).lower()
    return "not a database" in msg or "malformed" in msg


def _enable_secure_delete(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA secure_delete=FAST;")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA secure_delete=ON;")


class HistoryStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.disabled = False
        # Non-empty when init hit a problem the user should hear about once.
        self.startup_notice = ""
        self._queue: queue.Queue[Any] = queue.Queue()
        self._stop = object()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._writer_done = threading.Event()
        self._init_error: BaseException | None = None
        self._committed_callbacks: list[Callable[[], None]] = []
        self._failed_callbacks: list[Callable[[str], None]] = []
        self._ticket_settled_callback: Callable[[int, bool, str], None] | None = None
        self._segment_calibrator: Callable[[SegmentRecord], SegmentRecord] | None = None
        self._state_lock = threading.Lock()
        self._fail_lock = self._state_lock
        self._next_op_ticket = 1
        self._last_processed_ticket = 0
        self._last_failed_ticket = 0
        self._failed_tickets: OrderedDict[int, None] = OrderedDict()
        self._evicted_failed_watermark = 0
        self._unobserved_failed_tickets: OrderedDict[int, None] = OrderedDict()
        self._unobserved_overflow = False
        self._session_write_failures: OrderedDict[str, int] = OrderedDict()
        self._write_failures = 0
        self._unflushed_failures = 0
        self._closed = False
        self._read_local = threading.local()
        self._read_lock = threading.Lock()
        self._read_conns: dict[int, sqlite3.Connection] = {}
        self._read_conn_threads: dict[int, weakref.ReferenceType[threading.Thread]] = {}

        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._bootstrap_schema()
            except sqlite3.DatabaseError as exc:
                if not (_is_corruption_error(exc) and self.db_path.is_file()):
                    raise
                backup = self._quarantine_corrupt_db()
                if backup is None:
                    raise
                logger.warning(
                    "HistoryStore database corrupt (%s); moved to %s and recreated",
                    exc, backup.name,
                )
                self._bootstrap_schema()
                self.startup_notice = RECOVERED_NOTICE.format(name=backup.name)
        except Exception:
            logger.exception("HistoryStore init failed; disabling history")
            self._disable()
            return

        self._thread = threading.Thread(
            target=self._writer_loop, name="HistoryStoreWriter", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            logger.error("HistoryStore writer thread failed to start")
            self._disable()
            return
        if self._init_error is not None:
            logger.error(
                "HistoryStore writer connection failed; disabling history",
                exc_info=self._init_error,
            )
            self._disable()

    def _bootstrap_schema(self) -> None:
        # Bootstrap schema on a short-lived connection, then hand exclusive
        # write ownership to the daemon writer thread. The connection must be
        # closed explicitly (``with`` only commits) or Windows keeps the file
        # locked and a corrupt database could not be renamed afterwards.
        conn = sqlite3.connect(self.db_path, timeout=BUSY_TIMEOUT_MS / 1000)
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
            conn.execute("PRAGMA journal_mode=WAL;")
            _enable_secure_delete(conn)
            current_version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            conn.executescript(_DDL)
            _ensure_speaker_columns(conn)
            _ensure_meeting_note_columns(conn)
            _ensure_generation_queue_columns(conn)
            if current_version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION};")
            conn.commit()
        finally:
            conn.close()

    @property
    def recovery_dir(self) -> Path:
        return self.db_path.parent / "audio-recovery"

    def _quarantine_corrupt_db(self) -> Path | None:
        """Rename ``history.db`` (plus WAL/SHM side files) like config does for
        a corrupt ``config.json``, so the data is kept for manual recovery."""
        self._close_read_connections()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = self.db_path.with_name(f"{self.db_path.stem}.corrupt-{stamp}{self.db_path.suffix}")
        seq = 1
        while backup.exists():
            backup = self.db_path.with_name(
                f"{self.db_path.stem}.corrupt-{stamp}-{seq}{self.db_path.suffix}"
            )
            seq += 1
        try:
            self.db_path.replace(backup)
        except OSError:
            logger.exception("HistoryStore could not back up corrupt database")
            return None
        moved_sides: list[tuple[Path, Path]] = []
        for suffix in ("-wal", "-shm"):
            side = self.db_path.with_name(self.db_path.name + suffix)
            if side.exists():
                side_backup = backup.with_name(backup.name + suffix)
                try:
                    side.replace(side_backup)
                    moved_sides.append((side, side_backup))
                except OSError:
                    logger.error(
                        "HistoryStore could not move %s; aborting recreate so stale WAL/SHM is not replayed",
                        side.name,
                        exc_info=True,
                    )
                    for orig_side, moved_side in reversed(moved_sides):
                        try:
                            moved_side.replace(orig_side)
                        except OSError:
                            pass
                    try:
                        backup.replace(self.db_path)
                    except OSError:
                        pass
                    return None
        return backup

    def _disable(self) -> None:
        self._close_read_connections()
        with self._state_lock:
            self.disabled = True
            self.startup_notice = DISABLED_NOTICE
            if self._thread is None:
                self._writer_done.set()
            self._queue.put(self._stop)

    def add_committed_callback(self, callback: Callable[[], None]) -> None:
        self._committed_callbacks.append(callback)

    def remove_committed_callback(self, callback: Callable[[], None]) -> None:
        try:
            self._committed_callbacks.remove(callback)
        except ValueError:
            pass

    def add_failed_callback(self, callback: Callable[[str], None]) -> None:
        """Called from the writer thread with a user-facing message when a
        queued write could not be committed."""
        self._failed_callbacks.append(callback)

    def set_ticket_settled_callback(
        self, cb: Callable[[int, bool, str], None] | None
    ) -> None:
        """Register an async callback ``cb(ticket, ok, error_msg)`` invoked from the
        writer thread whenever an ``enqueue`` insert operation settles."""
        with self._state_lock:
            self._ticket_settled_callback = cb

    def _notify_ticket_settled(self, ticket: int, ok: bool, error_msg: str = "") -> None:
        with self._state_lock:
            cb = self._ticket_settled_callback
        if cb is None or ticket <= 0:
            return
        try:
            cb(int(ticket), bool(ok), str(error_msg or ""))
        except Exception:
            logger.exception("HistoryStore ticket settled callback failed")

    def _notify_committed(self) -> None:
        for callback in list(self._committed_callbacks):
            try:
                callback()
            except Exception:
                logger.exception("HistoryStore committed callback failed")

    def _notify_failed(self, message: str) -> None:
        for callback in list(self._failed_callbacks):
            try:
                callback(message)
            except Exception:
                logger.exception("HistoryStore failed callback failed")

    def set_segment_calibrator(
        self, calibrator: Callable[[SegmentRecord], SegmentRecord] | None
    ) -> None:
        """Optional hook (registered by MeetingController) to calibrate segment
        wall-clock timestamps against active meeting pause intervals."""
        self._segment_calibrator = calibrator

    def _increment_session_failure_locked(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if not sid:
            return
        self._session_write_failures[sid] = self._session_write_failures.get(sid, 0) + 1
        self._session_write_failures.move_to_end(sid)
        while len(self._session_write_failures) > _MAX_TRACKED_FAILED_TICKETS:
            self._session_write_failures.popitem(last=False)

    def get_session_write_failures(self, session_id: str) -> int:
        """Return un-cleared write failure count for ``session_id`` (unaffected by ``flush()``)."""
        sid = str(session_id or "").strip()
        if not sid:
            return 0
        with self._state_lock:
            return int(self._session_write_failures.get(sid, 0))

    def clear_session_write_failures(self, session_id: str) -> None:
        """Clear tracked write failure count for ``session_id``."""
        sid = str(session_id or "").strip()
        if not sid:
            return
        with self._state_lock:
            self._session_write_failures.pop(sid, None)

    def is_ticket_failed(self, ticket: int) -> bool:
        """Return True if processed ``ticket`` failed (unaffected by unscoped ``flush()``)."""
        if ticket <= 0:
            return True
        with self._state_lock:
            return self._is_ticket_failed_locked(int(ticket))

    def _enqueue_op(self, op: str, payload: Any) -> int:
        with self._state_lock:
            if self.disabled or self._closed or self._thread is None:
                return 0
            ticket = self._next_op_ticket
            self._next_op_ticket += 1
            self._queue.put((op, payload, ticket))
            return ticket

    def enqueue(
        self,
        record: SegmentRecord,
        *,
        deduplicate_session_seq: bool = False,
    ) -> int:
        if self.disabled or self._closed:
            if record.session_id:
                with self._state_lock:
                    self._increment_session_failure_locked(record.session_id)
            return 0
        calibrator = self._segment_calibrator
        if calibrator is not None and record.trigger_mode == MEETING_TRIGGER_MODE:
            try:
                record = calibrator(record)
            except Exception:
                logger.exception("HistoryStore segment calibrator failed")
        ticket = self._enqueue_op("insert", (record, bool(deduplicate_session_seq)))
        if ticket == 0 and record.session_id:
            with self._state_lock:
                self._increment_session_failure_locked(record.session_id)
        return ticket

    def enqueue_delete_sessions(self, session_ids: list[str]) -> int:
        if session_ids and not self.disabled and not self._closed:
            try:
                if self.recovery_dir.is_dir():
                    import sayink.audio_recovery  # noqa: F401
            except Exception:
                pass
        return self._enqueue_op("delete_sessions", list(session_ids))

    def enqueue_delete_all(self) -> int:
        return self._enqueue_op("delete_all", None)

    def enqueue_cleanup(
        self,
        retention_days: int,
        max_entries: int,
        active_session_id: str | None,
    ) -> int:
        return self._enqueue_op(
            "cleanup", (retention_days, max_entries, active_session_id)
        )

    def enqueue_write(
        self,
        fn: Callable[[sqlite3.Connection], None],
        *,
        failure_notice: str = WRITE_FAILED_NOTICE,
        after_commit: Callable[[], None] | None = None,
        after_fail: Callable[[], None] | None = None,
    ) -> int:
        """Run ``fn(conn)`` on the single writer thread (meeting tables etc.).

        ``fn`` must not commit; the writer commits after it returns and rolls
        back if it raises. Keeps the "one writer" invariant for everything
        stored in ``history.db``.
        ``after_commit`` runs on the writer only after a successful commit.
        ``after_fail`` runs on the writer after rollback when the write fails.
        """
        return self._enqueue_op("write", (fn, failure_notice, after_commit, after_fail))

    @staticmethod
    def _row_filter(trigger_mode: str | None, respect_locks: bool) -> tuple[str, tuple]:
        """Extra ``WHERE`` terms shared by the two relabel passes: meetings
        restrict to their own rows and never move a user-locked segment."""
        sql, params = "", ()
        if trigger_mode is not None:
            sql += " AND trigger_mode = ?"
            params += (trigger_mode,)
        if respect_locks:
            sql += " AND speaker_locked = 0"
        return sql, params

    def relabel_session_speakers(
        self,
        session_id: str,
        mapping: dict[int, int],
        *,
        trigger_mode: str | None = None,
        respect_locks: bool = False,
        failure_notice: str = WRITE_FAILED_NOTICE,
    ) -> int:
        """Renumber speakers of one session after a re-clustering pass
        (``{old_id: new_id}``); used by meetings and continuous dictation."""
        if not mapping or not session_id:
            return 0
        extra_sql, extra = self._row_filter(trigger_mode, respect_locks)
        pairs = [(int(new), session_id, int(old), *extra) for old, new in mapping.items() if old != new]
        if not pairs:
            return 0

        def _relabel(conn: sqlite3.Connection) -> None:
            # Two passes through a temporary offset so a→b, b→a does not collide.
            conn.executemany(
                "UPDATE history SET speaker_id = -(? + 1) WHERE session_id = ? AND speaker_id = ?" + extra_sql,
                pairs,
            )
            conn.execute(
                "UPDATE history SET speaker_id = -speaker_id - 1 WHERE session_id = ? AND speaker_id < 0" + extra_sql,
                (session_id, *extra),
            )

        return self.enqueue_write(_relabel, failure_notice=failure_notice)

    def relabel_session_segments(
        self,
        session_id: str,
        assignments: dict[int, int],
        *,
        trigger_mode: str | None = None,
        failure_notice: str = WRITE_FAILED_NOTICE,
        mark_review: str = "",
    ) -> int:
        """Apply a per-segment speaker re-assignment ``{seq: speaker_id}`` to
        one session after the end-of-session clustering pass. Rows the user
        locked keep their speaker."""
        if not assignments or not session_id:
            return 0
        extra_sql, extra = self._row_filter(trigger_mode, respect_locks=False)
        token = str(mark_review or "").strip()
        if token:
            rows = [
                (int(speaker_id), token, token, token, session_id, int(seq), int(speaker_id), *extra)
                for seq, speaker_id in assignments.items()
            ]

            def _relabel_marked(conn: sqlite3.Connection) -> None:
                conn.executemany(
                    "UPDATE history SET speaker_id = ?, "
                    "speaker_review = CASE "
                    "WHEN speaker_review = '' THEN ? "
                    "WHEN instr(',' || speaker_review || ',', ',' || ? || ',') > 0 THEN speaker_review "
                    "ELSE speaker_review || ',' || ? END "
                    "WHERE session_id = ? AND seq = ? AND speaker_locked = 0 AND speaker_id != ?"
                    + extra_sql,
                    rows,
                )

            return self.enqueue_write(_relabel_marked, failure_notice=failure_notice)
        rows = [(int(speaker_id), session_id, int(seq), int(speaker_id), *extra)
                for seq, speaker_id in assignments.items()]

        def _relabel(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "UPDATE history SET speaker_id = ? "
                "WHERE session_id = ? AND seq = ? AND speaker_locked = 0 AND speaker_id != ?" + extra_sql,
                rows,
            )

        return self.enqueue_write(_relabel, failure_notice=failure_notice)

    def enqueue_update_raw(
        self,
        session_id: str,
        raw_by_seq: dict[int, str],
        *,
        failure_notice: str = WRITE_FAILED_NOTICE,
    ) -> int:
        """Update ``raw_text`` for ``seq`` rows in ``session_id``.

        Rows whose raw text actually changed have any stale ``polished_text`` /
        ``corrected_text`` cleared so list summaries, exports, and meeting promotion
        never read an outdated number or phrase from an earlier polish pass.
        """
        if self.disabled or self._closed or not session_id or not raw_by_seq:
            return 0
        suppressed_rows: list[tuple[str, str, int]] = []
        updated_rows: list[tuple[str, str, str, str, int]] = []
        for seq, val in raw_by_seq.items():
            text = str(val)
            if text == _SUPPRESSED_POLISHED_MARKER:
                suppressed_rows.append((_SUPPRESSED_POLISHED_MARKER, session_id, int(seq)))
            else:
                updated_rows.append((text, text, text, session_id, int(seq)))

        def _update(conn: sqlite3.Connection) -> None:
            if suppressed_rows:
                conn.executemany(
                    "UPDATE history SET raw_text = '', polished_text = ?, corrected_text = '' "
                    "WHERE session_id = ? AND seq = ?",
                    suppressed_rows,
                )
            if updated_rows:
                conn.executemany(
                    "UPDATE history SET "
                    "polished_text = CASE WHEN raw_text != ? THEN '' ELSE polished_text END, "
                    "corrected_text = CASE WHEN raw_text != ? THEN '' ELSE corrected_text END, "
                    "raw_text = ? "
                    "WHERE session_id = ? AND seq = ?",
                    updated_rows,
                )

        return self.enqueue_write(_update, failure_notice=failure_notice)

    def enqueue_update_polished(
        self,
        session_id: str,
        polished_by_seq: dict[int, str],
        *,
        failure_notice: str = WRITE_FAILED_NOTICE,
    ) -> int:
        """Update ``polished_text`` and ``corrected_text`` for specified ``seq`` rows
        in ``session_id`` without touching ``raw_text``."""
        if self.disabled or self._closed or not session_id or not polished_by_seq:
            return 0
        rows = [
            (str(text), str(text), session_id, int(seq))
            for seq, text in polished_by_seq.items()
        ]

        def _update(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "UPDATE history SET polished_text = ?, corrected_text = ? WHERE session_id = ? AND seq = ?",
                rows,
            )

        return self.enqueue_write(_update, failure_notice=failure_notice)

    def enqueue_merge_sessions(
        self,
        target_session_id: str,
        session_ids: list[str],
        *,
        failure_notice: str = WRITE_FAILED_NOTICE,
    ) -> int:
        """Merge non-meeting segments of ``session_ids`` into ``target_session_id``
        in chronological order ``(created_at ASC, seq ASC, id ASC)`` and
        resequence ``seq`` to ``0..N-1``."""
        if self.disabled or self._closed or not target_session_id:
            return 0
        ids = list(dict.fromkeys(s for s in session_ids if s))
        if len(ids) < 2:
            return 0
        if target_session_id not in ids:
            ids.insert(0, target_session_id)

        def _merge(conn: sqlite3.Connection) -> None:
            placeholders = ",".join("?" for _ in ids)
            ordered_rows = conn.execute(
                f"""
                SELECT id, session_id, speaker_id FROM history
                WHERE session_id IN ({placeholders})
                  AND trigger_mode != ?
                ORDER BY created_at ASC, seq ASC, id ASC
                """,
                (*ids, MEETING_TRIGGER_MODE),
            ).fetchall()
            if not ordered_rows:
                return
            speaker_map: dict[tuple[str, int], int] = {}
            next_sid = 1
            updates: list[tuple[str, int, int, int]] = []
            for new_seq, (row_id, orig_session_id, raw_sid) in enumerate(ordered_rows):
                old_sid = int(raw_sid or 0)
                if old_sid > 0:
                    key = (str(orig_session_id), old_sid)
                    if key not in speaker_map:
                        speaker_map[key] = next_sid
                        next_sid += 1
                    new_sid = speaker_map[key]
                else:
                    new_sid = 0
                updates.append((target_session_id, new_seq, new_sid, int(row_id)))
            conn.executemany(
                "UPDATE history SET session_id = ?, seq = ?, speaker_id = ? WHERE id = ?",
                updates,
            )

        return self.enqueue_write(_merge, failure_notice=failure_notice)

    def _is_ticket_failed_locked(self, ticket: int) -> bool:
        return ticket <= self._evicted_failed_watermark or ticket in self._failed_tickets

    def _any_ticket_failed_in_range_locked(self, low: int, high: int) -> bool:
        if low > high:
            return False
        if self._evicted_failed_watermark >= low:
            return True
        return any(low <= t <= high for t in self._failed_tickets)

    def _ack_observed_ticket_locked(self, ticket: int) -> None:
        self._unobserved_failed_tickets.pop(ticket, None)
        self._unflushed_failures = len(self._unobserved_failed_tickets) + (
            1 if self._unobserved_overflow else 0
        )

    def _ack_observed_range_locked(self, low: int, high: int) -> None:
        if low <= high and self._unobserved_failed_tickets:
            for t in [k for k in self._unobserved_failed_tickets if low <= k <= high]:
                self._unobserved_failed_tickets.pop(t, None)
            self._unflushed_failures = len(self._unobserved_failed_tickets) + (
                1 if self._unobserved_overflow else 0
            )

    def _consume_unobserved_failures_locked(self) -> bool:
        ok = not self._unobserved_failed_tickets and not self._unobserved_overflow
        self._unobserved_failed_tickets.clear()
        self._unobserved_overflow = False
        self._unflushed_failures = 0
        return ok

    def flush_ticket(self, ticket: int, timeout: float | None = None) -> bool:
        """Wait for ``ticket`` and return True iff that operation committed cleanly.

        Non-destructive on ``_failed_tickets``: querying ``ticket`` never clears
        failure state for ``ticket`` or any other ticketed caller, while marking
        ``ticket`` observed for unscoped ``flush()``.
        """
        effective_timeout = CLOSE_TIMEOUT_SEC if timeout is None else float(timeout)
        self._reap_dead_read_connections()
        if ticket <= 0 or self.disabled:
            return False
        done: threading.Event | None = None
        result_box = [False]
        wait_writer = False
        with self._state_lock:
            if self.disabled or ticket >= self._next_op_ticket:
                return False
            if self._last_processed_ticket >= ticket:
                self._ack_observed_ticket_locked(ticket)
                return not self._is_ticket_failed_locked(ticket)
            if self._closed or self._thread is None:
                wait_writer = not self._writer_done.is_set()
            else:
                done = threading.Event()
                self._queue.put(("barrier", (done, result_box, ("exact", ticket))))
        if done is not None:
            if not done.wait(timeout=effective_timeout):
                return False
            self._reap_dead_read_connections()
            return bool(result_box[0])
        if wait_writer:
            self._writer_done.wait(timeout=effective_timeout)
        self._reap_dead_read_connections()
        with self._state_lock:
            if self.disabled or self._last_processed_ticket < ticket:
                return False
            self._ack_observed_ticket_locked(ticket)
            return not self._is_ticket_failed_locked(ticket)

    def flush(
        self,
        timeout: float = CLOSE_TIMEOUT_SEC,
        *,
        since_ticket: int | None = None,
    ) -> bool:
        """Block until every write queued before this call has been applied.

        Readers use a separate connection; a caller that reads right after
        enqueueing (meeting end → render transcript) needs this barrier.
        When ``since_ticket`` is given, returns True iff ``since_ticket`` is a
        valid processed ticket and no operation queued in ``[since_ticket, now]``
        failed (non-destructively); otherwise returns True iff no unobserved
        failure occurred since the previous unscoped barrier.
        """
        self._reap_dead_read_connections()
        if since_ticket is not None:
            if since_ticket <= 0 or self.disabled:
                return False
            done: threading.Event | None = None
            result_box = [False]
            wait_writer = False
            with self._state_lock:
                upper_ticket = self._next_op_ticket - 1
                if self.disabled or since_ticket > upper_ticket:
                    return False
                if self._last_processed_ticket >= upper_ticket:
                    self._ack_observed_range_locked(since_ticket, upper_ticket)
                    return not self._any_ticket_failed_in_range_locked(since_ticket, upper_ticket)
                if self._closed or self._thread is None:
                    wait_writer = not self._writer_done.is_set()
                else:
                    done = threading.Event()
                    self._queue.put(("barrier", (done, result_box, ("since", since_ticket, upper_ticket))))
            if done is not None:
                if not done.wait(timeout=timeout):
                    return False
                self._reap_dead_read_connections()
                return bool(result_box[0])
            if wait_writer:
                self._writer_done.wait(timeout=timeout)
            self._reap_dead_read_connections()
            with self._state_lock:
                if self.disabled or self._last_processed_ticket < upper_ticket:
                    return False
                self._ack_observed_range_locked(since_ticket, upper_ticket)
                return not self._any_ticket_failed_in_range_locked(since_ticket, upper_ticket)

        if self.disabled:
            return True
        done = None
        result_box = [True]
        wait_writer = False
        with self._state_lock:
            if self.disabled:
                return True
            upper_ticket = self._next_op_ticket - 1
            if self._closed or self._thread is None:
                if self._last_processed_ticket >= upper_ticket:
                    return self._consume_unobserved_failures_locked()
                wait_writer = not self._writer_done.is_set()
            else:
                done = threading.Event()
                self._queue.put(("barrier", (done, result_box, None)))
        if done is not None:
            if not done.wait(timeout=timeout):
                return False
            self._reap_dead_read_connections()
            return bool(result_box[0])
        if wait_writer:
            self._writer_done.wait(timeout=timeout)
        self._reap_dead_read_connections()
        with self._state_lock:
            if self._last_processed_ticket < upper_ticket:
                return False
            return self._consume_unobserved_failures_locked()

    def read(self, fn: Callable[[sqlite3.Connection], Any], default: Any = None) -> Any:
        """Run ``fn(conn)`` on a cached thread-local read-only connection."""
        if self.disabled:
            return default
        try:
            with self._read_conn() as conn:
                return fn(conn)
        except Exception:
            logger.exception("HistoryStore read failed")
            return default

    def close(self, timeout: float = CLOSE_TIMEOUT_SEC) -> None:
        with self._state_lock:
            self._closed = True
            thread = self._thread
            self._thread = None
            pending = 0
            if not self.disabled and thread is not None:
                pending = self._queue.qsize()
                self._queue.put(self._stop)
        self._close_read_connections()
        if self.disabled or thread is None:
            return
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(
                "HistoryStore writer did not finish within %.1fs (%d writes were queued); "
                "leaving connection with writer thread",
                timeout, pending,
            )
        self._close_read_connections()

    def list_sessions(self, limit: int = 50, offset: int = 0) -> list[SessionSummary]:
        if self.disabled:
            return []
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    _PAGED_SESSION_SUMMARY_SQL,
                    (
                        MEETING_TRIGGER_MODE,
                        limit,
                        offset,
                        _SUPPRESSED_POLISHED_MARKER,
                        _SUPPRESSED_POLISHED_MARKER,
                    ),
                ).fetchall()
            return _rows_to_summaries(rows)
        except Exception:
            logger.exception("HistoryStore list_sessions failed")
            return []

    def search_sessions(
        self,
        q: str,
        limit: int | None = None,
        *,
        prefer_raw: bool | None = None,
        include_raw: bool | None = None,
    ) -> list[SessionSummary]:
        """Newest-first sessions whose text contains ``q``.

        ``limit`` bounds the result like ``list_sessions`` does: the history
        page renders a widget per row, so a common word matching thousands of
        sessions must not be rendered in one go.
        Suppressed ``\\u200b`` rows and stale ``raw_text`` superseded by user
        edits (``corrected_text != ''``) are never matched unless ``prefer_raw=True``.
        """
        if self.disabled or not q or q == _SUPPRESSED_POLISHED_MARKER:
            return []
        cleaned_q = q.replace(_SUPPRESSED_POLISHED_MARKER, "")
        if not cleaned_q:
            return []
        pattern = f"%{escape_like(cleaned_q)}%"
        if prefer_raw is True:
            match_cte = """
                SELECT session_id, seq, raw_text AS matched_text
                FROM history
                WHERE trigger_mode != ?
                  AND polished_text != ?
                  AND raw_text LIKE ? ESCAPE '\\'
            """
            params: tuple[Any, ...] = (MEETING_TRIGGER_MODE, _SUPPRESSED_POLISHED_MARKER, pattern)
        elif prefer_raw is False or include_raw is False:
            match_cte = """
                SELECT session_id, seq,
                       CASE WHEN corrected_text != '' THEN corrected_text
                            WHEN polished_text != '' THEN polished_text
                            ELSE raw_text END AS matched_text
                FROM history
                WHERE trigger_mode != ?
                  AND polished_text != ?
                  AND (CASE WHEN corrected_text != '' THEN corrected_text
                            WHEN polished_text != '' THEN polished_text
                            ELSE raw_text END) LIKE ? ESCAPE '\\'
            """
            params = (MEETING_TRIGGER_MODE, _SUPPRESSED_POLISHED_MARKER, pattern)
        else:
            match_cte = """
                SELECT session_id, seq,
                       CASE WHEN corrected_text != '' THEN corrected_text
                            WHEN polished_text LIKE ? ESCAPE '\\' THEN polished_text
                            ELSE raw_text END AS matched_text
                FROM history
                WHERE trigger_mode != ?
                  AND polished_text != ?
                  AND (
                    corrected_text LIKE ? ESCAPE '\\'
                    OR (corrected_text = '' AND (raw_text LIKE ? ESCAPE '\\' OR polished_text LIKE ? ESCAPE '\\'))
                  )
            """
            params = (pattern, MEETING_TRIGGER_MODE, _SUPPRESSED_POLISHED_MARKER, pattern, pattern, pattern)
        params += (MEETING_TRIGGER_MODE,)
        limit_sql = ""
        if limit is not None:
            limit_sql = "LIMIT ?"
            params += (max(0, int(limit)),)
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    f"""
                    WITH matching AS (
                        {match_cte}
                    )
                    SELECT summaries.session_id,
                           summaries.session_created,
                           summaries.segment_count,
                           (SELECT source FROM history h2
                            WHERE h2.session_id = summaries.session_id
                            ORDER BY h2.seq ASC LIMIT 1) AS source,
                           COALESCE(
                             (SELECT target_app FROM history h2
                              WHERE h2.session_id = summaries.session_id AND h2.target_app != ''
                              ORDER BY h2.seq ASC, h2.id ASC LIMIT 1),
                             ''
                           ) AS target_app,
                           (SELECT matched_text FROM matching m
                            WHERE m.session_id = summaries.session_id
                            ORDER BY m.seq LIMIT 1),
                           summaries.has_speaker_labels
                    FROM (
                        SELECT
                            h.session_id,
                            MIN(CASE WHEN h.captured_at > 0 THEN h.captured_at ELSE h.created_at END) AS session_created,
                            COUNT(*) AS segment_count,
                            MIN(NULLIF(h.speaker_id, 0)) < MAX(h.speaker_id) AS has_speaker_labels
                        FROM history h
                        WHERE h.trigger_mode != ?
                          AND h.session_id IN (SELECT session_id FROM matching)
                        GROUP BY h.session_id
                        ORDER BY session_created DESC
                        {limit_sql}
                    ) summaries
                    ORDER BY summaries.session_created DESC
                    """,
                    params,
                ).fetchall()
            return _rows_to_summaries(rows)
        except Exception:
            logger.exception("HistoryStore search_sessions failed")
            return []

    def count_sessions(self) -> int | None:
        """Count all dictation sessions, including those outside the loaded page."""
        if self.disabled:
            return None
        try:
            with self._read_conn() as conn:
                return conn.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM history WHERE trigger_mode != ?",
                    (MEETING_TRIGGER_MODE,),
                ).fetchone()[0]
        except Exception:
            logger.exception("HistoryStore count_sessions failed")
            return None

    def get_session_segments(self, session_id: str) -> list[SegmentRecord]:
        if self.disabled:
            return []
        try:
            with self._read_conn() as conn:
                rows = conn.execute(
                    """
                    SELECT session_id, seq, created_at, raw_text, polished_text,
                           source, duration_ms, target_app, trigger_mode, model,
                           speaker_id, speaker_route, captured_at, corrected_text, speaker_locked,
                           speaker_review, recording_key
                    FROM history
                    WHERE session_id = ?
                    ORDER BY seq ASC
                    """,
                    (session_id,),
                ).fetchall()
            return [row_to_segment(r) for r in rows]
        except Exception:
            logger.exception("HistoryStore get_session_segments failed")
            return []

    def _reap_dead_read_connections(self) -> int:
        """Close cached read-only connections owned by threads that have exited."""
        dead_conns: list[sqlite3.Connection] = []
        with self._read_lock:
            for conn_id, thread_ref in list(self._read_conn_threads.items()):
                owner = thread_ref()
                if owner is None or not owner.is_alive():
                    self._read_conn_threads.pop(conn_id, None)
                    conn = self._read_conns.pop(conn_id, None)
                    if conn is not None:
                        dead_conns.append(conn)
        for conn in dead_conns:
            try:
                conn.close()
            except Exception:
                logger.debug("HistoryStore dead-thread read connection close ignored", exc_info=True)
        return len(dead_conns)

    def _close_conn_quietly(self, conn: sqlite3.Connection) -> None:
        with self._read_lock:
            self._read_conns.pop(id(conn), None)
            self._read_conn_threads.pop(id(conn), None)
        try:
            conn.close()
        except Exception:
            logger.debug("HistoryStore read connection close ignored", exc_info=True)

    def _close_read_connections(self) -> None:
        self._read_local.entry = None
        with self._read_lock:
            conns = list(self._read_conns.values())
            self._read_conns.clear()
            self._read_conn_threads.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                logger.debug("HistoryStore read connection close ignored", exc_info=True)

    @contextmanager
    def _read_conn(self):
        self._reap_dead_read_connections()
        if self._closed or self._thread is None:
            conn = self._readonly_conn()
            try:
                yield conn
            finally:
                self._close_conn_quietly(conn)
            return
        key = str(self.db_path)
        entry = getattr(self._read_local, "entry", None)
        conn: sqlite3.Connection | None = None
        if entry is not None and entry[0] == key:
            candidate = entry[1]
            with self._read_lock:
                if id(candidate) in self._read_conns:
                    conn = candidate
        if conn is None:
            conn = self._readonly_conn()
            if self._closed:
                try:
                    yield conn
                finally:
                    self._close_conn_quietly(conn)
                return
            self._read_local.entry = (key, conn)
        try:
            yield conn
        except sqlite3.DatabaseError:
            if getattr(self._read_local, "entry", None) == (key, conn):
                self._read_local.entry = None
            self._close_conn_quietly(conn)
            raise
        finally:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass

    def _readonly_conn(self) -> sqlite3.Connection:
        self._reap_dead_read_connections()
        # Read-only URI connection (WAL allows concurrent readers).
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000)
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
            conn.execute("PRAGMA query_only=ON;")
        except Exception:
            conn.close()
            raise
        owner_ref = weakref.ref(threading.current_thread())
        with self._read_lock:
            if not self._closed:
                self._read_conns[id(conn)] = conn
                self._read_conn_threads[id(conn)] = owner_ref
        return conn

    def _writer_loop(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            try:
                # Writer thread exclusively owns this connection for its lifetime.
                conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000)
                conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                _enable_secure_delete(conn)
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self._init_error = exc
                self._ready.set()
                return
            self._ready.set()

            try:
                while True:
                    item = self._queue.get()
                    if item is self._stop:
                        while True:
                            try:
                                more = self._queue.get_nowait()
                            except queue.Empty:
                                break
                            if more is self._stop:
                                continue
                            self._dispatch(conn, more)
                        try:
                            conn.execute("PRAGMA optimize;")
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                        except Exception:
                            logger.debug("HistoryStore shutdown WAL checkpoint skipped", exc_info=True)
                        return
                    self._dispatch(conn, item)
            finally:
                try:
                    conn.close()
                except Exception:
                    logger.exception("HistoryStore writer connection close failed")
        finally:
            self._writer_done.set()

    def _mark_ticket_processed(self, ticket: int) -> None:
        if ticket <= 0:
            return
        with self._state_lock:
            if ticket > self._last_processed_ticket:
                self._last_processed_ticket = ticket

    def _record_write_failure(self, ticket: int = 0, *, session_id: str = "") -> None:
        with self._state_lock:
            self._write_failures += 1
            self._increment_session_failure_locked(session_id)
            if ticket <= 0:
                ticket = self._next_op_ticket
                self._next_op_ticket += 1
            self._last_failed_ticket = max(self._last_failed_ticket, ticket)
            if ticket > self._last_processed_ticket:
                self._last_processed_ticket = ticket
            self._failed_tickets[ticket] = None
            self._failed_tickets.move_to_end(ticket)
            while len(self._failed_tickets) > _MAX_TRACKED_FAILED_TICKETS:
                evicted_ticket, _ = self._failed_tickets.popitem(last=False)
                if evicted_ticket > self._evicted_failed_watermark:
                    self._evicted_failed_watermark = evicted_ticket
            self._unobserved_failed_tickets[ticket] = None
            self._unobserved_failed_tickets.move_to_end(ticket)
            while len(self._unobserved_failed_tickets) > _MAX_TRACKED_FAILED_TICKETS:
                self._unobserved_failed_tickets.popitem(last=False)
                self._unobserved_overflow = True
            self._unflushed_failures = len(self._unobserved_failed_tickets) + (
                1 if self._unobserved_overflow else 0
            )

    def _dispatch(self, conn: sqlite3.Connection, item: Any) -> None:
        op = ""
        ticket = 0
        insert_session_id = ""
        try:
            if isinstance(item, tuple) and len(item) == 3:
                op, payload, ticket = item
            else:
                op, payload = item
            if op == "insert":
                if isinstance(payload, tuple) and len(payload) == 2:
                    rec, dedup = payload
                else:
                    rec, dedup = payload, False
                insert_session_id = getattr(rec, "session_id", "") or ""
                self._do_insert(conn, rec, deduplicate_session_seq=bool(dedup))
            elif op == "delete_sessions":
                self._do_delete_sessions(conn, payload)
            elif op == "delete_all":
                self._do_delete_all(conn)
            elif op == "cleanup":
                retention_days, max_entries, active_session_id = payload
                self._do_cleanup(conn, retention_days, max_entries, active_session_id)
            elif op == "barrier":
                mode: Any = None
                if isinstance(payload, tuple) and len(payload) == 3:
                    done_evt, result_box, mode = payload
                elif isinstance(payload, tuple) and len(payload) == 2:
                    done_evt, result_box = payload
                else:
                    done_evt, result_box = payload, None
                with self._state_lock:
                    if mode is None:
                        ok = self._consume_unobserved_failures_locked()
                    elif isinstance(mode, tuple) and len(mode) == 2 and mode[0] == "exact":
                        target_ticket = int(mode[1])
                        if self._last_processed_ticket >= target_ticket:
                            self._ack_observed_ticket_locked(target_ticket)
                            ok = not self._is_ticket_failed_locked(target_ticket)
                        else:
                            ok = False
                    elif isinstance(mode, tuple) and len(mode) == 3 and mode[0] == "since":
                        low_t, high_t = int(mode[1]), int(mode[2])
                        if self._last_processed_ticket >= high_t:
                            self._ack_observed_range_locked(low_t, high_t)
                            ok = not self._any_ticket_failed_in_range_locked(low_t, high_t)
                        else:
                            ok = False
                    else:
                        since_t = int(mode)
                        upper_t = self._last_processed_ticket
                        if since_t > 0 and upper_t >= since_t:
                            self._ack_observed_range_locked(since_t, upper_t)
                            ok = not self._any_ticket_failed_in_range_locked(since_t, upper_t)
                        else:
                            ok = False
                if result_box is not None:
                    result_box[0] = ok
                done_evt.set()
                return
            elif op == "write":
                fn, notice, after_commit, after_fail = payload
                try:
                    fn(conn)
                    conn.commit()
                except Exception:
                    logger.exception("HistoryStore custom write failed")
                    try:
                        conn.rollback()
                    except Exception:
                        logger.exception("HistoryStore rollback after custom write failed")
                    if after_fail is not None:
                        try:
                            after_fail()
                        except Exception:
                            logger.exception("HistoryStore post-failure restore failed")
                    self._record_write_failure(ticket)
                    self._notify_failed(notice)
                    return
                if after_commit is not None:
                    try:
                        after_commit()
                    except Exception:
                        logger.exception("HistoryStore post-commit cleanup failed")
            else:
                self._mark_ticket_processed(ticket)
                return
            self._mark_ticket_processed(ticket)
            if op == "insert":
                self._notify_ticket_settled(ticket, True, "")
            self._notify_committed()
        except Exception:
            logger.exception("HistoryStore writer op failed")
            try:
                conn.rollback()
            except Exception:
                logger.exception("HistoryStore rollback after writer failure failed")
            self._record_write_failure(ticket, session_id=insert_session_id)
            err_notice = WRITE_FAILED_NOTICE if op == "insert" else DELETE_FAILED_NOTICE
            if op == "insert":
                self._notify_ticket_settled(ticket, False, err_notice)
            self._notify_failed(err_notice)

    def _do_insert(
        self,
        conn: sqlite3.Connection,
        record: SegmentRecord,
        *,
        deduplicate_session_seq: bool = False,
    ) -> None:
        started = time.monotonic()
        values = (
            record.session_id,
            record.seq,
            record.created_at,
            record.raw_text,
            record.polished_text,
            record.source,
            record.duration_ms,
            record.target_app,
            record.trigger_mode,
            record.model,
            int(record.speaker_id),
            record.speaker_route or "",
            int(record.captured_at or 0),
            record.corrected_text,
            int(record.speaker_locked),
            record.speaker_review or "",
            record.recording_key or "",
        )
        if deduplicate_session_seq and record.session_id and record.seq is not None:
            conn.execute(
                """
                INSERT INTO history (
                  session_id, seq, created_at, raw_text, polished_text,
                  source, duration_ms, target_app, trigger_mode, model,
                  speaker_id, speaker_route, captured_at, corrected_text, speaker_locked,
                  speaker_review, recording_key
                )
                SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                  SELECT 1 FROM history WHERE session_id = ? AND seq = ?
                )
                """,
                (*values, record.session_id, int(record.seq)),
            )
        else:
            conn.execute(
                """
                INSERT INTO history (
                  session_id, seq, created_at, raw_text, polished_text,
                  source, duration_ms, target_app, trigger_mode, model,
                  speaker_id, speaker_route, captured_at, corrected_text, speaker_locked,
                  speaker_review, recording_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
        conn.commit()
        if record.trigger_mode == MEETING_TRIGGER_MODE:
            logger.info("会议段 %s 写入事务完成，用时 %.0fms", record.seq, (time.monotonic() - started) * 1000)

    def _cleanup_session_recovery_audio(self, session_ids: list[str]) -> None:
        ids = list(dict.fromkeys(str(s or "").strip() for s in session_ids if s))
        if not ids:
            return
        try:
            recovery_root = self.recovery_dir
            if not recovery_root.is_dir() or recovery_root.is_symlink():
                return
            if not any(recovery_root.iterdir()):
                return
            from sayink.audio_recovery import delete_sessions_recovery_files

            delete_sessions_recovery_files(ids, base_dir=recovery_root)
        except OSError:
            pass

    def _do_delete_sessions(self, conn: sqlite3.Connection, session_ids: list[str]) -> None:
        if not session_ids:
            return
        # Meeting transcripts share this table. A history delete must not orphan
        # a meeting by removing its rows, even if a caller passes the meeting id.
        eligible: list[str] = []
        for start in range(0, len(session_ids), 500):
            chunk = session_ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            protected = {
                r[0]
                for r in conn.execute(
                    f"SELECT id FROM meetings WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
            }
            eligible.extend(sid for sid in chunk if sid not in protected)
            conn.execute(
                f"""
                DELETE FROM history
                WHERE session_id IN ({placeholders})
                  AND trigger_mode != ?
                  AND session_id NOT IN ({_PROTECTED_SESSIONS_SQL})
                """,
                (*chunk, MEETING_TRIGGER_MODE),
            )
        conn.commit()
        self._cleanup_session_recovery_audio(eligible)

    def _do_delete_all(self, conn: sqlite3.Connection) -> None:
        # 「清空历史」 is the dictation history's button; meetings have their own
        # delete action on the meeting page.
        deleted_ids = [
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT session_id FROM history "
                f"WHERE trigger_mode != ? AND session_id NOT IN ({_PROTECTED_SESSIONS_SQL})",
                (MEETING_TRIGGER_MODE,),
            ).fetchall()
        ]
        conn.execute(
            f"DELETE FROM history WHERE trigger_mode != ? AND session_id NOT IN ({_PROTECTED_SESSIONS_SQL})",
            (MEETING_TRIGGER_MODE,),
        )
        conn.commit()
        try:
            conn.execute("VACUUM;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            logger.debug("HistoryStore post-delete_all VACUUM skipped", exc_info=True)
        self._cleanup_session_recovery_audio(deleted_ids)

    def _do_cleanup(
        self,
        conn: sqlite3.Connection,
        retention_days: int,
        max_entries: int,
        active_session_id: str | None,
    ) -> None:
        purged_ids: list[str] = []
        if retention_days > 0:
            cutoff_ms = int(time.time() * 1000 - retention_days * 86_400_000)
            rows = conn.execute(
                f"""
                SELECT session_id
                FROM history
                WHERE trigger_mode != ?
                  AND session_id NOT IN ({_PROTECTED_SESSIONS_SQL})
                GROUP BY session_id
                HAVING MIN(created_at) < ?
                """,
                (MEETING_TRIGGER_MODE, cutoff_ms),
            ).fetchall()
            to_delete = [r[0] for r in rows if r[0] != active_session_id]
            if to_delete:
                self._delete_sessions(conn, to_delete)
                purged_ids.extend(to_delete)

        if max_entries > 0:
            # One pass: drop the oldest sessions beyond the cap. The active
            # session is kept even when that leaves the table briefly over the cap.
            rows = conn.execute(
                f"""
                SELECT session_id
                FROM history
                WHERE trigger_mode != ?
                  AND session_id NOT IN ({_PROTECTED_SESSIONS_SQL})
                GROUP BY session_id
                ORDER BY MIN(created_at) ASC
                """,
                (MEETING_TRIGGER_MODE,),
            ).fetchall()
            session_ids = [r[0] for r in rows]
            overflow = len(session_ids) - max_entries
            if overflow > 0:
                victims = [s for s in session_ids if s != active_session_id][:overflow]
                if victims:
                    self._delete_sessions(conn, victims)
                    purged_ids.extend(victims)

        if purged_ids:
            conn.commit()
            self._cleanup_session_recovery_audio(purged_ids)
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        except Exception:
            logger.debug("HistoryStore passive WAL checkpoint skipped", exc_info=True)

    def _delete_sessions(self, conn: sqlite3.Connection, session_ids: list[str]) -> None:
        # SQLite binds at most 32766 variables. Delete in chunks within caller's transaction.
        for start in range(0, len(session_ids), 500):
            chunk = session_ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(
                f"DELETE FROM history WHERE session_id IN ({placeholders}) AND trigger_mode != ?",
                (*chunk, MEETING_TRIGGER_MODE),
            )
