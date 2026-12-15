"""Export a redacted diagnostic zip bundle for offline troubleshooting.

Includes app/OS metadata, an explicit allowlist of non-sensitive configuration
values (budgets, model names, sanitized endpoint host), and redacted tails of
``sayink.log`` and ``crash.log``. API keys, user prompts, custom templates,
glossaries, meeting notes, and transcripts are never exported.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sayink.main import redact_log_secrets
from sayink.version import __version__

DEFAULT_LOG_TAIL_BYTES = 2 * 1024 * 1024
DEFAULT_CRASH_TAIL_BYTES = 512 * 1024

_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"'<>:;|]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:Users|home)/)([^/\s\"'<>:;|]+)")


@dataclass(frozen=True)
class DiagnosticsExportResult:
    """Summary of a completed diagnostic zip export."""

    path: Path
    included_files: tuple[str, ...]
    total_bytes: int


def suggest_diagnostics_filename(*, now: datetime | None = None) -> str:
    stamp = datetime.now() if now is None else now
    return f"sayink-diagnostics-{stamp:%Y%m%d-%H%M%S}.zip"


def sanitize_endpoint_url(api_url: str) -> str:
    """Keep only ``scheme://host[:port]/path``, dropping userinfo, query and fragment."""
    raw = (api_url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "", "", ""))


def redact_diagnostic_text(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub credentials, raw API keys, and local OS account names from log text."""
    if not text:
        return text
    out = redact_log_secrets(text)
    for secret in extra_secrets:
        token = (secret or "").strip()
        if len(token) >= 6 and token in out:
            out = out.replace(token, "[REDACTED]")
    out = _WIN_USER_PATH_RE.sub(r"\1[USER]", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1[USER]", out)
    return out


def _cfg_get(config: Any, key: str, default: Any = None) -> Any:
    getter = getattr(config, "get", None)
    return getter(key, default) if callable(getter) else default


def build_diagnostics_summary(
    config: Any,
    *,
    session_id: str | None = None,
    now: datetime | None = None,
    hotkey_diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Allowlist-only diagnostic metadata; never includes keys, prompts, glossaries or notes."""
    from sayink import main as main_mod

    stamp = datetime.now() if now is None else now
    active_session = session_id if session_id is not None else (getattr(main_mod, "_session_id", None) or "")
    api_key = str(_cfg_get(config, "llm.api_key", "") or "").strip()
    return {
        "exported_at": stamp.strftime("%Y-%m-%d %H:%M:%S"),
        "app_version": __version__,
        "session_id": active_session,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "frozen": bool(getattr(sys, "frozen", False)),
        },
        "stt": {
            "model_id": str(_cfg_get(config, "stt.model_id", "") or ""),
            "language": str(_cfg_get(config, "stt.language", "") or ""),
        },
        "audio": {
            "input_source": str(_cfg_get(config, "audio.input_source", "") or ""),
            "trigger_mode": str(_cfg_get(config, "audio.trigger_mode", "") or ""),
            "output_mode": str(_cfg_get(config, "audio.output_mode", "") or ""),
            "sound_enabled": bool(_cfg_get(config, "audio.sound_enabled", True)),
        },
        "llm": {
            "enabled": bool(_cfg_get(config, "llm.enabled", False)),
            "mode": str(_cfg_get(config, "llm.mode", "") or ""),
            "api_endpoint": sanitize_endpoint_url(str(_cfg_get(config, "llm.api_url", "") or "")),
            "api_key_configured": bool(api_key),
            "model_name": str(_cfg_get(config, "llm.model_name", "") or ""),
            "proxy_mode": str(_cfg_get(config, "llm.proxy_mode", "system") or "system"),
        },
        "meeting": {
            "model_name": str(_cfg_get(config, "meeting.model_name", "") or ""),
            "template_id": str(_cfg_get(config, "meeting.template_id", "") or ""),
            "output_language": str(_cfg_get(config, "meeting.output_language", "auto") or "auto"),
            "auto_generate": bool(_cfg_get(config, "meeting.auto_generate", False)),
            "save_audio": bool(_cfg_get(config, "meeting.save_audio", True)),
            "audio_retention_days": _cfg_get(config, "meeting.audio_retention_days", 0),
            "send_user_notes_remote": bool(_cfg_get(config, "meeting.send_user_notes", True)),
            "notes_choice_made": bool(_cfg_get(config, "meeting.notes_choice_made", False)),
            "single_request_char_limit": _cfg_get(config, "meeting.single_request_char_limit", 8000),
            "context_window_tokens": _cfg_get(config, "meeting.context_window_tokens", 32768),
            "max_output_tokens": _cfg_get(config, "meeting.max_output_tokens", 4096),
            "disable_thinking": bool(_cfg_get(config, "meeting.disable_thinking", False)),
        },
        "update": {
            "auto_check": bool(_cfg_get(config, "update.auto_check", True)),
            "last_check_at": _cfg_get(config, "update.last_check_at", 0),
        },
        **(
            {
                "hotkey": {
                    "listener_alive": bool(hotkey_diagnostics.get("listener_alive", False)),
                    "stopped": bool(hotkey_diagnostics.get("stopped", False)),
                    "hook_error_count": int(hotkey_diagnostics.get("hook_error_count", 0) or 0),
                    "last_hook_error": redact_diagnostic_text(
                        str(hotkey_diagnostics.get("last_hook_error", "") or "")
                    ),
                    "hook_rebuild_count": int(hotkey_diagnostics.get("hook_rebuild_count", 0) or 0),
                    "last_rebuild_cause": str(hotkey_diagnostics.get("last_rebuild_cause", "") or ""),
                }
            }
            if isinstance(hotkey_diagnostics, dict)
            else {}
        ),
    }


