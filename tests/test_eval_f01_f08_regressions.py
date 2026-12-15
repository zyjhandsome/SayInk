"""Regression tests for functional integrity & correctness audit findings F01–F08."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock
import zipfile

import numpy as np
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QMessageBox

from sayink.audio_recovery import (
    RecordingJournal,
    clear_saved_meeting_recordings,
    purge_expired_saved_recordings,
    saved_meeting_recordings_stats,
)
from sayink.config import Config
from sayink.diagnostics_export import export_diagnostics_bundle
from sayink.docx_io import read_docx_text
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.media_import import MediaTurn, RecognitionResult
from sayink.meeting_session import MeetingController
from sayink.minutes_prompts import GENERAL_TEMPLATE_ID, get_template
from sayink.minutes_render import render_markdown
import sayink.onboarding as onboarding_mod
from sayink.onboarding import OnboardingController
from sayink.speech_recognizer import SpeechRecognizer, TranscribeWorker
from sayink.ui.meeting_page import MeetingPage
from sayink.ui.settings_window import SettingsWindow


class _FakeSherpaStream:
    def __init__(self, text: str):
        self._text = text
        self.result = type("Res", (), {"text": text, "tokens": [], "timestamps": []})()

    def accept_waveform(self, _sr: int, _samples) -> None:
        pass


class _FakeSherpaEngine:
    def __init__(self, text: str = "你好世界"):
        self._text = text

    def create_stream(self):
        return _FakeSherpaStream(self._text)

    def decode_stream(self, _stream) -> None:
        pass


class _TrialParentHost(QObject):
    def __init__(self, recognizer, hotkey_mgr):
        super().__init__()
        self._recognizer = recognizer
        self._hotkey_mgr = hotkey_mgr


class _SimpleRecognizerHost(QObject):
    ready = pyqtSignal()

    def __init__(self, engine):
        super().__init__()
        self._recognizer = engine
        self.is_ready = True
        self._is_ready = True
        self.current_model_id = "funasr-nano"
        self.quiet_speech = None
        self._decode_lock = None
        self.running_workers = ()


# ── F01: Onboarding "试说一句" with REAL TranscribeWorker ────────────────────


def test_f01_onboarding_trial_runs_real_transcribe_worker_and_restores_hotkey(qapp, tmp_path):
    cfg = Config(config_dir=tmp_path / "cfg-f01")
    hk = MagicMock()
    hk._paused = False
    speech = _SimpleRecognizerHost(_FakeSherpaEngine("试说真实线程通过"))
    host = _TrialParentHost(speech, hk)
    ctl = OnboardingController(
        cfg,
        parent=host,
        dialog_parent=lambda: None,
        is_continuous_mode=lambda: False,
        show_main_window=lambda _p: None,
        model_installed=lambda: True,
    )
    dialog = onboarding_mod._SetupDialog(ctl)
    ctl._setup_dialog = dialog
    try:
        ctl._pause_global_hotkey()
        hk.pause.assert_called_once()
        audio = np.full(8000, 0.08, dtype=np.float32)
        ctl._transcribe_setup_trial(audio)
        worker = ctl._trial_worker
        assert isinstance(worker, TranscribeWorker)
        assert worker.parent() is ctl
        assert worker.wait(5000) is True
        deadline = time.monotonic() + 2.0
        while ctl._trial_worker is not None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()
        assert ctl._trial_worker is None
        hk.resume.assert_called()
        assert "试说真实线程通过" in dialog.trial_result.text()
        assert dialog.trial_btn.text() == "试说一句"
    finally:
        dialog.close()
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_f01_onboarding_trial_worker_construction_error_recovers_ui_and_hotkey(
    qapp, tmp_path, monkeypatch
):
    cfg = Config(config_dir=tmp_path / "cfg-f01-err")
    hk = MagicMock()
    hk._paused = False
    speech = _SimpleRecognizerHost(_FakeSherpaEngine("ok"))
    host = _TrialParentHost(speech, hk)
    ctl = OnboardingController(
        cfg,
        parent=host,
        dialog_parent=lambda: None,
        is_continuous_mode=lambda: False,
        show_main_window=lambda _p: None,
        model_installed=lambda: True,
    )
    dialog = onboarding_mod._SetupDialog(ctl)
    ctl._setup_dialog = dialog

    def _boom(*_args, **_kwargs):
        raise RuntimeError("模拟线程创建失败")

    monkeypatch.setattr("sayink.speech_recognizer.TranscribeWorker", _boom)
    try:
        ctl._pause_global_hotkey()
        ctl._transcribe_setup_trial(np.full(3200, 0.05, dtype=np.float32))
        assert ctl._trial_worker is None
        hk.resume.assert_called()
        assert dialog.trial_btn.text() == "试说一句"
        assert dialog.trial_btn.isEnabled() is True
        assert "试说没有完成" in dialog.trial_result.text()
    finally:
        dialog.close()
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


# ── F02 & F06: Queued minutes privacy revocation & local model exemption ─────


def _seed_ended_meeting(
    controller: MeetingController,
    history: HistoryStore,
    *,
    title: str,
    notes_user: str = "",
) -> str:
    store = controller.store
    rec = store.create_meeting(title=title)
    history.enqueue(
        SegmentRecord(
            session_id=rec.id,
            seq=0,
            created_at=rec.started_at + 2000,
            captured_at=rec.started_at,
            duration_ms=2000,
            raw_text="今天我们确认产品发布节奏与测试计划。" * 12,
            speaker_id=1,
            trigger_mode="meeting",
        )
    )
    if notes_user:
        store.update_meeting(rec.id, notes_user=notes_user)
    store.end_meeting(rec.id, ended_at=rec.started_at + 10_000)
    assert store.flush()
    return rec.id


def test_f02_disabling_send_user_notes_revokes_already_queued_remote_jobs(tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-f02")
    cfg.set("llm.api_url", "https://api.remote-llm.example/v1")
    cfg.set("llm.api_key", "sk-test-123")
    cfg.set("llm.model_name", "remote-model")
    from sayink.meeting_session import confirm_remote_host

    confirm_remote_host(cfg, "https://api.remote-llm.example", scope="minutes_notes")
    cfg.set("meeting.send_user_notes", True)
    cfg.set("meeting.notes_choice_made", True)

    history = HistoryStore(db_path=tmp_path / "f02.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(controller._generator, "generate", dispatched.append)

    try:
        m1 = _seed_ended_meeting(controller, history, title="第一场", notes_user="第一场公开笔记")
        m2 = _seed_ended_meeting(controller, history, title="第二场", notes_user="初始笔记")

        # Start m1 immediately; m2 queues behind m1 while send_user_notes is still True.
        assert controller.generate(m1, include_user_notes=True) is True
        assert len(dispatched) == 1
        assert dispatched[0].include_user_notes is True
        assert "第一场公开笔记" in dispatched[0].context.notes_user

        assert controller.generate(m2, include_user_notes=True) is True
        assert controller.queued_generation(m2) is not None

        # Even if a legacy persisted row had include_notes=1 in SQLite, revoking
        # send_user_notes and editing notes before m2 starts must suppress notes upload.
        controller.store.enqueue_generation(m2, GENERAL_TEMPLATE_ID, priority=0, include_notes=True)
        assert controller.store.flush()

        cfg.set("meeting.send_user_notes", False)
        cfg.set("meeting.notes_choice_made", True)
        controller.update_meeting(m2, notes_user="关闭后新增的机密底价笔记")

        # Finish m1 so _pump_queue dispatches m2.
        controller._generating_for = ""
        controller._pump_queue()

        assert len(dispatched) == 2
        req_m2 = dispatched[1]
        assert req_m2.include_user_notes is False
        assert req_m2.context.notes_user == ""
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


def test_f06_disabling_remote_notes_does_not_strip_notes_from_local_models(tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-f06")
    cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
    cfg.set("llm.api_key", "")
    cfg.set("llm.model_name", "qwen2.5:7b")
    # User previously turned off "向远端模型发送「我的笔记」"
    cfg.set("meeting.send_user_notes", False)
    cfg.set("meeting.notes_choice_made", True)

    history = HistoryStore(db_path=tmp_path / "f06.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(controller._generator, "generate", dispatched.append)

    try:
        mid = _seed_ended_meeting(controller, history, title="本地纪要", notes_user="本机保留的核心提纲")
        assert controller.generate(mid) is True
        assert len(dispatched) == 1
        assert dispatched[0].include_user_notes is True
        assert dispatched[0].context.notes_user == "本机保留的核心提纲"

        # Explicit per-call opt-out (include_user_notes=False) still works on local models.
        controller._generating_for = ""
        assert controller.generate(mid, include_user_notes=False) is True
        assert len(dispatched) == 2
        assert dispatched[1].include_user_notes is False
        assert dispatched[1].context.notes_user == ""
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


# ── F03: Saved meeting audio retention options & audio-only cleanup ──────────


def test_f03_optional_retention_purges_aged_saved_audio_and_manual_clear_keeps_transcript(
    qapp, tmp_path, monkeypatch
):
    cfg_dir = tmp_path / "sayink-f03"
    cfg = Config(config_dir=cfg_dir)
    rec_root = cfg_dir / "audio-recovery"
    rec_root.mkdir(parents=True, exist_ok=True)

    history = HistoryStore(db_path=cfg_dir / "history.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)

    def _make_journal(folder_char: str, meeting_id: str, age_days: float, *, complete: bool = True) -> Path:
        jdir = rec_root / (folder_char * 32)
        jdir.mkdir()
        (jdir / "session.json").write_text(
            json.dumps(
                {
                    "sample_rate": 16000,
                    "complete": complete,
                    "closed": complete,
                    "keep_completed": True,
                    "meeting_id": meeting_id,
                    "started_at": time.time() - age_days * 86400,
                }
            ),
            encoding="utf-8",
        )
        np.ones(400, "<f4").tofile(jdir / "audio.f32")
        return jdir

    try:
        m_old = _seed_ended_meeting(controller, history, title="十天前周会", notes_user="保留笔记")
        m_recent = _seed_ended_meeting(controller, history, title="今天周会", notes_user="今天笔记")
        j_old = _make_journal("1", m_old, age_days=10.0, complete=True)
        j_recent = _make_journal("2", m_recent, age_days=1.0, complete=True)
        j_crash = _make_journal("3", "m-crash", age_days=2.0, complete=False)

        controller.store.update_meeting(m_old, audio_path=str(j_old))
        controller.store.update_meeting(m_recent, audio_path=str(j_recent))
        controller.store.save_notes(
            m_old, template_id="general", model="local", json_payload="{}", markdown="# 十天前纪要", duration_ms=10
        )
        controller.store.save_notes(
            m_recent, template_id="general", model="local", json_payload="{}", markdown="# 今天纪要", duration_ms=10
        )
        assert controller.store.flush()

        # Default retention_days == 0 keeps aged completed meeting audio untouched.
        assert cfg.get("meeting.audio_retention_days") == 0
        assert purge_expired_saved_recordings(rec_root, retention_days=0) == 0
        assert j_old.exists() and j_recent.exists()

        # Configuring 7-day retention expires 10-day-old completed audio while keeping 1-day-old & crash audio.
        j_new = RecordingJournal(rec_root, keep_completed=True, kept_retention_days=7, metadata={"meeting_id": "m3"})
        assert j_new.close(timeout=2.0) is True
        assert not j_old.exists()
        assert j_recent.exists()
        assert j_crash.exists()
        # Old meeting's transcript & minutes remain completely intact!
        assert controller.store.get_meeting(m_old) is not None
        assert len(controller.store.get_segments(m_old)) == 1
        assert controller.store.get_notes(m_old).markdown == "# 十天前纪要"

        # Single-meeting "仅删除本场录音" removes j_recent audio cache, clears audio_path, keeps transcript & minutes.
        assert controller.clear_meeting_audio(m_recent) is True
        assert not j_recent.exists()
        assert controller.store.get_meeting(m_recent).audio_path == ""
        assert len(controller.store.get_segments(m_recent)) == 1
        assert controller.store.get_notes(m_recent).markdown == "# 今天纪要"

        # Bulk "清理已保存录音" removes remaining completed journal j_new, leaving crash fragment j_crash untouched.
        count_before, _ = saved_meeting_recordings_stats(rec_root)
        assert count_before == 1
        removed, freed = clear_saved_meeting_recordings(rec_root)
        assert removed == 1 and freed >= 0
        assert not j_new.path.exists()
        assert j_crash.exists()

        # Verify SettingsWindow & MeetingPage expose the new retention and audio-cleanup controls.
        win = SettingsWindow(cfg)
        page = MeetingPage(cfg, controller)
        try:
            assert win.general_page.meeting_audio_retention_combo.count() >= 4
            assert win.general_page.clear_meeting_audio_btn.text() == "清理已保存录音…"
            assert any(action.text() == "仅删除本场录音" for action in page.findChildren(QAction))
        finally:
            page.deleteLater()
            win.deleteLater()
            monkeypatch.setattr(QMessageBox, "exec", lambda *_a, **_k: 0)
    finally:
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


# ── F04: Action item owner verification under wrong citation & explicit denial ─


def test_f04_wrong_timestamp_citation_cannot_bypass_uncertain_owner_verification():
    transcript = "\n".join(
        [
            "[00:00:12] 李明（归属待核对）：我负责提交报价。",
            "[00:00:18] 王芳：今天暂时讨论到这里。",
        ]
    )
    for cited_ts in ("00:00:12", "", "00:00:18", "00:00:59"):
        payload = {
            "summary": "李明负责提交报价。",
            "action_items": [
                {"task": "提交报价", "owner": "李明", "due": "未提及", "ts": cited_ts}
            ],
        }
        md = render_markdown(
            payload,
            template=get_template(GENERAL_TEMPLATE_ID),
            duration_ms=60_000,
            transcript_text=transcript,
            speaker_names={1: "李明", 2: "王芳"},
        )
        assert "提交报价 — @待确认" in md, f"Failed for cited_ts={cited_ts!r}: {md}"
        assert "（归属待核对）" in md


def test_f04_explicit_negation_in_clean_transcript_marks_owner_pending_confirmation():
    transcript = "[00:00:12] 李明：我不负责提交报价。"
    payload = {
        "summary": "李明负责提交报价。",
        "action_items": [
            {"task": "提交报价", "owner": "李明", "due": "未提及", "ts": "00:00:12"}
        ],
    }
    md = render_markdown(
        payload,
        template=get_template(GENERAL_TEMPLATE_ID),
        duration_ms=20_000,
        transcript_text=transcript,
        speaker_names={1: "李明"},
    )
    assert "提交报价 — @待确认" in md
    assert "（归属待核对）" in md


# ── F05: Low-RAM media import fallback model metadata & user notice ──────────


def test_f05_low_ram_media_import_persists_actual_fallback_model_and_notice(
    qapp, tmp_path, monkeypatch
):
    from sayink.app import App, AppModules

    cfg = Config(config_dir=tmp_path / "cfg-f05")
    cfg.set("stt.model_id", "funasr-nano")
    cfg.set("meeting.model_id", "fireredasr2-ctc")

    resident = SpeechRecognizer()
    resident._model_id = "funasr-nano"
    resident._loaded_target = ("funasr-nano", 4, "", "")
    resident._recognizer = object()
    resident._is_ready = True

    history = HistoryStore(db_path=tmp_path / "f05.db")
    modules = AppModules(
        hotkey_mgr=MagicMock(),
        recorder=MagicMock(is_recording=False, is_continuous=False),
        recognizer=resident,
        polisher=MagicMock(),
        paster=MagicMock(),
        sound=MagicMock(),
        floating=MagicMock(),
        tray=MagicMock(),
        history=history,
        is_model_downloaded_fn=lambda _mid: True,
    )
    app = App(cfg, modules=modules)
    try:
        monkeypatch.setattr("sayink.speech_recognizer.has_ram_for_warm_swap", lambda _m: False)

        audio_file = tmp_path / "demo.wav"
        audio_file.write_bytes(b"RIFF")

        def _fake_recognize_file(path, *, recognizer, **_kwargs):
            assert recognizer is resident
            return RecognitionResult(
                turns=(MediaTurn(speaker_id=1, offset_ms=0, duration_ms=2000, text="测试导入回退模型记录。"),),
                cancelled=False,
                audio_ms=2000,
                audio_path=str(path),
            )

        monkeypatch.setattr("sayink.media_import.recognize_file", _fake_recognize_file)

        assert app.meeting.start_media_import(
            str(audio_file), title="低内存导入测试", model_id="fireredasr2-ctc",
        ) == ""
        deadline = time.monotonic() + 5
        while app.meeting.importing_media and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert not app.meeting.importing_media
        assert "Fun-ASR-Nano" in app.meeting.media_import_notice
        saved_meetings = app.meeting.store.list_meetings()
        assert len(saved_meetings) == 1
        saved = saved_meetings[0]
        assert saved.model_id == "funasr-nano"
        segs = app.meeting.store.get_segments(saved.id)
        assert len(segs) == 1 and segs[0].model == "funasr-nano"
        assert "内存不足" in app.meeting.media_import_notice
    finally:
        app.meeting.shutdown()
        history.close(timeout=5)
        resident.deleteLater()
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


# ── F07: Unconfirmed automatic speaker names disclosed in all exports ────────


def test_f07_unconfirmed_suggested_speaker_names_disclosed_across_all_exports_until_confirmed(
    qapp, tmp_path
):
    cfg = Config(config_dir=tmp_path / "cfg-f07")
    history = HistoryStore(db_path=tmp_path / "f07.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    page = MeetingPage(cfg, controller)
    try:
        store = controller.store
        rec = store.create_meeting(title="客户访谈")
        history.enqueue(
            SegmentRecord(
                session_id=rec.id,
                seq=0,
                created_at=rec.started_at + 3000,
                captured_at=rec.started_at,
                duration_ms=3000,
                raw_text="大家好，我叫张三，今天汇报方案。",
                speaker_id=1,
                trigger_mode="meeting",
            )
        )
        store.end_meeting(rec.id, ended_at=rec.started_at + 5000)
        store.save_notes(
            rec.id,
            template_id="general",
            model="local",
            json_payload=json.dumps({"summary": "张三汇报方案。"}, ensure_ascii=False),
            markdown="# 客户访谈\n\n## 摘要\n张三汇报方案。\n",
            duration_ms=5000,
        )
        assert store.flush()
        assert controller.auto_name_speakers(rec.id) is True
        assert controller.unconfirmed_speaker_names(rec.id) == {1: "张三"}

        page.show_meeting(rec.id)
        md_path = tmp_path / "out.md"
        notes_md_path = tmp_path / "notes_only.md"
        txt_path = tmp_path / "out.txt"
        srt_path = tmp_path / "out.srt"
        docx_path = tmp_path / "out.docx"

        assert page.export_meeting_to_path(rec.id, md_path, scope="all")
        assert page.export_meeting_to_path(rec.id, notes_md_path, scope="notes")
        assert page.export_meeting_to_path(rec.id, txt_path, scope="transcript")
        assert page.export_meeting_to_path(rec.id, srt_path, scope="srt")
        assert page.export_meeting_to_path(rec.id, docx_path, scope="all")

        for exported_text in (
            md_path.read_text(encoding="utf-8"),
            notes_md_path.read_text(encoding="utf-8"),
            txt_path.read_text(encoding="utf-8"),
            srt_path.read_text(encoding="utf-8"),
            read_docx_text(docx_path),
            controller.export_markdown(rec.id, include_transcript=False),
        ):
            assert "建议姓名" in exported_text and "张三" in exported_text

        # Once user manually confirms the name, the unconfirmed disclosure disappears.
        assert controller.rename_speaker(rec.id, 1, "张三") is not None
        assert controller.unconfirmed_speaker_names(rec.id) == {}
        assert "建议姓名待确认" not in controller.transcript_text(rec.id)
        assert "建议姓名待确认" not in controller.export_markdown(rec.id, include_transcript=False)
    finally:
        page.deleteLater()
        controller.shutdown()
        history.close(timeout=5)
        if cfg._save_timer is not None:
            cfg._save_timer.stop()


# ── F08: Diagnostics config key & README remote payload accuracy ─────────────


def test_f08_diagnostics_reads_actual_send_user_notes_setting(tmp_path):
    cfg = Config(config_dir=tmp_path / "cfg-f08")
    cfg.set("meeting.send_user_notes", False)
    cfg.set("meeting.notes_choice_made", True)
    cfg.set("meeting.audio_retention_days", 30)
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "sayink.log").write_text("ok\n", encoding="utf-8")
    dest = tmp_path / "diag.zip"
    try:
        export_diagnostics_bundle(dest, config=cfg, log_dir=logs_dir, now=datetime(2026, 12, 14, 22, 0, 0))
        with zipfile.ZipFile(dest, "r") as zf:
            summary = json.loads(zf.read("summary.json").decode("utf-8"))
        assert summary["meeting"]["send_user_notes_remote"] is False
        assert summary["meeting"]["notes_choice_made"] is True
        assert summary["meeting"]["audio_retention_days"] == 30
    finally:
        if cfg._save_timer is not None:
            cfg._save_timer.stop()
