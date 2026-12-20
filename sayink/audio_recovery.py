"""Opt-in local float32 recording journal, independent of VAD and ASR.

The capture thread never waits for storage. A bounded writer queue reports a
failure instead of silently discarding blocks. Files have no mutable WAV header,
so even an interrupted final write can be exported up to the last whole sample.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import threading
import time
import wave
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import tempfile
from uuid import uuid4

import numpy as np

from sayink.audio_utils import TARGET_SAMPLE_RATE

MAX_RECOVERY_BYTES = 5 * 1024**3
MIN_FREE_BYTES = 128 * 1024**2
# Leave this much free inside the cap after a cleanup so the next minutes of
# audio do not immediately hit the ceiling again. Tests pass a tiny cap, so
# the real 256 MB reserve shrinks with the cap.
QUOTA_HEADROOM_BYTES = 256 * 1024**2
RETENTION_SECONDS = 7 * 86400
MEETING_AUDIO_RETENTION_OPTIONS = (0, 7, 30, 90)
# Super-aged incomplete crash fragments are cleaned up after 30 days, and
# fragments older than 24h are eligible for rolling quota eviction so
# abandoned fragments can never permanently lock out future recordings while
# fresh (<24h) crash recordings remain untouched.
INCOMPLETE_RETENTION_SECONDS = 30 * 86400
INCOMPLETE_QUOTA_GRACE_SECONDS = 24 * 3600


def normalize_meeting_audio_retention_days(value: object) -> int:
    """Return ``0`` (long-term retention until meeting deletion) or a positive day count."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 0
    return days if days > 0 else 0