def _read_tail_text(path: Path, max_bytes: int) -> tuple[str, bool, int]:
    """Read at most ``max_bytes`` from the end of ``path`` on a clean line boundary."""
    size = path.stat().st_size
    limit = max(1024, int(max_bytes))
    truncated = size > limit
    with path.open("rb") as fh:
        if truncated:
            fh.seek(max(0, size - limit))
        raw = fh.read()
    if truncated:
        nl = raw.find(b"\n")
        if nl >= 0:
            raw = raw[nl + 1 :]
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        header = f"[diagnostics: truncated to newest {len(raw)} bytes of {size} bytes]\n"
        text = header + text
    return text, truncated, size


def _resolve_log_dir(config: Any, log_dir: str | Path | None) -> Path:
    if log_dir is not None:
        return Path(log_dir)
    cfg_dir = getattr(config, "config_dir", None)
    if cfg_dir is not None:
        return Path(cfg_dir) / "logs"
    from sayink.main import log_dir as default_log_dir

    return Path(default_log_dir())


def _candidate_log_files(
    base_dir: Path,
    *,
    include_backups: int,
    max_log_bytes: int,
    max_crash_bytes: int,
) -> list[tuple[Path, str, int]]:
    candidates: list[tuple[Path, str, int]] = [
        (base_dir / "sayink.log", "logs/sayink.log", max_log_bytes),
    ]
    for idx in range(1, max(0, int(include_backups)) + 1):
        candidates.append((base_dir / f"sayink.log.{idx}", f"logs/sayink.log.{idx}", max_log_bytes))
    candidates.append((base_dir / "crash.log", "logs/crash.log", max_crash_bytes))
    return candidates


def export_diagnostics_bundle(
    dest_path: str | Path,
    *,
    config: Any,
    log_dir: str | Path | None = None,
    include_backups: int = 1,
    max_log_bytes: int = DEFAULT_LOG_TAIL_BYTES,
    max_crash_bytes: int = DEFAULT_CRASH_TAIL_BYTES,
    session_id: str | None = None,
    now: datetime | None = None,
    hotkey_diagnostics: dict[str, Any] | None = None,
) -> DiagnosticsExportResult:
    """Create a redacted diagnostic ``.zip`` archive atomically at ``dest_path``."""
    target = Path(dest_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    api_key = str(_cfg_get(config, "llm.api_key", "") or "").strip()
    extra_secrets = (api_key,) if api_key else ()
    summary = build_diagnostics_summary(
        config,
        session_id=session_id,
        now=now,
        hotkey_diagnostics=hotkey_diagnostics,
    )
    manifest: list[dict[str, Any]] = []
    log_entries: list[tuple[str, str]] = []

    resolved_log_dir = _resolve_log_dir(config, log_dir)
    for src, arcname, cap in _candidate_log_files(
        resolved_log_dir,
        include_backups=include_backups,
        max_log_bytes=max_log_bytes,
        max_crash_bytes=max_crash_bytes,
    ):
        if not src.is_file() or src.is_symlink():
            continue
        try:
            text, truncated, orig_size = _read_tail_text(src, cap)
        except OSError:
            continue
        redacted = redact_diagnostic_text(text, extra_secrets=extra_secrets)
        log_entries.append((arcname, redacted))
        manifest.append(
            {
                "archive_path": arcname,
                "original_bytes": orig_size,
                "truncated": truncated,
            }
        )

    summary["logs"] = manifest
    summary_text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".sayink-diag-", suffix=".zip", dir=str(target.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    included: list[str] = ["summary.json"]
    try:
        with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("summary.json", summary_text.encode("utf-8"))
            for arcname, content in log_entries:
                zf.writestr(arcname, content.encode("utf-8"))
                included.append(arcname)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return DiagnosticsExportResult(
        path=target,
        included_files=tuple(included),
        total_bytes=target.stat().st_size,
    )
