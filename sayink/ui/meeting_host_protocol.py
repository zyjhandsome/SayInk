"""Typed collaboration contract and shared stack indices for the Meeting workspace."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

PAGE_BROWSE = 0
PAGE_START = 1
PAGE_LIVE = 2


@runtime_checkable
class MeetingWorkspaceHostProtocol(Protocol):
    """Structural contract exposed by ``MeetingPage`` to its composed sub-controllers."""

    _config: Any
    _ctrl: Any
    _store: Any
    _drafts: Any
    _records: dict[str, Any]
    _detail_id: str
    _stack: Any
    _live_ui: Any
    _import_ui: Any

    start_requested: Any
    end_requested: Any
    skip_drain_requested: Any
    pause_requested: Any
    resume_requested: Any
    configure_requested: Any
    audio_settings_requested: Any
    recovery_requested: Any
    view_mode_changed: Any
    aux_models_changed: Any
    glossary_updated: Any

    def current_view_mode(self) -> str: ...
    def refresh(self) -> None: ...
    def _render_detail(self) -> None: ...
    def _set_status(self, message: str, *, tone: str = "info", duration_ms: int = 0) -> None: ...
    def _update_card_notes(self) -> None: ...