def quota_headroom(max_bytes: int) -> int:
    return min(QUOTA_HEADROOM_BYTES, max(0, int(max_bytes) // 8))


_EVICT_LOCK = threading.Lock()
_HELD_LOCK = threading.Lock()
_HELD_RECOVERY_PATHS: set[str] = set()


def _path_key(path: Path) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def hold_recovery_path(path: Path) -> None:
    """Keep a journal that the player is using out of automatic cleanup."""
    with _HELD_LOCK:
        _HELD_RECOVERY_PATHS.add(_path_key(path))


def release_recovery_path(path: Path) -> None:
    with _HELD_LOCK:
        _HELD_RECOVERY_PATHS.discard(_path_key(path))


def _is_held(path: Path) -> bool:
    key = _path_key(path)
    with _HELD_LOCK:
        for held in _HELD_RECOVERY_PATHS:
            if key == held or key.startswith(held + os.sep) or held.startswith(key + os.sep):
                return True
    return False


_PENDING_BYTES_LOCK = threading.Lock()
_PENDING_BYTES_CACHE: dict[Path, tuple[float, int]] = {}
_PENDING_CACHE_TTL_SEC = 5.0
_PENDING_GENERATION = 0


def _invalidate_pending_bytes_cache(root: Path | None = None) -> None:
    global _PENDING_GENERATION
    with _PENDING_BYTES_LOCK:
        _PENDING_GENERATION += 1
        if root is None:
            _PENDING_BYTES_CACHE.clear()
        else:
            try:
                _PENDING_BYTES_CACHE.pop(root.resolve(), None)
            except OSError:
                _PENDING_BYTES_CACHE.clear()


def _adjust_pending_bytes_cache(root: Path, delta: int) -> None:
    global _PENDING_GENERATION
    try:
        key = root.resolve()
    except OSError:
        key = None
    with _PENDING_BYTES_LOCK:
        _PENDING_GENERATION += 1
        if key is not None:
            cached = _PENDING_BYTES_CACHE.get(key)
            if cached is not None:
                _PENDING_BYTES_CACHE[key] = (cached[0], max(0, cached[1] + int(delta)))


def _dir_f32_bytes(folder: Path) -> int:
    if not folder.is_dir() or folder.is_symlink():
        return 0
    total = 0
    for item in folder.glob("*.f32"):
        try:
            if not item.is_symlink():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def _journal_f32_bytes(folder: Path) -> int:
    """Fast non-recursive size of a journal directory (tracks + pending/*.f32)."""
    return _dir_f32_bytes(folder) + _dir_f32_bytes(folder / "pending")


def _dir_is_kept_completed(folder: Path) -> bool:
    meta_file = folder / "session.json"
    if not meta_file.is_file() or meta_file.is_symlink():
        return False
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("complete") is True and meta.get("keep_completed") is True


def _tree_f32_bytes(folder: Path) -> int:
    if not folder.is_dir() or folder.is_symlink():
        return 0
    try:
        key = folder.resolve()
    except OSError:
        key = folder
    now = time.monotonic()
    with _PENDING_BYTES_LOCK:
        cached = _PENDING_BYTES_CACHE.get(key)
        if cached is not None and (now - cached[0]) < _PENDING_CACHE_TTL_SEC:
            return cached[1]
    total = _dir_f32_bytes(folder) + _dir_f32_bytes(folder / "pending")
    try:
        for child in folder.iterdir():
            if child.is_dir() and not child.is_symlink() and len(child.name) == 32:
                if _dir_is_kept_completed(child):
                    total += _dir_f32_bytes(child / "pending")
                else:
                    total += _journal_f32_bytes(child)
    except OSError:
        pass
    with _PENDING_BYTES_LOCK:
        _PENDING_BYTES_CACHE[key] = (now, total)
    return total


def sweep_orphan_pending(root: Path, *, exclude_journal: Path | None = None) -> int:
    """Remove stale queued-segment spill files (``pending/*.f32``) left by a dead session.

    Leaves non-``.f32`` files untouched and never touches raw journal tracks
    (``audio.f32`` / ``microphone.f32`` / ``system.f32``).
    """
    if not root.is_dir() or root.is_symlink():
        return 0
    removed = 0
    excluded = exclude_journal.resolve() if exclude_journal is not None else None
    candidates: list[Path] = [root / "pending"]
    try:
        for child in root.iterdir():
            if not child.is_dir() or child.is_symlink() or len(child.name) != 32:
                continue
            try:
                int(child.name, 16)
            except ValueError:
                continue
            if excluded is not None and child.resolve() == excluded:
                continue
            candidates.append(child / "pending")
    except OSError:
        pass
    for pending in candidates:
        if not pending.is_dir() or pending.is_symlink():
            continue
        for item in list(pending.glob("*.f32")):
            try:
                if not item.is_symlink():
                    item.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        try:
            if not any(pending.iterdir()):
                pending.rmdir()
        except OSError:
            pass
    if removed:
        _invalidate_pending_bytes_cache(root)
    return removed


@dataclass(frozen=True)
class RecoveryRecording:
    path: Path
    metadata: dict
    track: str = "audio"

    def __post_init__(self):
        if self.track not in {"audio", "microphone", "system"}:
            raise ValueError("未知录音音轨")

    @property
    def cache_bytes(self):
        return _journal_f32_bytes(self.path)

    @property
    def available_tracks(self):
        return [track for track in ("audio", "microphone", "system")
                if (self.path / (track + ".f32")).is_file() and not (self.path / (track + ".f32")).is_symlink()]

    @property
    def samples(self) -> int:
        return (self.path / (self.track + ".f32")).stat().st_size // 4

    @property
    def seconds(self) -> float:
        return self.samples / TARGET_SAMPLE_RATE

    def blocks(self, samples: int = TARGET_SAMPLE_RATE):
        with (self.path / (self.track + ".f32")).open("rb") as handle:
            while data := handle.read(samples * 4):
                usable = len(data) // 4 * 4
                if usable:
                    yield np.frombuffer(data[:usable], dtype="<f4").copy()

    def export_wav(self, target: Path, *, cancelled=None, on_progress=None) -> None:
        if target.resolve().is_relative_to(self.path.parent.resolve()):
            raise ValueError("请选择缓存目录之外的导出位置")
        temporary = target.with_name(f"{target.name}.{uuid4().hex[:8]}.partial")
        total = max(1, self.samples)
        done = 0
        try:
            with wave.open(str(temporary), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(TARGET_SAMPLE_RATE)
                for block in self.blocks():
                    if cancelled and cancelled():
                        raise InterruptedError("已取消导出")
                    pcm = (np.clip(np.nan_to_num(block), -1, 1) * 32767).astype("<i2")
                    out.writeframesraw(pcm.tobytes())
                    done += len(block)
                    if on_progress is not None:
                        on_progress(min(done, total), total)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def recovery_list_state(meta: dict) -> str:
    """Short label for one cached recording. A clean crash is not a cache failure."""
    if meta.get("complete") is True:
        return "已结束"
    if meta.get("metadata_damaged") or str(meta.get("error") or "").strip():
        return "缓存失败"
    return "异常中断"


def unfinished_journal_hint(path: str | Path | None) -> str:
    """Explain a journal that still has audio the meeting has not fully written."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    folder = Path(raw)
    session = folder / "session.json" if folder.is_dir() else None
    if session is None or not session.is_file():
        return ""
    try:
        meta = json.loads(session.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "录音缓存不完整，可补回还没写入的文字。"
    if not isinstance(meta, dict) or meta.get("complete") is True:
        return ""
    if meta.get("metadata_damaged") or str(meta.get("error") or "").strip():
        return "录音缓存写入未完成，可补回已经保存的部分。"
    return "还有未写入文字的录音，可补回这场会议。"


def recordings(root: Path) -> list[RecoveryRecording]:
    found = []
    if not root.exists():
        return found
    for path in root.iterdir():
        if not path.is_dir() or path.is_symlink() or len(path.name) != 32:
            continue
        try:
            int(path.name, 16)
            if (path / "session.json").is_symlink():
                continue
            try:
                meta = json.loads((path / "session.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = None
            # The UUID directory + fixed .f32 filename also identifies our
            # format if metadata was interrupted or damaged. Never rewrite it.
            if not isinstance(meta, dict):
                meta = {"sample_rate": TARGET_SAMPLE_RATE, "complete": False,
                        "started_at": path.stat().st_mtime, "metadata_damaged": True}
            if (isinstance(meta.get("started_at", 0), (int, float))
                    and np.isfinite(meta.get("started_at", 0)) and not (path / "session.json").is_symlink()
                    and meta.get("sample_rate") == TARGET_SAMPLE_RATE and (path / "audio.f32").is_file()
                    and not (path / "audio.f32").is_symlink()):
                found.append(RecoveryRecording(path, meta))
        except (OSError, ValueError, TypeError):
            continue
    return sorted(found, key=lambda item: item.metadata.get("started_at", 0), reverse=True)


def remove_journal_tree(folder: Path) -> bool:
    """Delete one recovery journal. Audio files go first so a lock keeps session.json."""
    try:
        if folder.is_symlink() or not folder.exists():
            return not folder.exists()
        if not folder.is_dir():
            return False
        files = [path for path in folder.rglob("*") if path.is_file() and not path.is_symlink()]
    except OSError:
        return False
    for path in files:
        if path.name.lower() == "session.json":
            continue
        try:
            path.unlink()
        except OSError:
            return False
        if path.exists():
            return False
    meta = folder / "session.json"
    try:
        if meta.exists() and not meta.is_symlink():
            meta.unlink()
        if meta.exists():
            return False
        shutil.rmtree(folder)
    except OSError:
        return not folder.exists()
    return not folder.exists()


def delete_recording(root: Path, recording: RecoveryRecording) -> None:
    path = recording.path.resolve()
    if path.parent != root.resolve() or recording.path.is_symlink():
        raise ValueError("缓存路径不属于录音目录")
    if not remove_journal_tree(recording.path):
        raise OSError(f"无法删除录音缓存：{recording.path}")
    _invalidate_pending_bytes_cache(root)


def _is_kept_completed(meta: dict) -> bool:
    return meta.get("complete") is True and meta.get("keep_completed") is True


def _evict_rank(item: RecoveryRecording, now: float) -> tuple[int, float] | None:
    """Sort key for journals that automatic cleanup may remove. None is protected."""
    if _is_held(item.path):
        return None
    meta = item.metadata
    started = float(meta.get("started_at") or 0)
    if meta.get("complete") is True:
        if meta.get("keep_completed") is True:
            return None
        return (0, started)
    if meta.get("closed") is True:
        return (1, started)
    if now - started > INCOMPLETE_QUOTA_GRACE_SECONDS:
        return (2, started)
    return None


def evict_oldest_recordings(
    root: Path, *, target_total_bytes: int, exclude_paths: tuple[Path, ...] = (),
) -> int:
    """Delete the oldest eligible journals until the cache is within ``target_total_bytes``.

    Completed journals go first, then sessions that closed after a quota or disk
    stop, then crash fragments older than 24 hours. The active journal, a file
    the player is holding, and a fresh crash fragment stay.
    """
    exclude = {_path_key(path) for path in exclude_paths}
    removed = 0
    with _EVICT_LOCK:
        while True:
            items = recordings(root)
            total = sum(item.cache_bytes for item in items)
            if total <= target_total_bytes:
                return removed
            ranked = []
            for item in items:
                if _path_key(item.path) in exclude:
                    continue
                rank = _evict_rank(item, time.time())
                if rank is not None:
                    ranked.append((rank, item))
            if not ranked:
                return removed
            ranked.sort(key=lambda pair: pair[0])
            victim = ranked[0][1]
            size = victim.cache_bytes
            delete_recording(root, victim)
            removed += size


def _is_hex32_dir(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink() or len(path.name) != 32:
        return False
    try:
        int(path.name, 16)
        return True
    except ValueError:
        return False


def delete_sessions_recovery_files(
    session_ids: Iterable[str],
    base_dir: Path | None = None,
) -> int:
    """Delete plaintext ``.f32`` recovery journals associated with any of ``session_ids``.

    Scans ``base_dir`` in a single pass rather than re-reading every ``session.json``
    once per deleted session.
    """
    targets = {str(sid or "").strip() for sid in (session_ids or ()) if str(sid or "").strip()}
    if not targets:
        return 0
    targets_lower = {t.lower() for t in targets}
    root = Path(base_dir) if base_dir is not None else (Path.home() / ".sayink" / "audio-recovery")
    if not root.exists() or not root.is_dir() or root.is_symlink():
        return 0
    resolved_root = root.resolve()
    removed_files = 0

    for child in list(root.iterdir()):
        if not _is_hex32_dir(child):
            continue
        try:
            if child.resolve().parent != resolved_root:
                continue
        except OSError:
            continue
        matched = child.name.lower() in targets_lower
        if not matched:
            meta_file = child / "session.json"
            if meta_file.is_file() and not meta_file.is_symlink():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        for key in ("session_id", "meeting_id", "history_id", "id"):
                            val = meta.get(key)
                            if val is not None and str(val).strip() in targets:
                                matched = True
                                break
                except (OSError, ValueError):
                    pass
        if matched:
            f32_count = sum(
                1
                for f in list(child.glob("*.f32")) + list((child / "pending").glob("*.f32"))
                if not f.is_symlink()
            )
            if remove_journal_tree(child):
                removed_files += max(1, f32_count)

    if removed_files:
        _invalidate_pending_bytes_cache(root)
    return removed_files


def _journal_matches_session_ids(meta: dict, session_ids: set[str]) -> bool:
    if not session_ids or not isinstance(meta, dict):
        return False
    lower_ids = {s.lower() for s in session_ids}
    for key in ("session_id", "meeting_id", "history_id", "id"):
        val = str(meta.get(key) or "").strip()
        if val and (val in session_ids or val.lower() in lower_ids):
            return True
    return False


def saved_meeting_recordings_stats(
    root: Path,
    *,
    exclude_paths: tuple[Path, ...] = (),
    exclude_session_ids: Iterable[str] = (),
    older_than_days: int = 0,
    now: float | None = None,
) -> tuple[int, int]:
    """Return ``(count, total_bytes)`` of completed journals in ``root`` matching the filter."""
    if not root.exists() or not root.is_dir() or root.is_symlink():
        return 0, 0
    excluded_keys = {_path_key(p) for p in exclude_paths}
    excluded_sids = {str(s).strip() for s in (exclude_session_ids or ()) if str(s or "").strip()}
    days = normalize_meeting_audio_retention_days(older_than_days)
    cutoff_sec = days * 86400 if days > 0 else 0
    ts_now = time.time() if now is None else float(now)
    count = 0
    total_bytes = 0
    for item in recordings(root):
        if _path_key(item.path) in excluded_keys or _is_held(item.path):
            continue
        meta = item.metadata
        if meta.get("complete") is not True:
            continue
        if _journal_matches_session_ids(meta, excluded_sids) or item.path.name.lower() in {s.lower() for s in excluded_sids}:
            continue
        if cutoff_sec > 0:
            age = ts_now - float(meta.get("started_at", 0) or 0)
            if age <= cutoff_sec:
                continue
        count += 1
        total_bytes += item.cache_bytes
    return count, total_bytes


def purge_expired_saved_recordings(
    root: Path,
    *,
    retention_days: int,
    now: float | None = None,
    exclude_paths: tuple[Path, ...] = (),
    exclude_session_ids: Iterable[str] = (),
) -> int:
    """Remove completed meeting recordings older than ``retention_days`` (no-op when ``<= 0``)."""
    days = normalize_meeting_audio_retention_days(retention_days)
    if days <= 0 or not root.exists() or not root.is_dir() or root.is_symlink():
        return 0
    excluded_keys = {_path_key(p) for p in exclude_paths}
    excluded_sids = {str(s).strip() for s in (exclude_session_ids or ()) if str(s or "").strip()}
    cutoff_sec = days * 86400
    ts_now = time.time() if now is None else float(now)
    removed = 0
    with _EVICT_LOCK:
        for item in recordings(root):
            if _path_key(item.path) in excluded_keys or _is_held(item.path):
                continue
            meta = item.metadata
            if meta.get("complete") is not True:
                continue
            if _journal_matches_session_ids(meta, excluded_sids) or item.path.name.lower() in {s.lower() for s in excluded_sids}:
                continue
            age = ts_now - float(meta.get("started_at", 0) or 0)
            if age > cutoff_sec:
                try:
                    delete_recording(root, item)
                    removed += 1
                except OSError:
                    continue
    return removed


def clear_saved_meeting_recordings(
    root: Path,
    *,
    exclude_paths: tuple[Path, ...] = (),
    exclude_session_ids: Iterable[str] = (),
) -> tuple[int, int]:
    """Delete all completed recording journals in ``root`` while keeping incomplete crash fragments."""
    if not root.exists() or not root.is_dir() or root.is_symlink():
        return 0, 0
    excluded_keys = {_path_key(p) for p in exclude_paths}
    excluded_sids = {str(s).strip() for s in (exclude_session_ids or ()) if str(s or "").strip()}
    removed_count = 0
    freed_bytes = 0
    with _EVICT_LOCK:
        for item in recordings(root):
            if _path_key(item.path) in excluded_keys or _is_held(item.path):
                continue
            meta = item.metadata
            if meta.get("complete") is not True:
                continue
            if _journal_matches_session_ids(meta, excluded_sids) or item.path.name.lower() in {s.lower() for s in excluded_sids}:
                continue
            size = item.cache_bytes
            try:
                delete_recording(root, item)
                removed_count += 1
                freed_bytes += size
            except OSError:
                continue
    return removed_count, freed_bytes


def delete_session_recovery_files(session_id: str, base_dir: Path | None = None) -> int:
    """Delete plaintext ``.f32`` recovery journals associated with ``session_id``."""
    target_id = str(session_id or "").strip()
    if not target_id:
        return 0
    return delete_sessions_recovery_files((target_id,), base_dir=base_dir)


class RecordingJournal:
    def __init__(self, root: Path, *, metadata: dict | None = None,
                 max_bytes: int = MAX_RECOVERY_BYTES, on_error=None,
                 resume_dir: Path | None = None, keep_completed: bool = False,
                 kept_retention_days: int = 0):
        self.root = root
        self._append_mode = False
        self._keep_completed = bool(keep_completed)
        self._kept_retention_seconds = normalize_meeting_audio_retention_days(kept_retention_days) * 86400
        self._max_bytes = max_bytes
        self._on_error = on_error
        self._error = ""
        self._closed = False
        self._quota_stopped = False
        self._meta_lock = threading.Lock()
        self._fail_lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue(maxsize=20)
        self._stop = threading.Event()
        now = time.time()
        root.mkdir(parents=True, exist_ok=True)
        resolved_resume: Path | None = None
        if resume_dir is not None:
            candidate = Path(resume_dir)
            try:
                if (
                    candidate.is_dir()
                    and not candidate.is_symlink()
                    and candidate.resolve().parent == root.resolve()
                ):
                    resolved_resume = candidate
            except OSError:
                resolved_resume = None
        if resolved_resume is not None:
            self.path = resolved_resume
            self._append_mode = True
            prev_meta: dict = {}
            meta_file = self.path / "session.json"
            if meta_file.is_file() and not meta_file.is_symlink():
                try:
                    loaded = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        prev_meta = loaded
                except (OSError, ValueError):
                    pass
            started_at = float(prev_meta.get("started_at") or now)
            keep_flag = self._keep_completed or (prev_meta.get("keep_completed") is True)
            self._keep_completed = keep_flag
            self._meta = {
                **prev_meta,
                **(metadata or {}),
                "sample_rate": TARGET_SAMPLE_RATE,
                "started_at": started_at,
                "complete": False,
            }
            if keep_flag:
                self._meta["keep_completed"] = True
            self._written_bytes = _journal_f32_bytes(self.path)
        else:
            self.path = root / uuid4().hex
            self._meta = {**(metadata or {}), "sample_rate": TARGET_SAMPLE_RATE,
                          "started_at": now, "complete": False}
            if self._keep_completed:
                self._meta["keep_completed"] = True
            self._written_bytes = 0
        sweep_orphan_pending(root, exclude_journal=self.path if self._append_mode else None)
        _invalidate_pending_bytes_cache(root)
        self._pending_cache: tuple[int, float, int] = (-1, 0.0, 0)
        self._purge_expired(now)
        self._enforce_quota()
        self._existing_bytes = self._countable_existing_bytes()
        if self._existing_bytes + self._written_bytes >= max_bytes or shutil.disk_usage(root).free < MIN_FREE_BYTES:
            raise OSError("录音缓存空间不足，请导出或删除旧录音后重试")
        created_dir = False
        if not self._append_mode:
            self.path.mkdir()
            created_dir = True
        try:
            self._save_metadata(sync=False)
        except Exception:
            if created_dir:
                shutil.rmtree(self.path, ignore_errors=True)
            raise
        self._thread = threading.Thread(target=self._write, name="SayInkAudioJournal", daemon=True)
        self._thread.start()

    def _purge_expired(self, now: float) -> None:
        # Expire completed recordings past 7 days (unless keep_completed=True with
        # long-term retention; when kept_retention_days > 0, apply that window)
        # AND super-aged (>30d) incomplete fragments.
        for item in recordings(self.root):
            if (self._append_mode and item.path == self.path) or _is_held(item.path):
                continue
            age = now - float(item.metadata.get("started_at", 0) or 0)
            if _is_kept_completed(item.metadata):
                if self._kept_retention_seconds > 0 and age > self._kept_retention_seconds:
                    delete_recording(self.root, item)
                continue
            is_complete = item.metadata.get("complete") is True
            expired = (
                (is_complete and age > RETENTION_SECONDS)
                or (not is_complete and age > INCOMPLETE_RETENTION_SECONDS)
            )
            if expired:
                delete_recording(self.root, item)

    def _enforce_quota(self, extra_bytes: int = 0) -> None:
        # Leave headroom so the meeting does not fill the cap in the next minute.
        # Completed journals (except keep_completed=True), quota-closed sessions,
        # then stale crash fragments.
        limit = self._max_bytes - quota_headroom(self._max_bytes)
        evict_oldest_recordings(
            self.root,
            target_total_bytes=max(0, limit - extra_bytes),
            exclude_paths=(self.path,),
        )

    def _countable_existing_bytes(self) -> int:
        return sum(
            item.cache_bytes
            for item in recordings(self.root)
            if _path_key(item.path) != _path_key(self.path) and not _is_kept_completed(item.metadata)
        )

    def _save_metadata(self, *, sync: bool = True) -> None:
        with self._meta_lock:
            self._save_metadata_locked(sync=sync)

    def _save_metadata_locked(self, *, sync: bool = True) -> None:
        target = self.path / "session.json"
        fd: int | None = None
        temp: Path | None = None
        snapshot = dict(self._meta)
        try:
            raw_fd, raw_tmp = tempfile.mkstemp(
                dir=str(self.path),
                prefix=".session.",
                suffix=".tmp",
            )
            fd = raw_fd
            temp = Path(raw_tmp)
            with os.fdopen(raw_fd, "w", encoding="utf-8") as handle:
                fd = None
                json.dump(snapshot, handle, ensure_ascii=False)
                handle.flush()
                if sync:
                    os.fsync(handle.fileno())
            for delay in (0.02, 0.05, 0.1):
                try:
                    os.replace(temp, target)
                    temp = None
                    break
                except PermissionError:
                    time.sleep(delay)
            if temp is not None:
                os.replace(temp, target)
                temp = None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    @property
    def healthy(self) -> bool:
        return not self._error and not self._closed and self._thread.is_alive()

    @property
    def error(self) -> str:
        return self._error

    @property
    def is_writing(self) -> bool:
        return self._thread.is_alive()

    @property
    def total_recovery_bytes(self) -> int:
        pending = _dir_f32_bytes(self.path / "pending") + _dir_f32_bytes(self.root / "pending")
        return self._existing_bytes + self._written_bytes + pending

    def _cached_pending_bytes(self) -> int:
        now = time.monotonic()
        gen = _PENDING_GENERATION
        cached_gen, cached_at, cached_val = self._pending_cache
        if cached_gen == gen and (now - cached_at) < 1.0:
            return cached_val
        pending = _dir_f32_bytes(self.path / "pending") + _dir_f32_bytes(self.root / "pending")
        self._pending_cache = (gen, now, pending)
        return pending

    def _fail(self, message: str):
        should_notify = False
        lock = getattr(self, "_fail_lock", None)
        if lock is not None:
            with lock:
                if not self._error:
                    self._error = message
                    should_notify = True
        elif not self._error:
            self._error = message
            should_notify = True
        if should_notify and self._on_error:
            self._on_error(message)
        self._stop.set()

    def append(self, audio: np.ndarray, *, tracks=None) -> bool:
        if not self.healthy:
            return False
        try:
            data = {"audio": np.asarray(audio, dtype="<f4").reshape(-1).tobytes()}
            for role, track in (tracks or {}).items():
                if role in {"microphone", "system"} and len(track) == len(audio):
                    data[role] = np.asarray(track, dtype="<f4").reshape(-1).tobytes()
            self._queue.put_nowait(data)
            return True
        except queue.Full:
            self._fail("录音缓存写入跟不上采集；已停止缓存，内存中的语音仍继续处理")
            return False

    def _write(self):
        size = self._written_bytes
        open_mode = "ab" if self._append_mode else "wb"
        drained_cleanly = False
        try:
            with ExitStack() as stack:
                handles = {"audio": stack.enter_context((self.path / "audio.f32").open(open_mode, buffering=0))}
                last_sync = time.monotonic()
                while not self._stop.is_set() or not self._queue.empty():
                    try:
                        data = self._queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    chunk_bytes = sum(map(len, data.values()))
                    limit = self._max_bytes - quota_headroom(self._max_bytes)
                    used_bytes = self._existing_bytes + size + self._cached_pending_bytes()
                    if used_bytes + chunk_bytes > limit or shutil.disk_usage(self.root).free < MIN_FREE_BYTES + chunk_bytes:
                        self._enforce_quota(extra_bytes=chunk_bytes)
                        self._existing_bytes = self._countable_existing_bytes()
                        used_bytes = self._existing_bytes + size + self._cached_pending_bytes()
                    if used_bytes + chunk_bytes > self._max_bytes:
                        self._quota_stopped = True
                        self._fail("录音缓存已达到 5 GB 上限；请导出或删除仍需保留的录音")
                        break
                    if time.monotonic() - last_sync >= 1:
                        for handle in handles.values():
                            os.fsync(handle.fileno())
                        last_sync = time.monotonic()
                        if shutil.disk_usage(self.root).free < MIN_FREE_BYTES:
                            self._quota_stopped = True
                            self._fail("磁盘剩余空间不足，已停止录音缓存")
                            break
                    for role, samples in data.items():
                        if role not in handles:
                            handles[role] = stack.enter_context((self.path / (role + ".f32")).open(open_mode, buffering=0))
                        remaining = memoryview(samples)
                        while remaining:
                            written = handles[role].write(remaining)
                            if not written:
                                raise OSError("录音缓存写入不完整")
                            remaining = remaining[written:]
                    size += chunk_bytes
                    self._written_bytes = size
                for handle in handles.values():
                    os.fsync(handle.fileno())
                drained_cleanly = self._stop.is_set() and self._queue.empty() and not self._error
        except OSError as exc:
            self._fail(f"录音缓存写入失败：{exc}")
        finally:
            try:
                if self.path.is_dir() and not (self.path / "session.json").is_symlink():
                    audio_file = self.path / "audio.f32"
                    samples = audio_file.stat().st_size // 4 if audio_file.is_file() else 0
                    with self._meta_lock:
                        self._meta.update(
                            complete=bool(drained_cleanly and self._closed and not self._error),
                            closed=bool(self._closed or self._error or self._quota_stopped),
                            samples=samples,
                            error=self._error,
                            stopped_at=time.time(),
                        )
                        self._save_metadata_locked()
            except OSError as exc:
                self._fail(f"录音缓存写入失败：{exc}")

    def close(self, timeout: float = 3) -> bool:
        self._closed = True
        self._stop.set()
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            return False
        # A quota/IO stop may have exited _write() before close() was called.
        # Mark closed=True once the writer thread is gone, without ever
        # upgrading an incomplete/failed recording to complete=True.
        try:
            if self.path.is_dir() and not (self.path / "session.json").is_symlink():
                with self._meta_lock:
                    if not self._meta.get("closed"):
                        self._meta["closed"] = True
                        self._meta["complete"] = bool(self._meta.get("complete") and not self._error)
                        self._meta.setdefault("stopped_at", time.time())
                        self._save_metadata_locked()
        except OSError:
            pass
        return True


@dataclass(frozen=True)
class StoredAudio:
    path: Path
    size: int
    prefix: object = None
    suffix: object = None
    noise_floor: float | None = None
    quiet_level: float = 0.0

    def load(self) -> np.ndarray:
        data = np.fromfile(self.path, dtype="<f4")
        if data.size != self.size:
            raise OSError("排队录音文件不完整；可从录音缓存恢复")
        from sayink.vad_segmenter import attach_segment_acoustics
        from sayink.asr_context import with_context

        if self.noise_floor is not None or self.quiet_level > 0.0:
            data = attach_segment_acoustics(
                data,
                noise_floor=self.noise_floor,
                quiet_level=self.quiet_level,
            )
        return with_context(data, self.prefix, self.suffix)

    def delete(self):
        try:
            byte_len = self.path.stat().st_size if self.path.is_file() else 0
            self.path.unlink(missing_ok=True)
            if byte_len:
                quota_root = _infer_recovery_root_for_pending(self.path.parent)
                if quota_root is not None:
                    _adjust_pending_bytes_cache(quota_root, -byte_len)
                else:
                    _invalidate_pending_bytes_cache()
        except OSError:
            pass  # The journal still owns this cache; it remains removable there.


def _infer_recovery_root_for_pending(pending_dir: Path) -> Path | None:
    if pending_dir.name != "pending":
        return None
    parent = pending_dir.parent
    if len(parent.name) == 32:
        try:
            int(parent.name, 16)
            if parent.parent.is_dir():
                return parent.parent
        except ValueError:
            pass
    if parent.is_dir():
        return parent
    return None


def store_pending(
    root: Path,
    audio: np.ndarray,
    *,
    max_bytes: int = MAX_RECOVERY_BYTES,
    recovery_root: Path | None = None,
) -> StoredAudio:
    root.mkdir(parents=True, exist_ok=True)
    raw_bytes = np.asarray(audio, dtype="<f4").tobytes()
    if shutil.disk_usage(root).free < MIN_FREE_BYTES + len(raw_bytes):
        raise OSError("磁盘空间不足，无法继续缓存排队语音")
    quota_root = recovery_root if recovery_root is not None else _infer_recovery_root_for_pending(root)
    used_bytes = _tree_f32_bytes(quota_root) if quota_root is not None else _dir_f32_bytes(root)
    if used_bytes + len(raw_bytes) > max_bytes - quota_headroom(max_bytes):
        if quota_root is not None:
            active = root.parent if root.name == "pending" and _is_hex32_dir(root.parent) else None
            evict_oldest_recordings(
                quota_root,
                target_total_bytes=max(0, max_bytes - quota_headroom(max_bytes) - len(raw_bytes)),
                exclude_paths=(active,) if active is not None else (),
            )
            _invalidate_pending_bytes_cache(quota_root)
            used_bytes = _tree_f32_bytes(quota_root)
    if used_bytes + len(raw_bytes) > max_bytes:
        raise OSError("待识别录音已达到 5 GB 上限，请等待识别完成")
    path = root / (uuid4().hex + ".f32")
    noise_floor = getattr(audio, "noise_floor", None)
    quiet_level = float(getattr(audio, "quiet_level", 0.0) or 0.0)
    try:
        with path.open("xb") as handle:
            handle.write(raw_bytes)
            handle.flush()
        if quota_root is not None:
            _adjust_pending_bytes_cache(quota_root, len(raw_bytes))
        else:
            _invalidate_pending_bytes_cache()
        return StoredAudio(
            path,
            audio.size,
            getattr(audio, "prefix", None),
            getattr(audio, "suffix", None),
            noise_floor=float(noise_floor) if noise_floor is not None else None,
            quiet_level=quiet_level,
        )
    except OSError:
        path.unlink(missing_ok=True)
        raise
