"""Local workspace data backup and live atomic restore (P12).

Exports and restores SayInk's local user data — non-secret configuration,
custom vocabulary, custom minutes templates, dictation history, meetings,
speaker labels, marks, minutes, and refined texts — without ever writing
plaintext API keys into the archive.
"""

from __future__ import annotations

from concurrent.futures import Future, wait
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
import zipfile

from sayink import __version__
from sayink.history_store import (
    MEETING_TRIGGER_MODE,
    _ensure_generation_queue_columns,
    _ensure_meeting_note_columns,
    _ensure_speaker_columns,
)

log = logging.getLogger("SayInk")

BACKUP_FORMAT_VERSION = 1
MAX_BACKUP_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_BACKUP_ENTRIES = 64

_RESTORE_TABLES: tuple[str, ...] = (
    "history",
    "meetings",
    "meeting_marks",
    "meeting_speakers",
    "meeting_notes",
    "meeting_note_versions",
    "meeting_generation_cache",
)


class DataBackupError(ValueError):
    """User-facing validation or I/O error during backup export or restore."""


@dataclass(frozen=True)
class BackupExportResult:
    path: Path
    history_sessions: int
    meetings_count: int
    glossary_entries: int


@dataclass(frozen=True)
class BackupRestoreResult:
    history_sessions: int
    meetings_count: int
    glossary_entries: int


def suggest_backup_filename(*, now: datetime | None = None) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"SayInk-backup-{stamp}.zip"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


# Never transfer endpoint identity, consents or machine-specific paths. Apply
# this filter in BOTH directions, including for older or manually prepared zips.
_LOCAL_PREFERENCES = {
    "auto_start", "stt.models_dir", "stt.migration_version", "appearance.listen_bar_position",
    "audio.mic_device_index", "audio.system_device_index", "update.last_check_at",
    "llm.enabled", "llm.api_url", "llm.api_key", "llm.model_name",
    "llm.proxy_mode", "llm.proxy_bypass_suffixes", "llm.confirmed_remote_hosts",
    "llm.rewrite_confirmed_origins", "meeting.model_name", "meeting.auto_generate",
    "meeting.polish_segments", "meeting.confirmed_remote_hosts", "meeting.confirmed_remote_scopes",
    "meeting.notes_choice_made", "meeting.send_user_notes", "meeting.notes_revoked_at", "meeting.batch_export_include_notes",
}


def _preference_value(default: Any, value: Any) -> Any:
    # output.follow_input_source has a tri-state default. JSON distinguishes
    # true and 1, so do not accept an integer as a boolean or vice versa.
    if default is None:
        if value is None or isinstance(value, bool):
            return value
    elif type(value) is type(default):
        return value
    raise DataBackupError("备份中的配置值类型无效。")


def _portable_preferences(raw: dict[str, Any]) -> dict[str, Any]:
    from sayink.config import DEFAULT_CONFIG

    result = {}
    for section, default in DEFAULT_CONFIG.items():
        if section in _LOCAL_PREFERENCES or section not in raw:
            continue
        value = raw[section]
        if isinstance(default, dict):
            if not isinstance(value, dict):
                raise DataBackupError("备份中的配置分组格式无效。")
            result[section] = {
                key: _preference_value(default[key], value[key]) for key in default
                if key in value and f"{section}.{key}" not in _LOCAL_PREFERENCES
            }
        else:
            result[section] = _preference_value(default, value)
    return result


def _sanitized_config_dict(config: Any) -> dict[str, Any]:
    data = _portable_preferences(config.get_all())
    data.setdefault("llm", {})["api_key"] = ""
    return data


