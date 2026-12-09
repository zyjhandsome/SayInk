"""Crash checkpoint for an in-progress audio/video import.

The active file, waiting requests and finished turns share one atomic snapshot.
A later launch can keep those lines or continue recognition at the saved cursor.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

FILENAME = "media_import_checkpoint.json"


def checkpoint_path(config_dir: Path | str) -> Path:
    return Path(config_dir) / FILENAME


def save_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_checkpoint(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or not payload.get("path") or not isinstance(payload.get("turns"), list):
        return None
    return payload


def clear_checkpoint(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
