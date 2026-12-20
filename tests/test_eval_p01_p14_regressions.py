"""End-to-end regression tests for product evaluation findings P01–P14."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import types
import zipfile

from PyQt6.QtWidgets import QCheckBox, QComboBox, QFileDialog, QMessageBox, QPushButton
import pytest

from sayink.app import _collaborator_attr_spec
from sayink.config import Config
from sayink.data_backup import DataBackupError, export_data_backup, restore_data_backup
from sayink.docx_io import write_docx_document
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.llm.endpoint import is_local_endpoint, is_loopback_endpoint, remote_origin_for_url
from sayink.meeting_session import (
    REMOTE_SCOPE_MINUTES_NOTES,
    MeetingController,
    confirm_remote_host,
)
from sayink.meeting_store import QUEUE_PRIORITY_USER, MeetingStore, snapshot_payload
from sayink.minutes_generator import MinutesGenerator
from sayink.minutes_prompts import GENERAL_TEMPLATE_ID, REFINE_TEMPLATE_ID
import sayink.speech_recognizer as sr
from sayink.ui.history_window import HistoryWindow
from sayink.ui.meeting_page import MeetingPage
from sayink.ui.settings_window import SettingsWindow


def _control(parent, widget_type, name):
    return next(w for w in parent.findChildren(widget_type) if w.accessibleName() == name)


def _stop_cfg_timer(cfg: Config) -> None:
    if cfg._save_timer is not None:
        cfg._save_timer.stop()


def _seed_meeting(
    controller: MeetingController,
    history: HistoryStore,
    *,
    title: str,
    notes_user: str = "",
    agenda: str = "",
    text: str = "今天我们确认产品发布节奏与测试计划。" * 10,
) -> str:
    store = controller.store
    rec = store.create_meeting(title=title, agenda=agenda)
    history.enqueue(
        SegmentRecord(
            session_id=rec.id,
            seq=0,
            created_at=rec.started_at + 2000,
            captured_at=rec.started_at,
            duration_ms=2000,
            raw_text=text,
            speaker_id=1,
            trigger_mode="meeting",
        )
    )
    if notes_user:
        store.update_meeting(rec.id, notes_user=notes_user)
    store.end_meeting(rec.id, ended_at=rec.started_at + 10_000)
    assert store.flush()
    return rec.id


# ── P01: LAN endpoints obey outbound confirmation and send_user_notes ────────


def test_p01_lan_endpoint_requires_confirmation_and_obeys_send_user_notes(qapp, tmp_path, monkeypatch):
    assert is_loopback_endpoint("http://127.0.0.1:11434/v1") is True
    assert is_loopback_endpoint("http://localhost:11434/v1") is True
    assert is_loopback_endpoint("http://192.168.5.44:11434/v1") is False
    # Transport still permits plain HTTP & optional key for LAN endpoints:
    assert is_local_endpoint("http://192.168.5.44:11434/v1") is True
    assert remote_origin_for_url("http://127.0.0.1:11434/v1") == ""
    assert remote_origin_for_url("http://192.168.5.44:11434/v1") == "http://192.168.5.44:11434"

    cfg = Config(config_dir=tmp_path / "cfg-p01")
    cfg.set("llm.model_name", "qwen2.5:7b")
    cfg.set("llm.api_key", "sk-test")
    cfg.set("meeting.send_user_notes", False)
    cfg.set("meeting.notes_choice_made", True)

    history = HistoryStore(db_path=tmp_path / "p01.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))

    try:
        mid = _seed_meeting(controller, history, title="局域网隐私测试", notes_user="机密底价：仅本机留存")

        # 1) Loopback (127.0.0.1) needs no outbound confirmation and keeps notes on this machine.
        cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
        assert controller.remote_host_needing_confirmation(template_id=GENERAL_TEMPLATE_ID) == ""
        assert controller.generate(mid) is True
        assert dispatched[-1].context.notes_user == "机密底价：仅本机留存"
        controller.cancel_generation()

        # 2) LAN server (192.168.5.44) requires outbound confirmation and respects send_user_notes=False.
        cfg.set("llm.api_url", "http://192.168.5.44:11434/v1")
        assert controller.remote_host_needing_confirmation(template_id=GENERAL_TEMPLATE_ID) == "http://192.168.5.44:11434"
        confirm_remote_host(cfg, "http://192.168.5.44:11434", scope="minutes")
        assert controller.remote_host_needing_confirmation(template_id=GENERAL_TEMPLATE_ID) == ""
        assert controller.generate(mid) is True
        assert dispatched[-1].include_user_notes is False
        assert dispatched[-1].context.notes_user == ""
        controller.cancel_generation()

        # 3) Public HTTPS service also strips notes when send_user_notes=False.
        cfg.set("llm.api_url", "https://a.example.org/v1")
        confirm_remote_host(cfg, "https://a.example.org", scope=REMOTE_SCOPE_MINUTES_NOTES)
        assert controller.generate(mid) is True
        assert dispatched[-1].include_user_notes is False
        assert dispatched[-1].context.notes_user == ""
    finally:
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P02: Per-origin scope consent prevents silent notes inheritance ──────────


def test_p02_switching_ai_services_reconfirms_expanded_minutes_and_notes_scope(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p02")
    cfg.set("llm.api_key", "sk-test")
    cfg.set("llm.model_name", "gpt-test")
    history = HistoryStore(db_path=tmp_path / "p02.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))
    page = MeetingPage(cfg, controller)

    dialogs_seen: list[tuple[str, str, bool]] = []

    def _fake_exec(box: QMessageBox) -> int:
        cbs = [
            cb for cb in box.findChildren(QCheckBox)
            if "我的笔记" in (cb.text() or "")
        ]
        dialogs_seen.append((box.text(), box.informativeText(), bool(cbs)))
        for btn in box.buttons():
            if box.buttonRole(btn) == QMessageBox.ButtonRole.AcceptRole:
                monkeypatch.setattr(box, "clickedButton", lambda b=btn: b)
                break
        return 0

    monkeypatch.setattr(QMessageBox, "exec", _fake_exec)

    try:
        mid = _seed_meeting(controller, history, title="跨服务授权测试", notes_user="仅给A服务的私人笔记")
        page.refresh()
        page.show_meeting(mid)

        # Step 1: Service A general minutes -> 1 dialog that discloses notes, without a notes checkbox.
        cfg.set("llm.api_url", "https://service-a.example.org/v1")
        idx_gen = _control(page, QComboBox, "会议模板").findData(GENERAL_TEMPLATE_ID)
        _control(page, QComboBox, "会议模板").setCurrentIndex(idx_gen)
        page.trigger_generate()
        assert len(dialogs_seen) == 1
        assert dialogs_seen[-1][2] is False
        assert "将同时发送「我的笔记」" in dialogs_seen[-1][1]
        assert dispatched[-1].context.notes_user == "仅给A服务的私人笔记"
        controller.remove_from_queue(mid)

        # Step 2: Switch to Service B for refinement -> 1 narrow dialog without notes disclosure.
        cfg.set("llm.api_url", "https://service-b.example.org/v1")
        idx_ref = _control(page, QComboBox, "会议模板").findData(REFINE_TEMPLATE_ID)
        _control(page, QComboBox, "会议模板").setCurrentIndex(idx_ref)
        page.trigger_generate()
        assert len(dialogs_seen) == 2
        assert dialogs_seen[-1][2] is False
        assert "我的笔记" not in dialogs_seen[-1][0]
        assert "我的笔记" not in dialogs_seen[-1][1]
        assert dispatched[-1].context.notes_user == ""
        controller.remove_from_queue(mid)

        # Step 3: Service B general minutes -> MUST prompt again (scope expands from refine -> minutes)
        # and follow the saved notes setting, which stays on.
        assert controller.remote_host_needing_confirmation(template_id=GENERAL_TEMPLATE_ID) == "https://service-b.example.org"
        _control(page, QComboBox, "会议模板").setCurrentIndex(idx_gen)
        page.trigger_generate()
        assert len(dialogs_seen) == 3
        assert dialogs_seen[-1][2] is False
        assert "将同时发送「我的笔记」" in dialogs_seen[-1][1]
        assert dispatched[-1].include_user_notes is True
        assert dispatched[-1].context.notes_user == "仅给A服务的私人笔记"
        assert cfg.get("meeting.send_user_notes") is True
    finally:
        page.close()
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P03: Queued local jobs never reroute to remote when config changes ───────


def test_p03_local_queued_job_pauses_instead_of_rerouting_to_confirmed_remote(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p03")
    cfg.set("llm.api_url", "https://confirmed.example.org/v1")
    cfg.set("llm.api_key", "sk-remote")
    cfg.set("llm.model_name", "gpt-test")
    confirm_remote_host(cfg, "https://confirmed.example.org", scope=REMOTE_SCOPE_MINUTES_NOTES)

    # Switch to local loopback before queueing two meetings.
    cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")

    history = HistoryStore(db_path=tmp_path / "p03.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))

    try:
        m1 = _seed_meeting(controller, history, title="本地第一场", notes_user="本机私密笔记1")
        m2 = _seed_meeting(controller, history, title="本地第二场", notes_user="本机私密笔记2")

        assert controller.generate(m1) is True
        assert controller.generate(m2) is True
        assert len(dispatched) == 1
        assert dispatched[0].api_url == "http://127.0.0.1:11434/v1"
        queued_m2 = controller.queued_generation(m2)
        assert queued_m2 is not None and queued_m2.target_origin == "local"

        # Mid-queue, user switches config back to the already-confirmed remote service and cancels m1.
        cfg.set("llm.api_url", "https://confirmed.example.org/v1")
        controller.cancel_generation()

        # m2 MUST NOT be dispatched to https://confirmed.example.org/v1!
        assert len(dispatched) == 1
        after_m2 = controller.queued_generation(m2)
        assert after_m2 is not None and after_m2.failed is True
        assert "本机模型排队" in after_m2.last_error
    finally:
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


def test_p02_auto_minutes_requires_consent_when_enabling_notes(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "auto")
    origin = "https://example.org"
    cfg.set("llm.api_url", origin + "/v1")
    cfg.set("meeting.send_user_notes", False)
    settings = SettingsWindow(cfg)
    messages = []
    replies = iter([True, False, True])
    monkeypatch.setattr(settings, "_confirm", lambda title, text, **kwargs: messages.append(text) or next(replies))
    try:
        settings.polish_page.minutes_auto_row.setChecked(True)
        assert "不包含「我的笔记」" in messages[0]
        assert cfg.get("meeting.confirmed_remote_scopes")[origin] == "minutes"
        toggle = settings.polish_page.minutes_send_notes_row
        toggle.setChecked(True)
        assert "将同时发送「我的笔记」" in messages[1]
        assert not toggle.isChecked() and not cfg.get("meeting.send_user_notes")
        assert cfg.get("meeting.confirmed_remote_scopes")[origin] == "minutes"
        toggle.setChecked(True)
        assert len(messages) == 3 and cfg.get("meeting.send_user_notes")
        assert cfg.get("meeting.confirmed_remote_scopes")[origin] == REMOTE_SCOPE_MINUTES_NOTES
    finally:
        settings.close()
        _stop_cfg_timer(cfg)


def test_legacy_authorizations_and_untargeted_jobs_do_not_expand_on_upgrade(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "legacy")
    origin = "https://old.example.org"
    cfg.set("llm.api_url", origin + "/v1")
    cfg.set("llm.api_key", "sk-test")
    cfg.set("llm.model_name", "test")
    cfg.set("meeting.confirmed_remote_hosts", [origin])
    cfg.set("meeting.notes_choice_made", True)
    cfg.set("meeting.send_user_notes", True)
    history = HistoryStore(db_path=tmp_path / "old.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))
    try:
        mid = _seed_meeting(controller, history, title="旧版授权", notes_user="个人笔记")
        assert controller.remote_host_needing_confirmation(template_id=GENERAL_TEMPLATE_ID) == origin
        assert not controller.generate(mid, include_user_notes=True)
        assert not dispatched
        confirm_remote_host(cfg, origin, scope=REMOTE_SCOPE_MINUTES_NOTES)
        controller.store.enqueue_generation(mid, GENERAL_TEMPLATE_ID, priority=QUEUE_PRIORITY_USER, include_notes=True)
        assert controller.store.flush()
        controller.resume_generation_queue()
        assert not dispatched
        assert "未记录目标服务" in controller.queued_generation(mid).last_error

        assert controller.generate(mid)
        assert controller.blocks_data_restore()
        assert dispatched[0].context.notes_user == "个人笔记"
        second = _seed_meeting(controller, history, title="排队时不含笔记", notes_user="不应补发")
        cfg.set("meeting.send_user_notes", False)
        assert controller.generate(second)
        cfg.set("meeting.send_user_notes", True)
        controller.cancel_generation()
        assert len(dispatched) == 2 and dispatched[-1].context.notes_user == ""
        controller.cancel_generation()
        assert not controller.blocks_data_restore()
    finally:
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P04: Failed secret migration never writes replacement key in plaintext ───


class _FailingSecretStore:
    def __init__(self) -> None:
        self.can_write = False
        self.saved = ""

    def read(self) -> str | None:
        return self.saved

    def write(self, value: str) -> bool:
        if not self.can_write:
            return False
        self.saved = value
        return True


def test_p04_failed_migration_never_writes_new_key_to_disk_and_supports_recovery(qapp, tmp_path):
    cfg_dir = tmp_path / "cfg-p04"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(json.dumps({"llm": {"api_key": "sk-legacy-old"}}), encoding="utf-8")

    store = _FailingSecretStore()
    cfg = Config(config_dir=cfg_dir, secret_store=store)
    win = SettingsWindow(cfg, defer_heavy_pages=True)

    try:
        assert cfg.has_legacy_plaintext_key is True
        assert cfg.legacy_key_migration_failed is True

        # User types a brand-new replacement key while Credential Manager still fails.
        win.polish_page.llm_key_edit.setText("sk-brand-new-secret")
        win.flush_llm_fields()
        cfg.save_immediate()

        on_disk = json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))
        # New secret MUST NEVER be written in plaintext to config.json!
        assert "sk-brand-new-secret" not in json.dumps(on_disk)
        assert on_disk["llm"]["api_key"] == "sk-legacy-old"
        assert cfg.get("llm.api_key") == "sk-brand-new-secret"
        status_text = win.polish_page.llm_test_status.text()
        assert "旧版" in status_text and "明文" in status_text
        assert win.polish_page.secret_retry_btn.isHidden() is False
        assert win.polish_page.secret_clear_file_btn.isHidden() is False

        # Clicking "清理配置文件明文" scrubs sk-legacy-old from disk immediately.
        win.polish_page.secret_clear_file_btn.click()
        on_disk_cleared = json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))
        assert on_disk_cleared["llm"]["api_key"] == ""
        assert cfg.has_legacy_plaintext_key is False

        # Once Credential Manager recovers, retry_secret_migration persists the active key.
        store.can_write = True
        win.polish_page.secret_retry_btn.click()
        assert store.saved == "sk-brand-new-secret"
        assert cfg.secret_persist_failed is False
    finally:
        win.close()
        _stop_cfg_timer(cfg)


# ── P05, P06, P07: History raw edit, merge speakers, and paragraph deletion ──


def test_p05_editing_raw_history_clears_stale_polished_text_everywhere(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p05")
    cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
    cfg.set("llm.model_name", "qwen2.5:7b")

    history = HistoryStore(db_path=tmp_path / "p05.db")
    history.enqueue(
        SegmentRecord(
            session_id="sess-budget",
            seq=0,
            created_at=10_000,
            captured_at=9_000,
            duration_ms=1000,
            raw_text="项目预算是5万",
            polished_text="项目预算是5万。",
            speaker_id=1,
        )
    )
    assert history.flush()

    hist_win = HistoryWindow(history, config=cfg)
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))

    try:
        hist_win.refresh()
        hist_win.session_items()[0].listWidget().setCurrentItem(hist_win.session_items()[0])
        # Switch to 原文 view, edit 5万 -> 50万, and save.
        next(btn for btn in hist_win.findChildren(QPushButton) if btn.text() == "原文").click()
        assert hist_win.edit_selected_session("项目预算是50万")
        assert history.flush()

        segs = history.get_session_segments("sess-budget")
        assert segs[0].raw_text == "项目预算是50万"
        assert segs[0].polished_text == ""
        summaries = history.list_sessions()
        assert "50万" in summaries[0].preview and "5万。" not in summaries[0].preview

        # Promote to meeting and verify both general minutes and refine read 50万.
        rec = controller.store.create_meeting_from_sessions(["sess-budget"])
        assert rec is not None and controller.store.flush()
        assert controller.generate(rec.id, template_id=GENERAL_TEMPLATE_ID) is True
        assert "50万" in dispatched[-1].lines[0].text
        controller.cancel_generation()
        assert controller.generate(rec.id, template_id=REFINE_TEMPLATE_ID) is True
        assert "50万" in dispatched[-1].lines[0].text
    finally:
        hist_win.close()
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


def test_p06_merging_history_sessions_remaps_speakers_without_collision(tmp_path):
    history = HistoryStore(db_path=tmp_path / "p06.db")
    from sayink.meeting_store import MeetingStore

    mstore = MeetingStore(history)
    try:
        for sid, base_ts, turns in (
            ("s1", 10_000, [(1, "我是甲"), (2, "我是乙")]),
            ("s2", 20_000, [(1, "我是丙"), (2, "我是丁")]),
        ):
            for seq, (spk, txt) in enumerate(turns):
                history.enqueue(
                    SegmentRecord(
                        session_id=sid,
                        seq=seq,
                        created_at=base_ts + seq * 1000,
                        captured_at=base_ts + seq * 1000,
                        duration_ms=800,
                        raw_text=txt,
                        speaker_id=spk,
                    )
                )
        assert history.flush()

        # Direct promotion of ["s1", "s2"] produces speaker IDs [1, 2, 3, 4].
        direct = mstore.create_meeting_from_sessions(["s1", "s2"])
        assert direct is not None and mstore.flush()
        direct_speakers = [s.speaker_id for s in mstore.get_segments(direct.id)]
        assert direct_speakers == [1, 2, 3, 4]

        # Merging s1 + s2 first and then promoting MUST also preserve 4 distinct speakers [1, 2, 3, 4]!
        assert history.enqueue_merge_sessions("s1", ["s1", "s2"]) > 0
        assert history.flush()
        merged_rec = mstore.create_meeting_from_sessions(["s1"])
        assert merged_rec is not None and mstore.flush()
        merged_speakers = [s.speaker_id for s in mstore.get_segments(merged_rec.id)]
        assert merged_speakers == [1, 2, 3, 4]
    finally:
        history.close(timeout=5)


def test_p07_deleting_middle_or_first_paragraph_preserves_speaker_and_timestamp(qapp, tmp_path):
    cfg = Config(config_dir=tmp_path / "cfg-p07")
    history = HistoryStore(db_path=tmp_path / "p07.db")
    from sayink.meeting_store import MeetingStore
    from sayink.minutes_prompts import transcript_lines

    mstore = MeetingStore(history)
    base = 100_000
    for seq, (offset_ms, spk, txt) in enumerate(
        [
            (0, 1, "第一段甲在零秒发言"),
            (5_000, 2, "第二段乙在五秒发言"),
            (10_000, 3, "第三段丙在十秒发言"),
        ]
    ):
        history.enqueue(
            SegmentRecord(
                session_id="sess-3turns",
                seq=seq,
                created_at=base + offset_ms + 1000,
                captured_at=base + offset_ms,
                duration_ms=1000,
                raw_text=txt,
                speaker_id=spk,
            )
        )
    assert history.flush()

    hist_win = HistoryWindow(history, config=cfg)
    try:
        hist_win.refresh()
        hist_win.session_items()[0].listWidget().setCurrentItem(hist_win.session_items()[0])
        # Delete the middle turn (乙 at 00:05).
        assert hist_win.edit_selected_session("第一段甲在零秒发言\n\n第三段丙在十秒发言")
        assert history.flush()

        rec = mstore.create_meeting_from_sessions(["sess-3turns"])
        assert rec is not None and mstore.flush()
        lines = transcript_lines(mstore.get_segments(rec.id), rec.started_at)
        assert [(ln.speaker_id, ln.offset_ms, ln.text) for ln in lines] == [
            (1, 0, "第一段甲在零秒发言"),
            (3, 10_000, "第三段丙在十秒发言"),
        ]
    finally:
        hist_win.close()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P08, P09, P10: Multi-version artifacts, batch template, export/reimport ──


def test_p08_multiple_note_versions_remain_searchable_switchable_and_batch_queueable(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p08")
    cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
    cfg.set("llm.model_name", "qwen2.5:7b")

    history = HistoryStore(db_path=tmp_path / "p08.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))

    try:
        mid = _seed_meeting(controller, history, title="版本管理会议")
        store = controller.store

        store.save_notes(mid, template_id="general", model="m", json_payload="{}", markdown="# 标题\n\n通用纪要A独有词")
        store.save_notes(
            mid,
            template_id="refine",
            model="m",
            json_payload='{"kind": "refine"}',
            markdown="# 标题\n\n原文精整B独有词",
        )
        store.save_notes(mid, template_id="general", model="m", json_payload="{}", markdown="# 标题\n\n通用纪要C独有词")
        assert store.flush()

        versions = store.list_note_versions(mid)
        assert len(versions) == 3
        # All 3 historical artifacts remain searchable!
        assert [m.id for m in store.search_meetings("通用纪要A独有词")] == [mid]
        assert [m.id for m in store.search_meetings("原文精整B独有词")] == [mid]
        assert [m.id for m in store.search_meetings("通用纪要C独有词")] == [mid]

        # Can activate Version A directly even after B and C were generated!
        ver_a = next(v for v in versions if "通用纪要A独有词" in v.markdown)
        assert controller.activate_note_version(mid, ver_a.id) is True
        active = store.get_notes(mid)
        assert active is not None and "通用纪要A独有词" in active.markdown

        # Meetings that ONLY have 原文精整 are NOT skipped when batch-queuing 通用纪要!
        m_ref1 = _seed_meeting(controller, history, title="仅精整1")
        m_ref2 = _seed_meeting(controller, history, title="仅精整2")
        for r_id in (m_ref1, m_ref2):
            store.save_notes(
                r_id,
                template_id="refine",
                model="m",
                json_payload='{"kind": "refine"}',
                markdown="精整内容",
            )
        assert store.flush()
        queued, skipped = controller.enqueue_minutes([m_ref1, m_ref2], template_id=GENERAL_TEMPLATE_ID)
        assert (queued, skipped) == (2, 0)
    finally:
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


@pytest.mark.parametrize("legacy", [True, False])
def test_p08_switching_versions_keeps_stale_warning_after_speaker_split(tmp_path, legacy):
    cfg = Config(config_dir=tmp_path / "cfg")
    history = HistoryStore(db_path=tmp_path / "versions.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    store = controller.store
    try:
        mid = _seed_meeting(controller, history, title="区分两位负责人", text="我负责项目预算。我负责现场验收。")
        segments = store.get_segments(mid)
        payload = "{}" if legacy else snapshot_payload(segments, "{}")
        for name in ("原版", "新版"):
            store.save_notes(mid, template_id="general", model="m", json_payload=payload, markdown=f"# {name}")
            assert store.flush()
        original = next(v.id for v in store.list_note_versions(mid) if "原版" in v.markdown)
        assert not controller.stale_minutes_banner(mid)
        assert controller.split_segment(segments[0], 8, 1, None)
        assert store.get_notes(mid).transcript_changed
        assert controller.activate_note_version(mid, original)
        assert store.get_notes(mid).transcript_changed
        assert controller.stale_minutes_banner(mid)
        assert "待核对：文字稿已更正" in controller.export_markdown(mid)
    finally:
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


def test_p09_batch_mode_syncs_and_displays_explicit_template_choice(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p09")
    cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
    cfg.set("llm.model_name", "qwen2.5:7b")

    history = HistoryStore(db_path=tmp_path / "p09.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))
    page = MeetingPage(cfg, controller)

    try:
        m1 = _seed_meeting(controller, history, title="批量一")
        m2 = _seed_meeting(controller, history, title="批量二")
        page.refresh()
        page.show_meeting(m1)

        # User picks 原文精整 in detail view, then enters batch mode and clicks 生成.
        ref_idx = _control(page, QComboBox, "会议模板").findData(REFINE_TEMPLATE_ID)
        _control(page, QComboBox, "会议模板").setCurrentIndex(ref_idx)
        assert _control(page, QComboBox, "批量生成模板").currentData() == REFINE_TEMPLATE_ID
        assert "整理" in _control(page, QPushButton, "为选中的会议生成纪要").text()

        page.set_batch_mode(True)
        page.select_loaded_meetings()
        page.trigger_batch_generate()

        assert len(dispatched) == 1
        assert dispatched[0].template.id == REFINE_TEMPLATE_ID
        q2 = controller.queued_generation(m2 if dispatched[0].title_fallback == "批量一" else m1)
        assert q2 is not None and q2.template_id == REFINE_TEMPLATE_ID
    finally:
        page.close()
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


def test_p10_batch_export_privacy_filter_and_lossless_multi_meeting_reimport(qapp, tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p10")
    history = HistoryStore(db_path=tmp_path / "p10-src.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    page = MeetingPage(cfg, controller)

    try:
        m1 = _seed_meeting(
            controller,
            history,
            title="评审会一",
            agenda="核对预算",
            notes_user="私人备注1：仅供内部参考。",
            text="发言甲确认上线窗口。",
        )
        m2 = _seed_meeting(
            controller,
            history,
            title="评审会二",
            agenda="核对排期",
            notes_user="私人备注2：底线不能外传。",
            text="发言乙确认验收标准。",
        )
        controller.store.save_notes(m1, template_id="general", model="m", json_payload="{}", markdown="# 评审会一\n\n## 要点\n\n- 结论一")
        assert controller.store.flush()

        page.refresh()
        # Default batch export checkbox is unchecked -> omits private notes!
        assert _control(page, QCheckBox, "批量导出时包含我的笔记").isChecked() is False

        md_filtered = tmp_path / "batch-filtered.md"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(md_filtered), "Markdown (*.md)"))
        page.set_batch_mode(True)
        page.select_loaded_meetings()
        _control(page, QPushButton, "导出选中的会议").click()
        filtered_text = md_filtered.read_text(encoding="utf-8")
        assert "私人备注1" not in filtered_text and "私人备注2" not in filtered_text
        assert "发言甲确认上线窗口" in filtered_text and "发言乙确认验收标准" in filtered_text

        # When explicitly checked, private notes ARE included, and re-importing into a fresh DB
        # restores 2 separate meetings with agenda, notes_user, minutes, and clean transcripts!
        full_md = controller.export_meetings_markdown([m1, m2], include_user_notes=True)
        assert "私人备注1：仅供内部参考。" in full_md and "私人备注2：底线不能外传。" in full_md
        md_full_path = tmp_path / "batch-full.md"
        md_full_path.write_text(full_md, encoding="utf-8")

        docx_full_path = tmp_path / "batch-full.docx"
        write_docx_document(docx_full_path, title="导出合集", markdown_body=full_md)

        for sample_path in (md_full_path, docx_full_path):
            dst_hist = HistoryStore(db_path=tmp_path / f"reimport-{sample_path.suffix.lstrip('.')}.db")
            dst_ctrl = MeetingController(cfg, dst_hist, pending_segments=lambda: 0)
            try:
                imported = dst_ctrl.import_transcript_bundle(sample_path)
                assert len(imported) == 2
                by_title = {r.title: r for r in (dst_ctrl.store.get_meeting(x.id) for x in imported) if r is not None}
                assert set(by_title) == {"评审会一", "评审会二"}
                assert by_title["评审会一"].notes_user == "私人备注1：仅供内部参考。"
                assert by_title["评审会二"].notes_user == "私人备注2：底线不能外传。"
                assert by_title["评审会一"].agenda == "核对预算"
                restored_notes = dst_ctrl.store.get_notes(by_title["评审会一"].id)
                assert restored_notes is not None and "结论一" in restored_notes.markdown
                tx1 = dst_ctrl.transcript_text(by_title["评审会一"].id)
                tx2 = dst_ctrl.transcript_text(by_title["评审会二"].id)
                assert "私人备注1" not in tx1 and "私人备注2" not in tx2
            finally:
                dst_ctrl.shutdown()
                dst_hist.close(timeout=5)
    finally:
        page.close()
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P11: Per-meeting local_only lock ─────────────────────────────────────────


def test_p11_per_meeting_local_only_blocks_remote_and_lan_but_allows_loopback(tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg-p11")
    cfg.set("llm.api_url", "https://remote.example.org/v1")
    cfg.set("llm.api_key", "sk-remote")
    cfg.set("llm.model_name", "gpt-test")
    confirm_remote_host(cfg, "https://remote.example.org", scope=REMOTE_SCOPE_MINUTES_NOTES)

    history = HistoryStore(db_path=tmp_path / "p11.db")
    controller = MeetingController(cfg, history, pending_segments=lambda: 0)
    dispatched = []
    failures: list[tuple[str, str]] = []
    monkeypatch.setattr(MinutesGenerator, "generate", lambda _, request: dispatched.append(request))
    controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))

    try:
        mid = _seed_meeting(controller, history, title="董事会机密", notes_user="机密个人手记")
        assert controller.set_meeting_local_only(mid, True) is True
        rec = controller.store.get_meeting(mid)
        assert rec is not None and rec.local_only is True

        # Remote manual generation is blocked; batch generation skips it; default export strips notes.
        assert controller.generate(mid) is False
        assert len(dispatched) == 0
        assert failures and "仅限本机处理" in failures[-1][1]
        assert controller.enqueue_minutes([mid]) == (0, 1)
        assert "机密个人手记" not in controller.export_markdown(mid)

        # LAN endpoint is also blocked.
        cfg.set("llm.api_url", "http://192.168.1.50:11434/v1")
        confirm_remote_host(cfg, "http://192.168.1.50:11434", scope=REMOTE_SCOPE_MINUTES_NOTES)
        assert controller.generate(mid) is False
        assert len(dispatched) == 0

        # Loopback model on 127.0.0.1 is allowed!
        cfg.set("llm.api_url", "http://127.0.0.1:11434/v1")
        assert controller.generate(mid) is True
        assert len(dispatched) == 1
        assert dispatched[0].api_url == "http://127.0.0.1:11434/v1"
    finally:
        controller.shutdown()
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P12: Local workspace data backup & atomic validated restore ──────────────


def test_p12_backup_scrubs_api_keys_rejects_tampering_and_restores_live(tmp_path):
    src_cfg = Config(config_dir=tmp_path / "src-cfg")
    src_cfg.set("llm.api_key", "sk-top-secret-never-export")
    src_cfg.set("llm.api_url", "https://source.example.org/v1")
    src_cfg.set("meeting.auto_generate", True)
    src_cfg.set("meeting.send_user_notes", True)
    confirm_remote_host(src_cfg, "https://source.example.org", scope=REMOTE_SCOPE_MINUTES_NOTES)
    src_cfg.set("stt.glossary", [{"term": "SayInk", "variants": ["塞音"]}])
    src_hist = HistoryStore(db_path=tmp_path / "src.db")
    src_ctrl = MeetingController(src_cfg, src_hist, pending_segments=lambda: 0)

    dst_cfg = Config(config_dir=tmp_path / "dst-cfg")
    dst_cfg.set("llm.api_key", "sk-keep-destination-key")
    dst_cfg.set("llm.api_url", "https://destination.example.org/v1")
    dst_cfg.set("meeting.send_user_notes", False)
    confirm_remote_host(dst_cfg, "https://destination.example.org")
    grants = dst_cfg.get("meeting.confirmed_remote_scopes")
    dst_hist = HistoryStore(db_path=tmp_path / "dst.db")

    try:
        src_hist.enqueue(
            SegmentRecord(session_id="dict-1", seq=0, created_at=5000, raw_text="日常口述记录")
        )
        mid = _seed_meeting(src_ctrl, src_hist, title="备份会议", notes_user="备份笔记")
        src_ctrl.store.save_notes(mid, template_id="general", model="m", json_payload="{}", markdown="# 备份会议\n\n纪要正文")
        src_ctrl.store.enqueue_generation(
            mid, "general", priority=QUEUE_PRIORITY_USER, target_origin="https://source.example.org",
        )
        assert src_ctrl.store.flush()

        bkp_zip = tmp_path / "workspace-backup.zip"
        exp = export_data_backup(bkp_zip, config=src_cfg, history_store=src_hist)
        assert exp.history_sessions == 1
        assert exp.meetings_count == 1
        assert exp.glossary_entries == 1

        # Verify no API key is present anywhere inside the archive.
        with zipfile.ZipFile(bkp_zip, "r") as zf:
            exported_cfg_raw = zf.read("config.json").decode("utf-8")
            assert "sk-top-secret-never-export" not in exported_cfg_raw
            assert json.loads(exported_cfg_raw)["llm"]["api_key"] == ""
            assert "source.example.org" not in exported_cfg_raw
            assert "confirmed_remote_scopes" not in exported_cfg_raw
            assert "auto_generate" not in exported_cfg_raw
            archived_db = tmp_path / "archived.db"
            archived_db.write_bytes(zf.read("history.db"))
            manifest = json.loads(zf.read("backup_manifest.json"))
        db = sqlite3.connect(archived_db)
        try:
            assert db.execute("SELECT COUNT(*) FROM meeting_generation_queue").fetchone() == (0,)
            # Simulate an older backup with pending jobs and per-device permissions.
            db.execute("INSERT INTO meeting_generation_queue (meeting_id, template_id, priority, enqueued_at) "
                       "VALUES (?, 'general', 1, 10)", (mid,))
            db.commit()
        finally:
            db.close()
        old_zip = tmp_path / "older.zip"
        with zipfile.ZipFile(old_zip, "w") as old:
            for name, content in (
                ("history.db", archived_db.read_bytes()), ("config.json", json.dumps(src_cfg.get_all()).encode()),
            ):
                manifest["files"][name] = {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
                old.writestr(name, content)
            old.writestr("backup_manifest.json", json.dumps(manifest))

        # Tampering with config.json inside the zip MUST fail SHA-256 verification without corrupting dst.
        tampered_zip = tmp_path / "tampered.zip"
        with zipfile.ZipFile(bkp_zip, "r") as zin, zipfile.ZipFile(tampered_zip, "w") as zout:
            for item in zin.infolist():
                payload = zin.read(item.filename)
                if item.filename == "config.json":
                    payload = payload.replace(b"SayInk", b"Tamper")
                zout.writestr(item, payload)
        with pytest.raises(DataBackupError, match="校验不通过"):
            restore_data_backup(tampered_zip, config=dst_cfg, history_store=dst_hist)

        # Valid restore brings back history, meeting, minutes, glossary while preserving dst's API key!
        rst = restore_data_backup(bkp_zip, config=dst_cfg, history_store=dst_hist)
        assert (rst.history_sessions, rst.meetings_count, rst.glossary_entries) == (1, 1, 1)
        assert dst_cfg.get("llm.api_key") == "sk-keep-destination-key"
        assert dst_cfg.get("stt.glossary") == [{"term": "SayInk", "variants": ["塞音"]}]

        dst_mstore = MeetingStore(dst_hist)
        dst_mstore.enqueue_generation(mid, "general", priority=QUEUE_PRIORITY_USER)
        assert dst_mstore.flush() and dst_mstore.queued_generation(mid)
        restore_data_backup(old_zip, config=dst_cfg, history_store=dst_hist)
        assert dst_cfg.get("llm.api_url") == "https://destination.example.org/v1"
        assert dst_cfg.get("llm.api_key") == "sk-keep-destination-key"
        assert dst_cfg.get("meeting.confirmed_remote_scopes") == grants
        assert not dst_cfg.get("meeting.send_user_notes")
        assert not dst_cfg.get("meeting.auto_generate")
        assert dst_mstore.queued_generation(mid) is None
        restored_m = dst_mstore.get_meeting(mid)
        assert restored_m is not None and restored_m.title == "备份会议"
        restored_n = dst_mstore.get_notes(mid)
        assert restored_n is not None and "纪要正文" in restored_n.markdown
    finally:
        src_ctrl.shutdown()
        src_hist.close(timeout=5)
        dst_hist.close(timeout=5)
        _stop_cfg_timer(src_cfg)
        _stop_cfg_timer(dst_cfg)


def test_p12_failed_restore_keeps_original_records_and_preferences(tmp_path, monkeypatch):
    cfg = Config(config_dir=tmp_path / "cfg")
    history = HistoryStore(db_path=tmp_path / "meeting.db")
    store = MeetingStore(history)
    try:
        store.create_meeting(title="备份里的会议")
        backup = tmp_path / "source.zip"
        export_data_backup(backup, config=cfg, history_store=history)
        cfg.set("stt.glossary", [{"term": "新词", "variants": []}])
        assert cfg.save_immediate()
        local = store.create_meeting(title="备份之后新建的会议")
        assert store.flush()

        def verify_preserved():
            assert store.get_meeting(local.id).title == "备份之后新建的会议"
            assert cfg.get("stt.glossary")[0]["term"] == "新词"
            raw = json.loads((tmp_path / "cfg" / "config.json").read_text(encoding="utf-8"))
            assert raw["stt"]["glossary"] == cfg.get("stt.glossary")

        with monkeypatch.context() as m:
            m.setattr(cfg, "save_immediate", lambda: False)
            with pytest.raises(DataBackupError, match="无法保存配置"):
                restore_data_backup(backup, config=cfg, history_store=history)
        verify_preserved()

        delayed = []
        with monkeypatch.context() as m:
            m.setattr(history, "enqueue_write", lambda fn, **kwargs: delayed.append(fn) or 0)
            with pytest.raises(DataBackupError, match="数据库失败"):
                restore_data_backup(backup, config=cfg, history_store=history)
        assert history.flush_ticket(history.enqueue_write(delayed.pop()))
        verify_preserved()

        ticket = history.enqueue_write(lambda conn: conn.execute(
            "CREATE TRIGGER refuse_restore BEFORE INSERT ON meetings BEGIN SELECT RAISE(ABORT,'blocked'); END"
        ))
        assert history.flush_ticket(ticket)
        with pytest.raises(DataBackupError, match="数据库失败"):
            restore_data_backup(backup, config=cfg, history_store=history)
        verify_preserved()
    finally:
        history.close(timeout=5)
        _stop_cfg_timer(cfg)


# ── P13, P14 & Headless mock __mro__ guard ───────────────────────────────────


def test_p13_retired_model_cleanup_defers_until_replacement_asr_model_exists(tmp_path, monkeypatch):
    models = tmp_path / "models"
    retired = models / "sherpa-onnx-qwen3-asr-1.7B-int8-2026-03-25"
    retired.mkdir(parents=True)
    (retired / "decoder.int8.onnx").write_bytes(b"retired-weights")

    monkeypatch.setattr(sr, "user_models_dir", lambda: models)
    monkeypatch.setattr(sr, "_get_models_dir", lambda: models)
    monkeypatch.setattr(sr, "_portable_model_roots", list)
    monkeypatch.setattr("sayink.config.default_models_dir", lambda: models)

    # 1) Offline upgrade with ZERO replacement ASR model folders on disk preserves retired folder & warns.
    cfg1 = Config(config_dir=tmp_path / "cfg-p13-a", cleanup_retired_models=True)
    try:
        assert retired.is_dir()
        assert cfg1.retired_model_cleanup_deferred is True
        assert "尚未下载替代识别模型" in cfg1.retired_model_migration_notice
    finally:
        _stop_cfg_timer(cfg1)

    # Empty, partially downloaded and corrupt replacements must preserve the retired copy.
    active = models / "sherpa-onnx-funasr-nano-int8-2025-12-30"
    active.mkdir(parents=True)
    info = sr.get_model_info("funasr-nano")
    files = {"encoder.onnx": b"valid-test-weights", "tokens.txt": b"valid-test-vocabulary"}
    monkeypatch.setitem(info, "files", list(files))
    monkeypatch.setitem(info, "sha256", {k: hashlib.sha256(v).hexdigest() for k, v in files.items()})
    for index, entry in enumerate((None, ("tokens.txt", files["tokens.txt"]), ("encoder.onnx", b"broken"))):
        if entry:
            (active / entry[0]).write_bytes(entry[1])
        cfg = Config(config_dir=tmp_path / f"partial-{index}", cleanup_retired_models=True)
        assert cfg.retired_model_cleanup_deferred and retired.is_dir()
        _stop_cfg_timer(cfg)
    (active / "encoder.onnx").write_bytes(files["encoder.onnx"])
    cfg2 = Config(config_dir=tmp_path / "cfg-p13-b", cleanup_retired_models=True)
    try:
        assert not retired.exists()
        assert active.is_dir()
        assert cfg2.retired_model_cleanup_deferred is False
    finally:
        _stop_cfg_timer(cfg2)


def test_p14_engine_page_renders_benchmark_scope_note_and_headless_handles_mock_without_mro(qapp, tmp_path):
    cfg = Config(config_dir=tmp_path / "cfg-p14")
    win = SettingsWindow(cfg, defer_heavy_pages=True)
    try:
        note = win.model_page.benchmark_note_label.text()
        assert "Fun-ASR-Nano" in note and "FireRedASR2" in note
        assert "双路" in note

        # Collaborator proxy without __mro__ on its class/callable must not crash _collaborator_attr_spec.
        mock_like = types.SimpleNamespace()
        assert "extra_attr" in _collaborator_attr_spec(mock_like, "extra_attr")
    finally:
        win.close()
        _stop_cfg_timer(cfg)