def _snapshot_sqlite_db(db_path: Path, dest_db_path: Path) -> tuple[int, int]:
    src = sqlite3.connect(str(db_path), timeout=5.0)
    dst = sqlite3.connect(str(dest_db_path), timeout=5.0)
    try:
        src.backup(dst)
        # A backup contains content, never pending requests to execute elsewhere.
        dst.execute("PRAGMA secure_delete=ON")
        dst.execute("DELETE FROM meeting_generation_queue")
        dst.commit()
        row_s = dst.execute(
            "SELECT COUNT(DISTINCT session_id) FROM history WHERE trigger_mode != ?",
            (MEETING_TRIGGER_MODE,),
        ).fetchone()
        row_m = dst.execute(
            "SELECT COUNT(*) FROM meetings WHERE status != 'deleted'",
        ).fetchone()
        sessions = int(row_s[0]) if row_s else 0
        meetings = int(row_m[0]) if row_m else 0
        return sessions, meetings
    finally:
        dst.close()
        src.close()


def export_data_backup(
    dest_path: str | Path,
    *,
    config: Any,
    history_store: Any,
    now: datetime | None = None,
) -> BackupExportResult:
    """Write a complete, secret-free ``.zip`` backup of config and ``history.db``."""
    if history_store is None or getattr(history_store, "disabled", False):
        raise DataBackupError("历史与会议数据库当前不可用，无法导出备份。")
    db_path = Path(getattr(history_store, "db_path", ""))
    if not db_path.is_file():
        raise DataBackupError("未找到本地数据库文件，无法导出备份。")

    flush_fn = getattr(history_store, "flush", None)
    if callable(flush_fn) and not flush_fn(timeout=5.0):
        raise DataBackupError("存在尚未落盘的数据写入，请稍后重试导出。")
    save_cfg_fn = getattr(config, "save_if_dirty", None)
    if callable(save_cfg_fn):
        save_cfg_fn()

    target = Path(dest_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    cfg_dict = _sanitized_config_dict(config)
    glossary = cfg_dict.get("stt", {}).get("glossary", []) if isinstance(cfg_dict.get("stt"), dict) else []
    glossary_count = len(glossary) if isinstance(glossary, list) else 0
    cfg_bytes = json.dumps(cfg_dict, indent=2, ensure_ascii=False).encode("utf-8")

    with tempfile.TemporaryDirectory(prefix="sayink_bkp_") as tmp_dir:
        snap_path = Path(tmp_dir) / "history.db"
        sessions_count, meetings_count = _snapshot_sqlite_db(db_path, snap_path)
        db_sha = _sha256_file(snap_path)

        manifest = {
            "format": "sayink-backup",
            "format_version": BACKUP_FORMAT_VERSION,
            "app_version": __version__,
            "exported_at": (now or datetime.now()).isoformat(timespec="seconds"),
            "counts": {
                "history_sessions": sessions_count,
                "meetings": meetings_count,
                "glossary_entries": glossary_count,
            },
            "files": {
                "config.json": {"sha256": _sha256_bytes(cfg_bytes), "size": len(cfg_bytes)},
                "history.db": {"sha256": db_sha, "size": snap_path.stat().st_size},
            },
        }
        manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")

        fd, tmp_zip = tempfile.mkstemp(dir=str(target.parent), prefix="backup_", suffix=".tmp")
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("backup_manifest.json", manifest_bytes)
                zf.writestr("config.json", cfg_bytes)
                zf.write(snap_path, arcname="history.db")
            os.replace(tmp_zip, target)
        except Exception:
            try:
                os.unlink(tmp_zip)
            except OSError:
                pass
            raise

    return BackupExportResult(
        path=target,
        history_sessions=sessions_count,
        meetings_count=meetings_count,
        glossary_entries=glossary_count,
    )


def _validate_and_extract_backup(
    src_path: Path,
    work_dir: Path,
) -> tuple[dict[str, Any], Path]:
    if not src_path.is_file():
        raise DataBackupError("备份文件不存在。")
    try:
        zf = zipfile.ZipFile(src_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise DataBackupError("文件不是有效的 ZIP 备份压缩包。") from exc

    with zf:
        infos = zf.infolist()
        if not infos or len(infos) > MAX_BACKUP_ENTRIES:
            raise DataBackupError("备份包内容异常，已拒绝恢复。")
        total_bytes = 0
        names: set[str] = set()
        for info in infos:
            name = info.filename.replace("\\", "/")
            if (
                not name
                or name in names
                or name != info.filename
                or name.startswith("/")
                or ".." in name.split("/")
                or ((info.external_attr >> 16) & 0o170000) == 0o120000
            ):
                raise DataBackupError("备份包包含不安全的路径条目，已拒绝恢复。")
            total_bytes += max(0, int(info.file_size))
            if total_bytes > MAX_BACKUP_UNCOMPRESSED_BYTES:
                raise DataBackupError("备份包解压体积超过安全上限，已拒绝恢复。")
            names.add(name)

        for required in ("backup_manifest.json", "config.json", "history.db"):
            if required not in names:
                raise DataBackupError(f"备份包缺少必要文件：{required}。")

        try:
            manifest = json.loads(zf.read("backup_manifest.json").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DataBackupError("备份清单损坏，无法解析。") from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != "sayink-backup"
            or manifest.get("format_version") != BACKUP_FORMAT_VERSION
        ):
            raise DataBackupError("备份包格式不受当前版本支持。")

        files_meta = manifest.get("files")
        if not isinstance(files_meta, dict) or any(
            not isinstance(files_meta.get(name), dict) for name in ("config.json", "history.db")
        ):
            raise DataBackupError("备份包缺少文件校验信息。")

        cfg_bytes = zf.read("config.json")
        expected_cfg_sha = str((files_meta.get("config.json") or {}).get("sha256") or "")
        if not expected_cfg_sha or _sha256_bytes(cfg_bytes) != expected_cfg_sha:
            raise DataBackupError("备份包中的配置文件校验不通过，文件可能已损坏。")
        try:
            cfg_data = json.loads(cfg_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DataBackupError("备份包中的配置内容不是有效 JSON。") from exc
        if not isinstance(cfg_data, dict):
            raise DataBackupError("备份包中的配置顶层格式无效。")

        extracted_db = work_dir / "restored_history.db"
        with zf.open("history.db") as src_fh, extracted_db.open("wb") as dst_fh:
            while chunk := src_fh.read(65536):
                dst_fh.write(chunk)
        expected_db_sha = str((files_meta.get("history.db") or {}).get("sha256") or "")
        if not expected_db_sha or _sha256_file(extracted_db) != expected_db_sha:
            raise DataBackupError("备份包中的数据库校验不通过，文件可能已损坏。")

    conn = sqlite3.connect(str(extracted_db), timeout=5.0)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise DataBackupError("备份数据库未通过完整性检查。")
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not {"history", "meetings"}.issubset(tables):
            raise DataBackupError("备份数据库缺少核心历史或会议数据表。")
    except sqlite3.DatabaseError as exc:
        raise DataBackupError(f"备份数据库损坏：{exc}") from exc
    finally:
        conn.close()

    return cfg_data, extracted_db


def _load_source_table_payloads(src_db: Path) -> tuple[dict[str, tuple[list[str], list[tuple[Any, ...]]]], int, int]:
    conn = sqlite3.connect(str(src_db), timeout=5.0)
    try:
        present_tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        payloads: dict[str, tuple[list[str], list[tuple[Any, ...]]]] = {}
        for table in _RESTORE_TABLES:
            if table not in present_tables:
                continue
            cursor = conn.execute(f"SELECT * FROM {table}")
            cols = [column[0] for column in cursor.description]
            payloads[table] = (cols, cursor.fetchall())
        required = {
            "history": {"session_id", "seq", "created_at", "raw_text", "trigger_mode"},
            "meetings": {"id", "title", "started_at", "status"},
        }
        if any(not keys.issubset(payloads[table][0]) for table, keys in required.items()):
            raise DataBackupError("备份数据库缺少必要字段，已取消恢复。")
        row_s = conn.execute(
            "SELECT COUNT(DISTINCT session_id) FROM history WHERE trigger_mode != ?",
            (MEETING_TRIGGER_MODE,),
        ).fetchone()
        row_m = conn.execute(
            "SELECT COUNT(*) FROM meetings WHERE status != 'deleted'",
        ).fetchone()
        return payloads, (int(row_s[0]) if row_s else 0), (int(row_m[0]) if row_m else 0)
    finally:
        conn.close()


def restore_data_backup(
    src_path: str | Path,
    *,
    config: Any,
    history_store: Any,
) -> BackupRestoreResult:
    """Import content and portable preferences without inheriting AI authorization."""
    if history_store is None or getattr(history_store, "disabled", False):
        raise DataBackupError("历史与会议数据库当前不可用，无法执行恢复。")

    try:
        with tempfile.TemporaryDirectory(prefix="sayink_rst_") as tmp_dir:
            cfg_data, extracted_db = _validate_and_extract_backup(Path(src_path), Path(tmp_dir))
            payloads, sessions_count, meetings_count = _load_source_table_payloads(extracted_db)
    except (sqlite3.DatabaseError, zipfile.BadZipFile, RuntimeError) as exc:
        raise DataBackupError("备份文件损坏或无法读取，未执行恢复。") from exc

    preferences = _portable_preferences(cfg_data)
    if not history_store.flush(timeout=5.0):
        raise DataBackupError("存在尚未保存的本机数据，请稍后重试。")
    # A timed-out writer must never commit later after we have reported failure.
    commit_gate: Future[None] = Future()

    def _replace_all(conn: sqlite3.Connection) -> None:
        if commit_gate.cancelled():
            return
        _ensure_speaker_columns(conn)
        _ensure_meeting_note_columns(conn)
        _ensure_generation_queue_columns(conn)
        conn.execute("DELETE FROM meeting_generation_queue")
        for table in reversed(_RESTORE_TABLES):
            conn.execute(f"DELETE FROM {table}")
        for table in _RESTORE_TABLES:
            if table not in payloads:
                continue
            src_cols, rows = payloads[table]
            if not rows:
                continue
            dst_cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            shared_indices = [idx for idx, col in enumerate(src_cols) if col in dst_cols]
            if not shared_indices:
                raise DataBackupError("备份数据库的字段不兼容。")
            shared_cols = [src_cols[idx] for idx in shared_indices]
            placeholders = ", ".join("?" for _ in shared_cols)
            col_sql = ", ".join(shared_cols)
            projected = [tuple(row[idx] for idx in shared_indices) for row in rows]
            conn.executemany(
                f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                projected,
            )
        # Backfill version archive if restoring an older backup that lacked meeting_note_versions.
        _ensure_meeting_note_columns(conn)
        # Mark any interrupted live meetings from the backup snapshot cleanly.
        conn.execute(
            "UPDATE meetings SET status = 'interrupted', ended_at = COALESCE(ended_at, started_at) "
            "WHERE status = 'live'"
        )
        if not commit_gate.set_running_or_notify_cancel():
            raise TimeoutError("本机数据恢复已取消")

    try:
        with config.restoring_preferences(preferences):
            def _committed() -> None:
                if commit_gate.running():
                    commit_gate.set_result(None)

            ticket = history_store.enqueue_write(_replace_all, after_commit=_committed)
            ok = history_store.flush_ticket(ticket, timeout=10.0)
            if not ok and not commit_gate.cancel():
                # The callback already handed off to SQLite commit. Wait for its
                # actual outcome before deciding whether to revert preferences.
                while not commit_gate.done() and not history_store.is_ticket_failed(ticket):
                    wait([commit_gate], timeout=0.1)
                ok = commit_gate.done()
            if not ok:
                raise DataBackupError("写入本地数据库失败，恢复已取消。")
    except OSError as exc:
        raise DataBackupError(str(exc)) from exc

    glossary = config.get("stt.glossary", [])
    glossary_count = len(glossary) if isinstance(glossary, list) else 0
    return BackupRestoreResult(
        history_sessions=sessions_count,
        meetings_count=meetings_count,
        glossary_entries=glossary_count,
    )
