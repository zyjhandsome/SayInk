"""F01: revoking note upload must stay revoked for already queued jobs."""

from __future__ import annotations

from sayink.config import Config
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import MeetingController, confirm_remote_host


def _seed(controller: MeetingController, history: HistoryStore, title: str, notes: str) -> str:
    rec = controller.store.create_meeting(title=title)
    history.enqueue(
        SegmentRecord(
            session_id=rec.id,
            seq=0,
            created_at=rec.started_at + 2000,
            captured_at=rec.started_at,
            duration_ms=2000,
            raw_text="今天确认发布节奏。" * 20,
            speaker_id=1,
            trigger_mode="meeting",
        )
    )
    controller.store.update_meeting(rec.id, notes_user=notes)
    controller.store.end_meeting(rec.id, ended_at=rec.started_at + 10_000)
    assert controller.store.flush()
    return rec.id


def _remote_config(tmp_path) -> Config:
    cfg = Config(config_dir=tmp_path / "cfg")
    cfg.set("llm.api_url", "https://api.remote-llm.example/v1")
    cfg.set("llm.api_key", "sk-test-123")
    cfg.set("llm.model_name", "remote-model")
    confirm_remote_host(cfg, "https://api.remote-llm.example", scope="minutes_notes")
    cfg.set("meeting.send_user_notes", True)
    cfg.set("meeting.notes_choice_made", True)
    return cfg


def _finish_running_job(controller: MeetingController, meeting_id: str) -> None:
    controller.store.dequeue_generation(meeting_id)
    assert controller.store.flush()
    controller._generating_for = ""


def test_reenabling_notes_does_not_restore_a_revoked_queued_job(tmp_path, monkeypatch):
    cfg = _remote_config(tmp_path)
    history = HistoryStore(db_path=tmp_path / "notes.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(controller._generator, "generate", dispatched.append)
    try:
        first = _seed(controller, history, "第一场", "第一场笔记")
        second = _seed(controller, history, "第二场", "不应再发送的笔记")
        assert controller.generate(first, include_user_notes=True) is True
        assert controller.generate(second, include_user_notes=True) is True
        assert controller.queued_generation(second) is not None

        cfg.set("meeting.send_user_notes", False)
        cfg.set("meeting.send_user_notes", True)

        _finish_running_job(controller, first)
        controller._pump_queue()

        assert len(dispatched) == 2
        assert dispatched[1].context.title == "第二场"
        assert dispatched[1].include_user_notes is False
        assert dispatched[1].context.notes_user == ""
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_revoked_queued_notes_stay_revoked_after_restart(tmp_path, monkeypatch):
    cfg = _remote_config(tmp_path)
    history = HistoryStore(db_path=tmp_path / "notes-restart.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(controller._generator, "generate", dispatched.append)
    try:
        first = _seed(controller, history, "第一场", "第一场笔记")
        second = _seed(controller, history, "第二场", "重启后也不应发送")
        assert controller.generate(first, include_user_notes=True) is True
        assert controller.generate(second, include_user_notes=True) is True
        cfg.set("meeting.send_user_notes", False)
        _finish_running_job(controller, first)
        controller.shutdown()

        cfg.set("meeting.send_user_notes", True)
        restarted = MeetingController(cfg, history, pending_segments=lambda: 0)
        monkeypatch.setattr(restarted._generator, "generate", dispatched.append)
        try:
            restarted.resume_generation_queue()
            assert len(dispatched) == 2
            assert dispatched[1].context.title == "第二场"
            assert dispatched[1].include_user_notes is False
            assert dispatched[1].context.notes_user == ""
        finally:
            restarted.shutdown()
    finally:
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_revoking_remote_notes_does_not_strip_queued_local_jobs(tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-local")
    cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
    cfg.set("llm.api_key", "")
    cfg.set("llm.model_name", "qwen2.5:7b")
    cfg.set("meeting.send_user_notes", True)
    cfg.set("meeting.notes_choice_made", True)
    history = HistoryStore(db_path=tmp_path / "notes-local.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(controller._generator, "generate", dispatched.append)
    try:
        first = _seed(controller, history, "本机第一场", "本机第一场提纲")
        second = _seed(controller, history, "本机第二场", "本机仍应保留的笔记")
        assert controller.generate(first, include_user_notes=True) is True
        assert controller.generate(second, include_user_notes=True) is True
        assert controller.queued_generation(second) is not None

        cfg.set("meeting.send_user_notes", False)

        _finish_running_job(controller, first)
        controller._pump_queue()

        assert len(dispatched) == 2
        assert dispatched[1].context.title == "本机第二场"
        assert dispatched[1].include_user_notes is True
        assert dispatched[1].context.notes_user == "本机仍应保留的笔记"
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()
