"""MeetingController: lifecycle, marks, recluster on finalize, speaker rename,
minutes generation gating, remote-host confirmation; plus the MeetingPage
smoke under the offscreen platform."""

from __future__ import annotations

import json
import time

import numpy as np
import pytest
from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QLabel

from sayink.config import Config
from sayink.history_store import HistoryStore, SegmentRecord
from sayink.meeting_session import (
    MeetingCapabilities,
    MeetingController,
    MeetingOptions,
    MeetingState,
    minutes_settings,
    resolve_capabilities,
    safe_filename,
)
from sayink.meeting_store import STATUS_ENDED, STATUS_INTERRUPTED
from sayink.vad_segmenter import VAD_ENERGY, VAD_SILERO


def _pump(ms: int = 50) -> None:
    deadline = time.monotonic() + ms / 1000
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)


@pytest.fixture
def config(tmp_path):
    return Config(config_dir=tmp_path / "cfg")


@pytest.fixture
def history(tmp_path):
    store = HistoryStore(db_path=tmp_path / "history.db")
    yield store
    store.close(timeout=2.0)


@pytest.fixture
def controller(config, history):
    pending = {"n": 0}
    ctrl = MeetingController(config, history, pending_segments=lambda: pending["n"])
    ctrl._test_pending = pending
    yield ctrl
    ctrl.shutdown()


def _caps(**over) -> MeetingCapabilities:
    base = dict(
        model_id="funasr-nano", hotwords="", hotwords_supported=True, language="中文",
        language_supported=True, vad=VAD_ENERGY, speaker_model_available=False,
    )
    base.update(over)
    return MeetingCapabilities(**base)


def _row(meeting_id: str, seq: int, text: str, *, speaker_id: int, started_at: int) -> SegmentRecord:
    return SegmentRecord(
        session_id=meeting_id, seq=seq, created_at=started_at + (seq + 1) * 3000,
        raw_text=text, source="mixed", duration_ms=2000, trigger_mode="meeting",
        model="funasr-nano", speaker_id=speaker_id, captured_at=started_at + seq * 3000,
    )


def _result(title: str, template_id: str = "general"):
    from sayink.minutes_generator import MinutesResult

    return MinutesResult(json_payload='{"summary": "ok"}', markdown=f"# {title}\n\nok", chunked=False,
                         duration_ms=1000, model="m", template_id=template_id)


LAN_URL = "http://192.168.1.10:8000/v1"
LONG_TEXT = "这一段是足够长的会议内容，用来触发会后自动生成纪要。" * 12


class TestCapabilities:
    def test_energy_fallback_when_silero_missing(self, config, monkeypatch):
        monkeypatch.setattr("sayink.meeting_session.aux_model_path", lambda _mid: None)
        caps = resolve_capabilities(config, MeetingOptions(vad=VAD_SILERO), dictation_model_id="funasr-nano")
        assert caps.vad == VAD_ENERGY
        assert caps.speaker_model_available is False
        assert any("Silero" in n for n in caps.notes)
        assert any("说话人" in n for n in caps.notes)

    def test_model_defaults_to_dictation_and_language_defaults_to_zh(self, config, monkeypatch):
        monkeypatch.setattr("sayink.meeting_session.aux_model_path", lambda _mid: None)
        caps = resolve_capabilities(config, MeetingOptions(), dictation_model_id="qwen3-asr-0.6b")
        assert caps.model_id == "qwen3-asr-0.6b"
        assert caps.language == "zh"
        assert caps.hotwords_supported is True
        assert caps.language_supported is False

    def test_hotwords_note_when_model_cannot_use_them(self, config, monkeypatch):
        monkeypatch.setattr("sayink.meeting_session.aux_model_path", lambda _mid: None)
        opts = MeetingOptions(glossary=[{"term": "SayInk"}])
        caps = resolve_capabilities(config, opts, dictation_model_id="sensevoice")
        assert caps.hotwords == "SayInk"
        assert not caps.hotwords_supported
        assert any("热词" in n for n in caps.notes)

    def test_safe_filename_strips_path_characters(self):
        assert safe_filename('Q3 复盘: a/b*c?') == "Q3 复盘 a b c"
        assert safe_filename("") == "会议纪要"

    def test_minutes_settings_prefer_meeting_model(self, config):
        config.set("llm.api_url", "http://localhost:1234/v1")
        config.set("llm.api_key", "k")
        config.set("llm.model_name", "polish-model")
        assert minutes_settings(config)[2] == "polish-model"
        config.set("meeting.model_name", "big-model")
        assert minutes_settings(config)[2] == "big-model"


class TestLifecycle:
    def test_begin_creates_live_record_and_speaker_session(self, controller):
        states = []
        controller.state_changed.connect(states.append)
        record = controller.begin(MeetingOptions(title="周会", input_source="mixed"), _caps())
        assert controller.is_active
        assert controller.state is MeetingState.LIVE
        assert controller.current_id == record.id
        assert controller.speakers is not None
        assert controller.embedder is not None and controller.embedder.name == "mel"
        stored = controller.store.get_meeting(record.id)
        assert stored is not None and stored.title == "周会" and stored.status == "live"
        assert states == [MeetingState.LIVE]

    def test_speaker_load_failure_is_distinct_from_a_missing_download(self, controller, monkeypatch):
        from sayink.speaker_embedding import MelEmbedder

        monkeypatch.setattr("sayink.meeting_session.make_embedder", lambda *_args, **_kw: MelEmbedder())
        controller.begin(MeetingOptions(), _caps(speaker_model_available=True))
        assert not controller.capabilities.speaker_model_available
        assert controller.capabilities.speaker_load_failed
        assert any("CAM++ 加载失败" in note for note in controller.capabilities.notes)

    def test_second_begin_refused_while_active(self, controller):
        controller.begin(MeetingOptions(), _caps())
        with pytest.raises(RuntimeError):
            controller.begin(MeetingOptions(), _caps())

    def test_pause_resume(self, controller):
        controller.begin(MeetingOptions(), _caps())
        controller.pause("设备中断")
        assert controller.state is MeetingState.PAUSED
        assert controller.paused_detail == "设备中断"
        controller.resume()
        assert controller.state is MeetingState.LIVE
        assert controller.paused_detail == ""

    def test_pause_updates_detail_while_already_paused(self, controller):
        controller.begin(MeetingOptions(), _caps())
        seen = []
        controller.state_changed.connect(seen.append)
        controller.pause("识别跟不上，已暂停采集 · 处理完会自动继续")
        controller.pause("音频设备打开失败 · 请检查设备后在会议页「继续采集」")
        assert controller.state is MeetingState.PAUSED
        assert controller.paused_detail == "音频设备打开失败 · 请检查设备后在会议页「继续采集」"
        assert seen[-1] is MeetingState.PAUSED

    def test_add_mark_records_offset_and_notice(self, controller):
        record = controller.begin(MeetingOptions(), _caps())
        notices = []
        controller.notice.connect(lambda t, d: notices.append((t, d)))
        offset = controller.add_mark("重点")
        assert offset is not None and offset >= 0
        controller.store.flush()
        marks = controller.store.get_marks(record.id)
        assert [m.note for m in marks] == ["重点"]
        assert notices and notices[0][0] == "已标记"

    def test_request_end_waits_for_pending_segments(self, controller):
        record = controller.begin(MeetingOptions(), _caps())
        ended = []
        controller.meeting_ended.connect(ended.append)
        controller._test_pending["n"] = 2
        controller.request_end()
        assert controller.state is MeetingState.DRAINING
        _pump(400)
        assert not ended
        controller._test_pending["n"] = 0
        _pump(500)
        assert ended == [record.id]
        assert controller.state is MeetingState.IDLE
        assert not controller.is_active
        stored = controller.store.get_meeting(record.id)
        assert stored is not None and stored.status == STATUS_ENDED and stored.ended_at

    def test_finalize_reclusters_speakers_and_drops_embeddings(self, controller, history):
        record = controller.begin(MeetingOptions(), _caps())
        speakers = controller.speakers
        base_a = np.zeros(24, dtype=np.float32)
        base_a[0] = 1.0
        base_b = np.zeros(24, dtype=np.float32)
        base_b[1] = 1.0
        # Speaker A twice, then a near-duplicate of A labelled as a new speaker
        # because online matching saw it before A's centroid settled.
        ids = [speakers.assign(base_a, ""), speakers.assign(base_b, ""), speakers.assign(base_a * 0.999, "")]
        for seq, sid in enumerate(ids):
            history.enqueue(_row(record.id, seq, f"t{seq}", speaker_id=sid, started_at=record.started_at))
        history.flush(timeout=2.0)
        controller.finalize()
        assert controller.speakers is None and controller.embedder is None
        rows = controller.store.get_segments(record.id)
        assert rows[0].speaker_id == rows[2].speaker_id
        assert rows[1].speaker_id != rows[0].speaker_id

    def test_abandon_on_exit_closes_record(self, controller):
        record = controller.begin(MeetingOptions(), _caps())
        controller.abandon_on_exit()
        assert not controller.is_active
        stored = controller.store.get_meeting(record.id)
        assert stored is not None and stored.ended_at
        assert stored.status == STATUS_INTERRUPTED

    def test_mark_interrupted_flags_stale_live_meetings(self, controller, history):
        record = controller.store.create_meeting(title="崩溃前")
        controller.store.flush()
        controller.mark_interrupted()
        controller.store.flush()
        stored = controller.store.get_meeting(record.id)
        assert stored is not None and stored.status == STATUS_INTERRUPTED

    def test_meeting_changed_emitted_on_history_commit(self, controller, history):
        record = controller.begin(MeetingOptions(), _caps())
        changed = []
        controller.meeting_changed.connect(changed.append)
        history.enqueue(_row(record.id, 0, "hi", speaker_id=1, started_at=record.started_at))
        history.flush(timeout=2.0)
        _pump(100)
        assert record.id in changed


class TestRenameAndExport:
    def _ended_meeting(self, controller, history, *, notes_json=None, markdown="", user_edited=False):
        record = controller.store.create_meeting(title="评审")
        for seq, (sid, text) in enumerate([(1, "方案 A 通过"), (2, "下周上线")]):
            history.enqueue(_row(record.id, seq, text, speaker_id=sid, started_at=record.started_at))
        controller.store.end_meeting(record.id, ended_at=record.started_at + 60_000)
        if markdown or notes_json:
            controller.store.save_notes(
                record.id, template_id="general", model="m",
                json_payload=json.dumps(notes_json, ensure_ascii=False) if notes_json else "",
                markdown=markdown, duration_ms=60_000, chunked=False,
            )
            if user_edited:
                controller.store.save_user_markdown(record.id, markdown)
        controller.store.flush()
        return record

    def test_rename_rerenders_json_notes(self, controller, history):
        payload = {
            "summary": "说话人1 说方案 A 通过。",
            "key_points": [{"text": "方案 A 通过", "ts": "00:00:00", "speaker_id": 1}],
            "decisions": [], "action_items": [], "questions": [], "timeline": [], "speaker_view": [],
        }
        record = self._ended_meeting(controller, history, notes_json=payload, markdown="# 评审\n说话人1 说方案 A 通过。")
        replaced = controller.rename_speaker(record.id, 1, "张三")
        assert replaced == 0
        notes = controller.store.get_notes(record.id)
        assert notes is not None and "张三" in notes.markdown and "说话人1" not in notes.markdown
        assert controller.speaker_names(record.id) == {1: "张三"}

    def test_rename_replaces_in_user_edited_notes(self, controller, history):
        record = self._ended_meeting(controller, history, markdown="说话人2 负责上线。\n说话人21 不是同一人。", user_edited=True)
        replaced = controller.rename_speaker(record.id, 2, "李四")
        assert replaced == 1
        notes = controller.store.get_notes(record.id)
        assert notes is not None
        assert notes.markdown.startswith("李四 负责上线。")
        assert "说话人21" in notes.markdown

    def test_rename_speaker_does_not_touch_notes_while_generating(self, controller, history):
        record = self._ended_meeting(
            controller, history, markdown="说话人2 负责上线。", user_edited=True,
        )
        controller._generating_for = record.id
        assert controller.rename_speaker(record.id, 2, "李四") is None
        assert controller.speaker_names(record.id) == {}
        notes = controller.store.get_notes(record.id)
        assert notes is not None and notes.markdown == "说话人2 负责上线。"
        assert notes.user_edited

    def test_export_includes_transcript_with_names(self, controller, history):
        record = self._ended_meeting(controller, history, markdown="# 评审\n\n## 摘要\n通过。")
        controller.rename_speaker(record.id, 1, "张三")
        text = controller.export_markdown(record.id)
        assert text.startswith("# 评审")
        assert "## 文字稿" in text
        assert "张三：方案 A 通过" in text
        assert "说话人2：下周上线" in text
        bare = controller.export_markdown(record.id, include_transcript=False)
        assert "## 文字稿" not in bare

    def test_export_without_notes_still_has_header(self, controller, history):
        record = self._ended_meeting(controller, history)
        text = controller.export_markdown(record.id)
        assert text.startswith("# 评审")
        assert "时长：00:01:00" in text

    def test_delete_meeting_removes_everything(self, controller, history):
        record = self._ended_meeting(controller, history, markdown="x")
        controller.delete_meeting(record.id)
        assert controller.store.get_meeting(record.id) is None
        assert controller.store.get_segments(record.id) == []
        assert controller.store.get_notes(record.id) is None


class TestGeneration:
    def test_generate_refuses_without_settings(self, controller, history):
        record = controller.store.create_meeting()
        history.enqueue(_row(record.id, 0, "hi", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id)
        controller.store.flush()
        failures = []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))
        assert controller.generate(record.id) is False
        assert failures and "未配置" in failures[0][1]

    def test_generate_refuses_empty_transcript(self, controller, config):
        config.set("llm.api_url", "http://localhost:1234/v1")
        config.set("llm.api_key", "k")
        config.set("llm.model_name", "m")
        record = controller.store.create_meeting()
        controller.store.end_meeting(record.id)
        controller.store.flush()
        failures = []
        controller.generation_failed.connect(lambda mid, msg: failures.append(msg))
        assert controller.generate(record.id) is False
        assert failures == ["文字稿为空，无法生成纪要"]

    def test_generate_dispatches_request_and_saves_result(self, controller, config, history, monkeypatch):
        config.set("llm.api_url", "http://localhost:1234/v1")
        config.set("llm.api_key", "k")
        config.set("llm.model_name", "m")
        config.set("meeting.template_id", "standup")
        record = controller.store.create_meeting(title="站会")
        history.enqueue(_row(record.id, 0, "昨天修了登录", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id, ended_at=record.started_at + 30_000)
        controller.store.flush()
        seen = {}

        def fake_generate(request):
            seen["request"] = request

        monkeypatch.setattr(controller._generator, "generate", fake_generate)
        assert controller.generate(record.id) is True
        assert controller.generate(record.id) is False
        assert controller.generating_for == record.id
        req = seen["request"]
        assert req.template.id == "standup"
        assert req.model_name == "m"
        assert [line.text for line in req.lines] == ["昨天修了登录"]
        assert req.chunk_chars == 8_000
        assert controller.generating_for == record.id

        from sayink.minutes_generator import MinutesResult

        done = []
        controller.generation_finished.connect(done.append)
        controller._on_generation_done(MinutesResult(
            json_payload='{"summary": "ok"}', markdown="# 站会\n\nok", chunked=False,
            duration_ms=1200, model="m", template_id="standup",
        ))
        assert done == [record.id]
        notes = controller.store.get_notes(record.id)
        assert notes is not None and notes.markdown.startswith("# 站会") and notes.template_id == "standup"
        assert controller.generating_for == ""

    def test_second_meeting_queues_behind_the_first_and_runs_next(
        self, controller, config, history, monkeypatch,
    ):
        config.set("llm.api_url", "http://localhost:1234/v1")
        config.set("llm.api_key", "k")
        config.set("llm.model_name", "m")
        first = controller.store.create_meeting(title="第一场")
        second = controller.store.create_meeting(title="第二场")
        history.enqueue(_row(first.id, 0, "第一场内容", speaker_id=1, started_at=first.started_at))
        history.enqueue(_row(second.id, 0, "第二场内容", speaker_id=1, started_at=second.started_at))
        controller.store.end_meeting(first.id, ended_at=first.started_at + 1000)
        controller.store.end_meeting(second.id, ended_at=second.started_at + 1000)
        controller.store.flush()
        calls = []
        monkeypatch.setattr(controller._generator, "generate", calls.append)
        failures, queued = [], []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))
        controller.generation_queued.connect(queued.append)

        assert controller.generate(first.id) is True
        assert controller.generate(second.id) is True
        assert len(calls) == 1 and controller.generating_for == first.id
        assert failures == [] and queued == [second.id]
        assert controller.queue_position(second.id) == 1

        controller._on_generation_done(_result("第一场"))
        assert len(calls) == 2 and [line.text for line in calls[1].lines] == ["第二场内容"]
        assert controller.generating_for == second.id
        assert controller.store.queued_generation(first.id) is None

    def test_generate_refuses_a_live_meeting(self, controller, config, history, monkeypatch):
        config.set("llm.api_url", "http://localhost:1234/v1")
        config.set("llm.api_key", "k")
        config.set("llm.model_name", "m")
        record = controller.begin(MeetingOptions(), _caps())
        history.enqueue(_row(record.id, 0, "还在说", speaker_id=1, started_at=record.started_at))
        history.flush(timeout=2.0)
        calls = []
        monkeypatch.setattr(controller._generator, "generate", calls.append)
        failures = []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))

        assert controller.generate(record.id) is False
        assert calls == []
        assert controller.generating_for == ""
        assert failures and failures[0][0] == record.id
        assert "进行" in failures[0][1]

    def test_remote_host_confirmation_is_remembered(self, controller, config):
        config.set("llm.api_url", "https://api.example.com/v1")
        assert controller.remote_host_needing_confirmation() == "https://api.example.com"
        controller.confirm_remote_host("https://api.example.com")
        assert controller.remote_host_needing_confirmation() == ""
        assert config.get("meeting.confirmed_remote_hosts") == ["https://api.example.com"]
        # Downgrading https -> http on the same host must require fresh confirmation.
        config.set("llm.api_url", "http://api.example.com/v1")
        assert controller.remote_host_needing_confirmation() == "http://api.example.com"
        config.set("llm.api_url", "http://127.0.0.1:11434/v1")
        assert controller.remote_host_needing_confirmation() == ""
        config.set("llm.api_url", "http://localhost:11434/v1")
        assert controller.remote_host_needing_confirmation() == ""
        config.set("llm.api_url", "http://ollama:11434/v1")
        assert controller.remote_host_needing_confirmation() == "http://ollama:11434"

    def test_legacy_bare_confirmed_host_stays_valid_for_https_only(self, controller, config):
        config.set("meeting.confirmed_remote_hosts", ["api.example.com"])
        config.set("llm.api_url", "https://api.example.com/v1")
        assert controller.remote_host_needing_confirmation() == ""
        config.set("llm.api_url", "https://api.example.com:8443/v1")
        assert controller.remote_host_needing_confirmation() == "https://api.example.com:8443"
        config.set("llm.api_url", "http://api.example.com/v1")
        assert controller.remote_host_needing_confirmation() == "http://api.example.com"
        controller.confirm_remote_host("http://api.example.com")
        assert controller.remote_host_needing_confirmation() == ""

    def test_remote_host_confirmation_scopes_by_effective_port(self, controller, config):
        config.set("llm.api_url", "https://gateway.example.com:9443/v1")
        assert controller.remote_host_needing_confirmation() == "https://gateway.example.com:9443"
        controller.confirm_remote_host("https://gateway.example.com:9443")
        assert controller.remote_host_needing_confirmation() == ""
        assert config.get("meeting.confirmed_remote_hosts") == ["https://gateway.example.com:9443"]

        # Switching port on the same scheme+host must require fresh user confirmation.
        config.set("llm.api_url", "https://gateway.example.com:8443/v1")
        assert controller.remote_host_needing_confirmation() == "https://gateway.example.com:8443"
        controller.confirm_remote_host("gateway.example.com:8443")
        assert controller.remote_host_needing_confirmation() == ""
        assert "https://gateway.example.com:8443" in config.get("meeting.confirmed_remote_hosts")

        # Explicit default port (:443 for https, :80 for http) canonicalizes without port suffix.
        config.set("llm.api_url", "https://api.example.com:443/v1")
        assert controller.remote_host_needing_confirmation() == "https://api.example.com"
        controller.confirm_remote_host("https://api.example.com:443/v1")
        assert controller.remote_host_needing_confirmation() == ""
        assert "https://api.example.com" in config.get("meeting.confirmed_remote_hosts")
        config.set("llm.api_url", "https://api.example.com/v1")
        assert controller.remote_host_needing_confirmation() == ""

    def test_cancel_generation_is_not_reported_as_a_failure(self, controller):
        controller._generating_for = "abc"
        failures, cancelled = [], []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))
        controller.generation_cancelled.connect(cancelled.append)
        controller.cancel_generation()
        assert failures == []
        assert cancelled == ["abc"]
        assert controller.generating_for == ""


class TestGenerationQueue:
    """Automatic end-of-meeting minutes and the one-at-a-time queue."""

    @pytest.fixture
    def calls(self, controller, monkeypatch):
        calls = []
        monkeypatch.setattr(controller._generator, "generate", calls.append)
        return calls

    @staticmethod
    def _configure(config, *, url=LAN_URL, auto=True, template="general"):
        from sayink.meeting_session import confirm_remote_host

        config.set("llm.api_url", url)
        config.set("llm.api_key", "k")
        config.set("llm.model_name", "m")
        config.set("meeting.auto_generate", auto)
        config.set("meeting.template_id", template)
        if url == LAN_URL:
            confirm_remote_host(config, url)

    @staticmethod
    def _ended(controller, history, title, text=LONG_TEXT):
        record = controller.store.create_meeting(title=title)
        history.enqueue(_row(record.id, 0, text, speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id, ended_at=record.started_at + 120_000)
        controller.store.flush()
        return record

    @staticmethod
    def _live_meeting_ends(controller, history, text=LONG_TEXT):
        record = controller.begin(MeetingOptions(), _caps())
        history.enqueue(_row(record.id, 0, text, speaker_id=1, started_at=record.started_at))
        history.flush(timeout=2.0)
        controller.finalize()
        return record

    @staticmethod
    def _enqueue_auto(controller, record, template="general"):
        from sayink.meeting_store import QUEUE_PRIORITY_AUTO

        from sayink.meeting_session import generation_target_token

        controller.store.enqueue_generation(
            record.id, template, priority=QUEUE_PRIORITY_AUTO, target_origin=generation_target_token(controller._config),
        )
        controller.store.flush()

    def test_meeting_end_queues_default_template_and_starts_it(self, controller, config, history, calls):
        self._configure(config, template="standup")
        queued = []
        controller.generation_queued.connect(queued.append)
        record = self._live_meeting_ends(controller, history)
        assert queued == [record.id]
        assert len(calls) == 1 and calls[0].template.id == "standup"
        assert controller.generating_for == record.id
        job = controller.store.queued_generation(record.id)
        assert job is not None and job.automatic
        controller._on_generation_done(_result("会议", "standup"))
        assert controller.store.queued_generation(record.id) is None
        assert controller.store.get_notes(record.id).template_id == "standup"

    @pytest.mark.parametrize("auto, model, text", [
        (False, "m", LONG_TEXT),       # switch off (the default)
        (True, "", LONG_TEXT),         # AI service not configured
        (True, "m", "就一句话。"),      # too short to be worth a request
    ])
    def test_meeting_end_does_not_queue_without_switch_service_or_content(
        self, controller, config, history, calls, auto, model, text,
    ):
        self._configure(config, auto=auto)
        config.set("llm.model_name", model)
        record = self._live_meeting_ends(controller, history, text=text)
        assert calls == [] and controller.store.queued_generation(record.id) is None

    def test_auto_generation_is_off_by_default(self, config):
        assert config.get("meeting.auto_generate") is False

    def test_back_to_back_meetings_are_generated_in_order(self, controller, config, history, calls):
        self._configure(config)
        first = self._live_meeting_ends(controller, history)
        second = self._live_meeting_ends(controller, history)
        assert len(calls) == 1 and controller.generating_for == first.id
        assert controller.queue_position(second.id) == 1
        controller._on_generation_done(_result("第一场"))
        assert len(calls) == 2 and controller.generating_for == second.id
        controller._on_generation_done(_result("第二场"))
        assert controller.generating_for == "" and controller.store.generation_queue() == []
        assert controller.store.get_notes(first.id) is not None and controller.store.get_notes(second.id) is not None

    def test_user_request_runs_before_waiting_automatic_jobs(self, controller, config, history, calls):
        self._configure(config)
        running = self._ended(controller, history, "进行中的")
        auto = self._ended(controller, history, "自动排队")
        user = self._ended(controller, history, "手动请求")
        assert controller.generate(running.id) is True
        self._enqueue_auto(controller, auto)
        assert controller.generate(user.id) is True
        assert controller.queue_position(user.id) == 1 and controller.queue_position(auto.id) == 2
        controller._on_generation_done(_result("进行中的"))
        assert controller.generating_for == user.id
        controller._on_generation_done(_result("手动请求"))
        assert controller.generating_for == auto.id

    def test_transient_failure_is_retried_later_then_left_for_the_user(self, controller, config, history, calls):
        from sayink.meeting_session import AUTO_RETRY_DELAYS_MS

        self._configure(config)
        failures, queued = [], []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))
        controller.generation_queued.connect(queued.append)
        record = self._live_meeting_ends(controller, history)
        for attempt, delay in enumerate(AUTO_RETRY_DELAYS_MS, start=1):
            before = int(time.time() * 1000)
            controller._generator.last_error_transient = True
            controller._on_generation_error("纪要生成超时，已完成的分段可在重试时继续使用")
            job = controller.store.queued_generation(record.id)
            assert job is not None and not job.failed and job.attempts == attempt
            assert job.not_before >= before + delay and "超时" in job.last_error
            assert failures == [] and queued[-1] == record.id
            assert controller.generating_for == "" and controller._retry_timer.isActive()
            controller.store.reschedule_generation(record.id, attempts=attempt, not_before=0, last_error=job.last_error)
            controller.store.flush()
            controller._pump_queue()
            assert controller.generating_for == record.id
        controller._generator.last_error_transient = True
        controller._on_generation_error("纪要生成超时，已完成的分段可在重试时继续使用")
        job = controller.store.queued_generation(record.id)
        assert job is not None and job.failed
        assert failures == [(record.id, "纪要生成超时，已完成的分段可在重试时继续使用")]
        assert len(calls) == 1 + len(AUTO_RETRY_DELAYS_MS)

    def test_permanent_failure_is_kept_and_the_queue_moves_on(self, controller, config, history, calls):
        self._configure(config)
        failures = []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))
        first = self._live_meeting_ends(controller, history)
        second = self._live_meeting_ends(controller, history)
        controller._generator.last_error_transient = False
        controller._on_generation_error("纪要生成失败: HTTP 401；请检查接口密钥")
        job = controller.store.queued_generation(first.id)
        assert job is not None and job.failed and "401" in job.last_error
        assert failures == [(first.id, "纪要生成失败: HTTP 401；请检查接口密钥")]
        assert controller.generating_for == second.id
        assert controller.queue_position(first.id) == 0

    def test_failed_user_request_stays_visible_and_does_not_retry(self, controller, config, history, calls):
        self._configure(config)
        record = self._ended(controller, history, "手动")
        assert controller.generate(record.id) is True
        controller._generator.last_error_transient = True
        controller._on_generation_error("纪要生成超时")
        job = controller.store.queued_generation(record.id)
        assert job is not None and job.failed and "超时" in job.last_error
        assert not job.automatic
        assert not controller._retry_timer.isActive()

    def test_unconfirmed_remote_host_is_never_sent_automatically(self, controller, config, history, calls):
        self._configure(config, url="https://api.example.com/v1")
        failures = []
        controller.generation_failed.connect(lambda mid, msg: failures.append((mid, msg)))
        record = self._live_meeting_ends(controller, history)
        assert calls == []
        job = controller.store.queued_generation(record.id)
        assert job is not None and job.failed
        assert failures and failures[0][0] == record.id and "api.example.com" in failures[0][1]
        controller.confirm_remote_host("api.example.com")
        assert controller.generate(record.id) is True and len(calls) == 1

    def test_local_model_waits_until_the_next_meeting_ends(self, controller, config, history, calls):
        self._configure(config, url="http://127.0.0.1:11434/v1")
        waiting = self._ended(controller, history, "上一场")
        self._enqueue_auto(controller, waiting)
        controller.begin(MeetingOptions(), _caps())
        controller._pump_queue()
        assert calls == []
        record = controller.current
        history.enqueue(_row(record.id, 0, LONG_TEXT, speaker_id=1, started_at=record.started_at))
        history.flush(timeout=2.0)
        controller.finalize()
        assert controller.generating_for == waiting.id
        assert controller.queue_position(record.id) == 1

    def test_new_meeting_pauses_a_local_automatic_job(self, controller, config, history, calls, monkeypatch):
        self._configure(config, url="http://localhost:11434/v1")
        cancelled, queued = [], []
        monkeypatch.setattr(controller._generator, "cancel", lambda: cancelled.append(True))
        controller.generation_cancelled.connect(lambda mid: cancelled.append(mid))
        controller.generation_queued.connect(queued.append)
        first = self._live_meeting_ends(controller, history)
        assert controller.generating_for == first.id
        controller.begin(MeetingOptions(), _caps())
        assert controller.generating_for == "" and cancelled == [True]
        assert queued[-1] == first.id
        job = controller.store.queued_generation(first.id)
        assert job is not None and not job.failed and job.attempts == 0

    def test_remote_automatic_job_keeps_running_during_a_new_meeting(self, controller, config, history, calls):
        self._configure(config)
        first = self._live_meeting_ends(controller, history)
        controller.begin(MeetingOptions(), _caps())
        assert controller.generating_for == first.id

    def test_cancelling_removes_the_job_and_starts_the_next(self, controller, config, history, calls):
        self._configure(config)
        cancelled = []
        controller.generation_cancelled.connect(cancelled.append)
        first = self._live_meeting_ends(controller, history)
        second = self._live_meeting_ends(controller, history)
        third = self._live_meeting_ends(controller, history)
        controller.remove_from_queue(third.id)
        assert controller.store.queued_generation(third.id) is None and cancelled == [third.id]
        controller.remove_from_queue(first.id)
        assert cancelled == [third.id, first.id]
        assert controller.store.queued_generation(first.id) is None
        assert controller.generating_for == second.id

    def test_deleting_the_running_meeting_starts_the_next(self, controller, config, history, calls):
        self._configure(config)
        first = self._live_meeting_ends(controller, history)
        second = self._live_meeting_ends(controller, history)
        controller.delete_meeting(first.id)
        assert controller.generating_for == second.id

    def test_turning_the_switch_off_drops_waiting_automatic_jobs(self, controller, config, history, calls):
        self._configure(config)
        running = self._ended(controller, history, "手动")
        assert controller.generate(running.id) is True
        waiting = self._live_meeting_ends(controller, history)
        config.set("meeting.auto_generate", False)
        controller._on_generation_done(_result("手动"))
        assert controller.generating_for == "" and controller.store.queued_generation(waiting.id) is None

    def test_automatic_job_never_replaces_existing_notes(self, controller, config, history, calls):
        self._configure(config)
        record = self._ended(controller, history, "已有纪要")
        controller.store.save_user_markdown(record.id, "我自己写的要点")
        self._enqueue_auto(controller, record)
        controller._pump_queue()
        assert calls == [] and controller.store.queued_generation(record.id) is None
        assert controller.store.get_notes(record.id).markdown == "我自己写的要点"

    def test_notes_written_by_hand_settle_a_waiting_or_failed_automatic_job(self, controller, config, history, calls):
        self._configure(config)
        failed = self._ended(controller, history, "失败后手写")
        waiting = self._ended(controller, history, "排队时手写")
        for record in (failed, waiting):
            self._enqueue_auto(controller, record)
        controller.store.fail_generation(failed.id, "HTTP 401")
        controller.store.flush()
        for record in (failed, waiting):
            assert controller.save_user_markdown(record.id, "手写要点")
            assert controller.store.queued_generation(record.id) is None
        assert calls == []

    def test_a_hand_written_save_drops_a_waiting_user_job(self, controller, config, history, calls):
        self._configure(config)
        running = self._ended(controller, history, "正在生成")
        assert controller.generate(running.id) is True
        waiting = self._ended(controller, history, "排队的手动纪要")
        assert controller.generate(waiting.id) is True
        assert controller.save_user_markdown(waiting.id, "我改好的纪要")
        assert controller.store.queued_generation(waiting.id) is None
        controller._on_generation_done(_result("正在生成"))
        assert controller.generating_for != waiting.id
        assert controller.store.get_notes(waiting.id).markdown == "我改好的纪要"

    def test_switching_off_clears_failed_automatic_jobs(self, controller, config, history, calls):
        self._configure(config)
        record = self._ended(controller, history, "失败")
        self._enqueue_auto(controller, record)
        controller.store.fail_generation(record.id, "HTTP 401")
        controller.store.flush()
        config.set("meeting.auto_generate", False)
        controller._pump_queue()
        assert controller.store.queued_generation(record.id) is None

    def test_queue_resumes_after_restart(self, config, history):
        self._configure(config)
        first = MeetingController(config, history, pending_segments=lambda: 0)
        record = self._ended(first, history, "上次没生成完")
        self._enqueue_auto(first, record)
        first.shutdown()
        second = MeetingController(config, history, pending_segments=lambda: 0)
        started = []
        second._generator.generate = started.append
        try:
            second.resume_generation_queue()
            assert second.generating_for == record.id and len(started) == 1
        finally:
            second.shutdown()


class TestMeetingPage:
    @pytest.fixture
    def page(self, config, controller):
        from sayink.ui.meeting_page import MeetingPage

        config.set("llm.api_url", "http://localhost:11434/v1")
        config.set("llm.model_name", "qwen2.5")
        widget = MeetingPage(config, controller)
        yield widget
        widget.deleteLater()

    def test_streaming_preview_never_replaces_saved_notes_and_reverts_on_failure(self, page, controller):
        record = controller.store.create_meeting(title="preview")
        controller.store.end_meeting(record.id)
        controller.store.save_notes(record.id, template_id="general", model="m", json_payload="",
                                    markdown="# Previous\n\nSaved result")
        assert controller.store.flush()
        page.show_meeting(record.id)
        controller._generating_for = record.id
        controller._on_generation_progress("正在生成纪要…")
        controller._on_generation_preview("生成预览 · 尚未保存\n\nDraft text")
        assert "Draft text" in page._notes_view.toPlainText()
        assert controller.store.get_notes(record.id).markdown == "# Previous\n\nSaved result"
        assert not page._edit_btn.isEnabled()
        controller._on_generation_error("network interrupted")
        assert "Draft text" not in page._notes_view.toPlainText()
        assert "Saved result" in page._notes_view.toPlainText()

    def test_empty_state_and_start_card(self, page):
        from sayink.ui.meeting_page import PAGE_BROWSE, PAGE_START

        assert page.meeting_count() == 0
        assert page._stack.currentIndex() == PAGE_BROWSE
        page.show_start_card()
        assert page._stack.currentIndex() == PAGE_START
        assert page._opt_source.currentData() == "mixed"
        page._leave_start_card()
        assert page._stack.currentIndex() == PAGE_BROWSE

    def test_start_card_dropdowns_share_width_and_show_full_value_as_tooltip(self, page, _qapp_session):
        page.resize(900, 650)
        page.show()
        page.show_start_card()
        _qapp_session.processEvents()
        combos = (page._opt_source, page._opt_model, page._opt_language)
        assert page._opt_model.width() > page._opt_source.width() > 100
        assert abs(page._opt_source.width() - page._opt_language.width()) <= 2
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QStyle, QStyleOptionComboBox

        for combo in combos:
            full = combo.currentText()
            option = QStyleOptionComboBox()
            combo.initStyleOption(option)
            field = combo.style().subControlRect(
                QStyle.ComplexControl.CC_ComboBox, option,
                QStyle.SubControl.SC_ComboBoxEditField, combo,
            )
            shown = combo.fontMetrics().elidedText(
                full, Qt.TextElideMode.ElideRight, max(0, field.width() - 4),
            )
            assert combo.toolTip() == ("" if field.width() <= 4 or shown == full else full)

    def test_start_card_offers_three_sources_and_never_follows_dictation(self, page, config):
        config.set("audio.input_source", "system")
        page.show_start_card()
        offered = [page._opt_source.itemData(i) for i in range(page._opt_source.count())]
        assert offered == ["mixed", "microphone", "system"]
        assert page._opt_source.currentData() == "mixed"

        # A choice made on the open card survives a dictation-source change.
        page._opt_source.setCurrentIndex(page._opt_source.findData("microphone"))
        config.set("audio.input_source", "mixed")
        page.refresh()
        assert page._opt_source.currentData() == "microphone"

    def test_start_card_treats_a_legacy_follow_dictation_value_as_mixed(self, page, config):
        """Before the option was removed, 「跟随转写」 was saved as an empty string."""
        config.set("meeting.input_source", "")
        config.set("audio.input_source", "microphone")
        received = []
        page.start_requested.connect(received.append)
        page.show_start_card()
        assert page._opt_source.currentData() == "mixed"
        page._start_from_card()
        assert received[0].input_source == "mixed"

    def test_silent_computer_audio_notice_allows_for_in_person_meetings(self):
        """Mixed is the default, so a meeting with nobody on a call also sees this."""
        from sayink.ui.meeting_page import MeetingPage

        assert "线下会议" in MeetingPage._DEFAULT_SYSTEM_SILENT_MSG

    def test_start_card_names_sources_with_the_shared_labels(self, page):
        from sayink.audio_devices import input_source_label

        page.show_start_card()
        for key in ("mixed", "microphone", "system"):
            assert page._opt_source.itemText(page._opt_source.findData(key)) == input_source_label(key)

    def test_start_card_emits_options_without_changing_defaults(self, page, config):
        received = []
        page.start_requested.connect(received.append)
        page.show_start_card()
        page._opt_title.setText("设计评审")
        page._opt_participants.setText("甲, 乙")
        page._opt_source.setCurrentIndex(page._opt_source.findData("microphone"))
        page._start_from_card()
        assert len(received) == 1
        options = received[0]
        assert isinstance(options, MeetingOptions)
        assert options.title == "设计评审" and options.participants == "甲, 乙"
        assert options.input_source == "microphone"
        assert config.get("meeting.input_source") == "mixed"

    def test_start_card_model_and_language_are_session_overrides(self, page, config):
        config.set("stt.language", "zh")
        config.set("meeting.model_id", "funasr-nano")
        page.show_start_card()
        page._opt_model.addItem("临时模型", "sensevoice")
        page._opt_model.setCurrentIndex(page._opt_model.findData("sensevoice"))
        page._opt_language.setCurrentIndex(page._opt_language.findData("en"))
        received = []
        page.start_requested.connect(received.append)
        page._start_from_card()
        assert received[0].model_id == "sensevoice" and received[0].language == "en"
        assert config.get("meeting.model_id") == "funasr-nano"
        assert config.get("stt.language") == "zh"

    def test_live_view_follows_controller_state(self, page, controller, history):
        from sayink.ui.meeting_page import PAGE_BROWSE, PAGE_LIVE

        record = controller.begin(MeetingOptions(title="周会"), _caps())
        assert page._stack.currentIndex() == PAGE_LIVE
        assert page._live_title.text() == "周会"
        history.enqueue(_row(record.id, 0, "第一句", speaker_id=1, started_at=record.started_at))
        history.flush(timeout=2.0)
        page._render_live()
        assert "第一句" in page._live_transcript.toPlainText()
        controller.pause("设备中断")
        assert page._resume_btn.isVisibleTo(page)
        controller.resume()
        assert not page._resume_btn.isVisibleTo(page)
        controller.finalize()
        _pump(50)
        assert page._stack.currentIndex() == PAGE_BROWSE
        assert page.current_meeting_id == record.id
        assert page.meeting_count() == 1
        assert "第一句" in page._transcript_view.toPlainText()
        assert page._generate_btn.text() == "生成纪要"

    def test_detail_shows_notes_and_rename_updates_transcript(self, page, controller, history):
        record = controller.store.create_meeting(title="评审")
        history.enqueue(_row(record.id, 0, "方案通过", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id, ended_at=record.started_at + 5000)
        controller.store.save_notes(
            record.id, template_id="general", model="m", json_payload="",
            markdown="# 评审\n\n说话人1 同意。", duration_ms=10, chunked=False,
        )
        controller.store.flush()
        page.show_meeting(record.id)
        assert page._generate_btn.text() == "重新生成"
        assert "同意" in page._notes_view.toPlainText()
        assert [a.text() for a in page._speaker_menu.actions()] == ["说话人1"]
        assert "speaker:1" in page._transcript_view.toHtml()
        page._rename_speaker(1, " 王五 ")
        assert "王五" in page._transcript_view.toPlainText()
        assert "王五" in page._notes_view.toPlainText()
        assert [a.text() for a in page._speaker_menu.actions()] == ["王五"]

    def test_transcript_name_link_opens_rename(self, page, controller, history, monkeypatch):
        from PyQt6.QtCore import QUrl

        record = controller.store.create_meeting(title="评审")
        history.enqueue(_row(record.id, 0, "方案通过", speaker_id=2, started_at=record.started_at))
        controller.store.end_meeting(record.id)
        controller.store.flush()
        page.show_meeting(record.id)
        prompted = []
        monkeypatch.setattr(page, "_prompt_rename_speaker", prompted.append)
        page._on_transcript_link(QUrl("speaker:2"))
        page._on_transcript_link(QUrl("https://example.com"))
        assert prompted == [2]

    def test_current_content_copy_is_primary_while_reviewing(self, page, controller, history):
        from sayink.ui import settings_styles as ss

        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.flush()
        page.show_meeting(record.id)
        assert page._generate_btn.styleSheet() == ss.BTN_ACCENT_SM
        controller.store.save_notes(
            record.id, template_id="general", model="m", json_payload="", markdown="纪要", duration_ms=1,
        )
        controller.store.flush()
        page._render_detail()
        assert page._generate_btn.styleSheet() == ss.BTN_GHOST_SM
        assert page._start_btn.styleSheet() == ss.BTN_GHOST_SM
        assert page._copy_btn.styleSheet() == ss.BTN_ACCENT_SM

    def test_notes_display_drops_header_duplicates(self):
        from sayink.ui.meeting_page import notes_for_display

        md = "# 周会\n\n- 时间：2026-10-17 15:14\n- 时长：00:01:25\n- 参会人：甲\n\n## 摘要\n\n- 时间：保留在正文\n"
        shown = notes_for_display(md, "周会")
        assert shown.startswith("- 参会人：甲")
        assert "# 周会" not in shown and "2026-10-17" not in shown
        assert "- 时间：保留在正文" in shown
        assert notes_for_display("# 周会（评审）\n\n## 摘要\n", "周会").startswith("# 周会（评审）")

    def test_citations_become_transcript_links(self):
        from sayink.ui.meeting_page import link_citations

        out = link_citations("- 同意方案 [00:01:05]\n- 已链接 [00:00:01](x)")
        assert "(ts:65)" in out
        assert "[00:00:01](x)" in out

    def test_citation_click_highlights_transcript_line(self, page, controller, history):
        from PyQt6.QtCore import QUrl
        from sayink.ui import design_tokens as tok

        record = controller.store.create_meeting(title="评审")
        for seq, text in enumerate(("第一句", "第二句", "第三句")):
            history.enqueue(_row(record.id, seq, text, speaker_id=1, started_at=record.started_at))
        history.flush(timeout=2.0)
        controller.store.end_meeting(record.id)
        controller.store.flush()
        page.show_meeting(record.id)
        page._on_notes_link(QUrl("ts:4"))
        assert page._content_stack.currentWidget() is page._transcript_view
        assert page._transcript_highlight == 1
        assert tok.HIGHLIGHT_BG.lower() in page._transcript_view.toHtml().lower()

    def test_speakers_get_distinct_colors(self):
        from sayink.ui import design_tokens as tok
        from sayink.ui.meeting_page import speaker_color

        assert speaker_color(1) != speaker_color(2)
        assert speaker_color(1 + len(tok.SPEAKER_COLORS)) == speaker_color(1)
        assert speaker_color(0) == tok.TEXT_SEC

    def test_list_rows_split_title_and_meta(self, page, controller):
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id, ended_at=record.started_at + 5000)
        controller.store.flush()
        page.refresh()
        row = page._list.itemWidget(page._list.item(0))
        assert row.findChild(QLabel, "meetingRowTitle").accessibleName() == "评审"
        assert "5 秒" in row.findChild(QLabel, "meetingRowMeta").accessibleName()
        assert "已结束" in row.findChild(QLabel, "meetingRowMeta").accessibleName()
        assert page._search_edit.parentWidget() is page._list.parentWidget()

    def test_unconfigured_minutes_button_leads_to_settings(self, page, controller, config):
        config.set("llm.api_url", "")
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.flush()
        page.show_meeting(record.id)
        assert page._generate_btn.text() == "配置 AI 接口"
        asked = []
        page.configure_requested.connect(lambda: asked.append(True))
        page._generate_btn.click()
        assert asked == [True]
        assert controller.generating_for == ""

        config.set("llm.api_url", "http://localhost:11434/v1")
        config.set("llm.model_name", "qwen2.5")
        page.show_meeting(record.id)
        assert page._generate_btn.text() == "生成纪要"

    def test_list_shares_history_row_states(self, page):
        from sayink.ui.history_window import session_list_item_css

        css = page._list.styleSheet()
        assert session_list_item_css().strip() in css
        assert "border: 2px solid transparent" in css
        assert "QListWidget:focus" not in css
        assert "border-radius" not in css.split("QLabel")[0]

    def test_saved_meeting_reads_on_the_page_and_edits_in_a_field(self, page):
        assert "border: none" in page._notes_view.styleSheet()
        assert "border: none" in page._transcript_view.styleSheet()
        assert "border: 1px solid" in page._notes_edit.styleSheet()

    def test_tabs_switch_content_and_tools(self, page, controller):
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.flush()
        page.show_meeting(record.id)
        assert page._content_stack.currentWidget() is page._notes_stack
        page._tab_transcript.click()
        assert page._content_stack.currentWidget() is page._transcript_view
        assert page._tab_tools.currentIndex() == 1
        page._tab_notes.click()
        assert page._content_stack.currentWidget() is page._notes_stack

    def test_regenerate_asks_before_replacing_notes(self, page, controller, monkeypatch):
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.save_notes(
            record.id, template_id="general", model="m", json_payload="", markdown="旧纪要", duration_ms=1,
        )
        controller.store.flush()
        page.show_meeting(record.id)
        calls = []
        monkeypatch.setattr(page, "_confirm_regenerate", lambda: False)
        monkeypatch.setattr(controller, "generate", lambda *a, **k: calls.append(a))
        page._generate()
        assert calls == []

    def test_restore_user_backup_keeps_an_open_draft_until_confirmed(self, page, controller, monkeypatch):
        from PyQt6.QtWidgets import QMessageBox

        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.save_notes(
            record.id, template_id="general", model="m", json_payload="", markdown="AI 版", duration_ms=1,
        )
        assert controller.save_user_markdown(record.id, "手工确认版")
        controller.store.save_notes(
            record.id, template_id="general", model="m", json_payload="", markdown="新 AI 版", duration_ms=1,
        )
        controller.store.flush()
        page.show_meeting(record.id)
        page._toggle_edit()
        page._notes_edit.setPlainText("刚补的结论：客户确认改到周一。")
        assert page._editing_notes and page._restore_user_action.isEnabled()
        chosen = {"accept": False}

        def fake_exec(box):
            box._clicked_override = next(
                button for button in box.buttons()
                if ("放弃" in button.text()) == chosen["accept"]
            )
            return 0

        monkeypatch.setattr(QMessageBox, "exec", fake_exec)
        monkeypatch.setattr(
            QMessageBox, "clickedButton",
            lambda box: getattr(box, "_clicked_override", box.defaultButton()),
        )
        page._restore_user_backup()
        assert page._editing_notes
        assert page._notes_edit.toPlainText() == "刚补的结论：客户确认改到周一。"
        assert controller.store.get_notes(record.id).markdown == "新 AI 版"
        chosen["accept"] = True
        page._restore_user_backup()
        assert not page._editing_notes
        assert controller.store.get_notes(record.id).markdown == "手工确认版"
        assert "刚补的结论" not in controller.store.get_notes(record.id).markdown

    def test_failed_generation_is_visible_after_leaving_the_meeting(self, page, controller, history):
        record = controller.store.create_meeting(title="周五评审")
        history.enqueue(_row(record.id, 0, "整理清单", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id)
        other = controller.store.create_meeting(title="另一场")
        history.enqueue(_row(other.id, 0, "另一场内容", speaker_id=1, started_at=other.started_at))
        controller.store.end_meeting(other.id)
        controller.store.flush()
        page.show_meeting(other.id)
        controller._record_failure(record.id, "纪要生成失败: HTTP 401；请检查接口密钥", transient=False)
        controller.store.flush()
        page.refresh()
        assert "纪要生成失败" in page._minutes_markers()[record.id]
        assert page._status_label.text() == "" or not page._status_label.isVisible() or "401" not in page._status_label.text()
        page.show_meeting(record.id)
        assert "401" in page._status_label.text()
        assert "纪要生成失败：纪要生成失败" not in page._status_label.text()
        assert "生成失败" in page._notes_state.text() and "401" in page._notes_state.text()
        assert page._generate_btn.isEnabled()

    def test_plain_import_success_does_not_promise_timestamp_links(self, page, controller):
        record = controller.import_transcript("团队确认周五复核。\n\n小周整理清单。", title="导入的纯文字会议")
        assert record is not None
        page.show_meeting(record.id)
        page._on_generation_finished(record.id)
        assert "时间戳" not in page._status_label.text()
        assert "文字稿" in page._status_label.text()

    def test_empty_transcript_disables_generate(self, page, controller):
        record = controller.store.create_meeting(title="空白会议", source="microphone")
        controller.store.end_meeting(record.id, ended_at=record.started_at + 500)
        controller.store.flush()
        page.show_meeting(record.id)
        page._tab_notes.click()
        assert page._generate_btn.text() == "生成纪要"
        assert not page._generate_btn.isEnabled()
        assert "文字稿为空" in page._generate_btn.toolTip()

    def test_not_yet_generated_state_opens_the_minutes_tab(self, page, controller):
        from PyQt6.QtCore import QEvent, QPointF, Qt
        from PyQt6.QtGui import QMouseEvent

        record = controller.store.create_meeting(title="还没纪要")
        history_text = "有一段文字所以会停在文字稿。"
        from sayink.history_store import SegmentRecord

        controller._history.enqueue(SegmentRecord(
            record.id, 0, record.started_at, raw_text=history_text, trigger_mode="meeting",
            captured_at=record.started_at,
        ))
        controller.store.end_meeting(record.id, ended_at=record.started_at + 1000)
        controller.store.flush()
        page.show_meeting(record.id)
        page._tab_transcript.click()
        assert page._content_stack.currentIndex() == 1
        assert "尚未生成纪要" in page._notes_state.text()
        event = QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(2, 2), Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        assert page.eventFilter(page._notes_state, event)
        assert page._tab_notes.isChecked()

    def test_short_auto_generate_explains_the_skip_and_the_start(self, page, controller, config, history):
        from sayink.meeting_session import AUTO_MIN_TRANSCRIPT_CHARS, MeetingOptions

        config.set("llm.api_url", "http://localhost:11434/v1")
        config.set("llm.model_name", "qwen2.5")
        config.set("meeting.auto_generate", True)
        short = controller.begin(MeetingOptions(title="短会"), _caps())
        history.enqueue(_row(short.id, 0, "太短", speaker_id=1, started_at=short.started_at))
        history.flush(timeout=2.0)
        controller.finalize()
        _pump(50)
        assert controller.transcript_char_count(short.id) < AUTO_MIN_TRANSCRIPT_CHARS
        assert f"不足 {AUTO_MIN_TRANSCRIPT_CHARS} 字" in page._status_label.text()
        assert controller.queued_generation(short.id) is None

        long_text = "这一段是足够长的会议内容，用来触发会后自动生成纪要。" * 12
        long = controller.begin(MeetingOptions(title="长会"), _caps())
        history.enqueue(_row(long.id, 0, long_text, speaker_id=1, started_at=long.started_at))
        history.flush(timeout=2.0)
        controller.finalize()
        _pump(80)
        status = page._status_label.text()
        assert "已按默认模板开始生成纪要" in status or "正在生成纪要" in status

    def test_interrupted_meeting_with_text_offers_backfill(self, page, controller, tmp_path):
        import json

        record = controller.store.create_meeting(title="异常退出前的周会", source="microphone")
        from sayink.history_store import SegmentRecord

        controller._history.enqueue(SegmentRecord(
            record.id, 0, record.started_at, raw_text="已经写下的一句。", trigger_mode="meeting",
            captured_at=record.started_at,
        ))
        controller._history.flush(timeout=2.0)
        journal = tmp_path / "journal"
        journal.mkdir()
        (journal / "session.json").write_text(json.dumps({
            "meeting_id": record.id, "complete": False, "samples": 16000,
        }), encoding="utf-8")
        (journal / "audio.f32").write_bytes(b"\x00\x00\x00\x00" * 100)
        controller.store.end_meeting(record.id, ended_at=record.started_at + 6000, status="interrupted", audio_path=str(journal))
        controller.store.flush()
        page.show()
        page.show_meeting(record.id)
        _pump(50)
        assert not page._tail_recover_bar.isHidden()
        assert "补回" in page._tail_recover_label.text()
        assert page._tail_recover_btn.isEnabled()

    def test_restore_previous_swaps_versions(self, page, controller):
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        for text in ("第一版", "第二版"):
            controller.store.save_notes(
                record.id, template_id="general", model="m", json_payload="", markdown=text, duration_ms=1,
            )
        controller.store.flush()
        page.show_meeting(record.id)
        assert page._restore_action.isEnabled()
        page._restore_previous()
        notes = controller.store.get_notes(record.id)
        assert notes.markdown == "第一版" and notes.previous_markdown == "第二版"
        # Both versions were AI output: restoring one is not a manual edit.
        assert not notes.user_edited
        assert "AI 生成" in page._notes_state.text()
        assert "第一版" in page._notes_view.toPlainText()
        page._restore_previous()
        assert controller.store.get_notes(record.id).markdown == "第二版"

    def test_restore_brings_back_the_edited_flag_of_that_version(self, page, controller):
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="AI 版", duration_ms=1)
        controller.store.flush()
        controller.save_user_markdown(record.id, "我改过的版本")
        controller.store.save_notes(record.id, template_id="general", model="m", json_payload="", markdown="新 AI 版", duration_ms=1)
        controller.store.flush()
        page.show_meeting(record.id)
        page._restore_previous()
        notes = controller.store.get_notes(record.id)
        assert notes.markdown == "我改过的版本" and notes.user_edited
        assert "已手动编辑" in page._notes_state.text()
        page._restore_previous()
        notes = controller.store.get_notes(record.id)
        assert notes.markdown == "新 AI 版" and not notes.user_edited

    def test_rename_after_the_custom_refine_template_was_deleted_keeps_the_prose(self, controller, history, config):
        """The delete dialog promises the saved text survives; re-rendering a
        refine payload through 「通用会议」 would replace it with empty sections."""
        record = controller.store.create_meeting(title="评审")
        history.enqueue(_row(record.id, 0, "张强这个月回款才38万", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id)
        payload = {"kind": "refine", "paragraphs": [{"text": "张强这个月回款才38万，说话人1 很不满意。", "sources": [0]}],
                   "_speaker_names": {"1": "说话人1"}}
        prose = "张强这个月回款才38万，说话人1 很不满意。\n"
        controller.store.save_notes(
            record.id, template_id="custom-refine", model="m",
            json_payload=json.dumps(payload, ensure_ascii=False), markdown=prose, duration_ms=1,
        )
        controller.store.flush()
        config.set("meeting.custom_templates", [])  # the template is gone

        controller.rename_speaker(record.id, 1, "王五")

        notes = controller.store.get_notes(record.id)
        assert "本场未识别到" not in notes.markdown
        assert "王五 很不满意" in notes.markdown
        # A name inside the prose is content, not the speaker label.
        assert "张强这个月回款才38万" in notes.markdown

    def test_rename_after_a_custom_minutes_template_was_deleted_patches_the_text(self, controller, history, config):
        record = controller.store.create_meeting(title="评审")
        history.enqueue(_row(record.id, 0, "好", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id)
        payload = {"summary": "说话人1 汇报了进度。", "_speaker_names": {"1": "说话人1"}}
        controller.store.save_notes(
            record.id, template_id="custom-x", model="m",
            json_payload=json.dumps(payload, ensure_ascii=False),
            markdown="# 评审\n\n## 摘要\n说话人1 汇报了进度。\n\n## 风险\n- 无\n", duration_ms=1,
        )
        controller.store.flush()

        controller.rename_speaker(record.id, 1, "王五")

        notes = controller.store.get_notes(record.id)
        assert "## 风险" in notes.markdown  # the custom section set is kept
        assert "王五 汇报了进度" in notes.markdown
        assert notes.json_payload  # still re-renderable once the template is back

    def test_speaker_rename_keeps_previous_version(self, controller, history):
        record = controller.store.create_meeting(title="评审")
        history.enqueue(_row(record.id, 0, "好", speaker_id=1, started_at=record.started_at))
        controller.store.end_meeting(record.id)
        for text in ("第一版", "第二版 说话人1"):
            controller.store.save_notes(
                record.id, template_id="general", model="m", json_payload="", markdown=text, duration_ms=1,
            )
        controller.store.flush()
        controller.rename_speaker(record.id, 1, "王五")
        notes = controller.store.get_notes(record.id)
        assert notes.markdown == "第二版 王五" and notes.previous_markdown == "第一版"

    def test_edit_toggle_saves_user_markdown(self, page, controller, history):
        record = controller.store.create_meeting(title="评审")
        controller.store.end_meeting(record.id)
        controller.store.save_notes(
            record.id, template_id="general", model="m", json_payload="",
            markdown="原文", duration_ms=10, chunked=False,
        )
        controller.store.flush()
        page.show_meeting(record.id)
        page._toggle_edit()
        assert page._edit_btn.text() == "保存修改"
        page._notes_edit.setPlainText("改过的纪要")
        page._toggle_edit()
        notes = controller.store.get_notes(record.id)
        assert notes is not None and notes.markdown == "改过的纪要" and notes.user_edited
        assert "手动编辑" in page._notes_state.text()
        assert "已保存" in page._status_label.text()


class TestSpeakerSessionWiring:
    def test_system_playback_corrects_merged_long_turns_live_and_on_disk(self, controller, history, monkeypatch):
        from sayink.speaker_embedding import ModelEmbedder

        monkeypatch.setattr("sayink.meeting_session.make_embedder", lambda *a, **kw: ModelEmbedder)
        record = controller.begin(MeetingOptions(input_source="system"), _caps(speaker_model_available=True))
        a = np.array([1, 0], dtype=np.float32)
        b = np.array([0.70, np.sqrt(0.51)], dtype=np.float32)
        for seq, vector in enumerate([a, a, a, b, b, b, a, b]):
            start = record.started_at + 13000 * seq
            sid = controller.speakers.assign(
                vector, start_ms=start, end_ms=start + 11500,
                learnable=seq not in (3, 4), sample_key=seq,
            )
            history.enqueue(SegmentRecord(
                record.id, seq, start + 11500, raw_text=f"发言{seq}", speaker_id=sid, source="system",
                trigger_mode="meeting", captured_at=start, duration_ms=11500,
            ))
            if seq == 5:
                assert history.flush()
                assert controller.reconcile_live_speakers() == {3: 2, 4: 2, 5: 2}
            if seq >= 6:
                assert sid == seq - 5
        assert history.flush()
        controller.finalize()
        saved = controller.store.get_segments(record.id)
        assert [s.speaker_id for s in saved] == [1, 1, 1, 2, 2, 2, 1, 2]

    def test_begin_builds_session_with_embedder_priors(self, controller):
        from sayink.speaker_embedding import MEL_STICKY_THRESHOLD, STICKY_GAP_MS

        controller.begin(MeetingOptions(), _caps())
        speakers = controller.speakers
        assert speakers._sticky_threshold == MEL_STICKY_THRESHOLD
        assert speakers._sticky_gap_ms == STICKY_GAP_MS
        assert speakers.threshold == controller.embedder.threshold

    def test_recluster_uses_embedder_recluster_threshold(self, controller, history):
        """Centroids at 0.80 similarity: below the 0.86 online bar, above the
        0.75 recluster bar for the mel backend → merged after the meeting."""
        record = controller.begin(MeetingOptions(), _caps())
        speakers = controller.speakers
        a = np.zeros(24, dtype=np.float32)
        a[0] = 1.0
        b = np.zeros(24, dtype=np.float32)
        b[0], b[1] = 0.8, 0.6                        # cos(a, b) = 0.80
        ids = [speakers.assign(a, ""), speakers.assign(b, "")]
        assert ids == [1, 2]
        for seq, sid in enumerate(ids):
            history.enqueue(_row(record.id, seq, f"t{seq}", speaker_id=sid, started_at=record.started_at))
        history.flush(timeout=2.0)
        controller.finalize()
        rows = controller.store.get_segments(record.id)
        assert rows[0].speaker_id == rows[1].speaker_id == 1

    def test_keyed_turns_are_reassigned_one_by_one_around_manual_locks(self, controller, history):
        """With per-segment keys the finalize pass clusters every turn: a
        sentence that online matching stuck in the wrong group moves on its
        own, a one-off spare number folds into the voice it belongs to, and a
        segment the user corrected (plus its number) stays put."""
        record = controller.begin(MeetingOptions(), _caps())
        speakers = controller.speakers
        a = np.zeros(24, dtype=np.float32)
        a[0] = 1.0
        a2 = a.copy()
        a2[1] = 0.2
        b = np.zeros(24, dtype=np.float32)
        b[2] = 1.0
        b2 = b.copy()
        b2[3] = 0.2
        plan = [a, b, a2, b2, a, b, a2, b2, a]
        ids = []
        for seq, vector in enumerate(plan):
            start = record.started_at + seq * 4000
            ids.append(speakers.assign(vector, "", start_ms=start, end_ms=start + 3500, sample_key=seq))
        assert ids[0] == 1 and ids[1] == 2
        rows = [_row(record.id, seq, f"t{seq}", speaker_id=sid, started_at=record.started_at) for seq, sid in enumerate(ids)]
        # Online matching got seq 4 wrong and invented a spare number for seq 8.
        rows[4] = SegmentRecord(**{**rows[4].__dict__, "speaker_id": 2})
        rows[8] = SegmentRecord(**{**rows[8].__dict__, "speaker_id": 3})
        # The user pinned seq 1 to speaker 2 before the meeting ended.
        rows[1] = SegmentRecord(**{**rows[1].__dict__, "speaker_locked": True})
        for row in rows:
            history.enqueue(row)
        history.flush(timeout=2.0)
        controller.finalize()
        saved = controller.store.get_segments(record.id)
        assert [s.speaker_id for s in saved] == [1, 2, 1, 2, 1, 2, 1, 2, 1]
        assert saved[1].speaker_locked and not saved[4].speaker_locked

    def test_finalize_recovers_unknown_turn_with_only_one_established_voice(self, controller, history):
        record = controller.begin(MeetingOptions(), _caps())
        speakers = controller.speakers
        a, b = np.eye(24, dtype=np.float32)[:2]
        plan = [(a, False), (a, True), (b, False)]
        for seq, (vector, learnable) in enumerate(plan):
            start = record.started_at + seq * 4000
            sid = speakers.assign(vector, start_ms=start, end_ms=start + 3500, sample_key=seq, learnable=learnable)
            history.enqueue(_row(record.id, seq, f"t{seq}", speaker_id=sid, started_at=record.started_at))
        assert speakers.speaker_count == 1
        history.flush(timeout=2.0)
        assert [s.speaker_id for s in controller.store.get_segments(record.id)] == [0, 1, 0]
        controller.finalize()
        assert [s.speaker_id for s in controller.store.get_segments(record.id)] == [1, 1, 0]

    def test_finalize_db_failure_keeps_controller_idle_stashes_unsaved_finalize_and_retries_or_discards(
        self, config, controller, history
    ):
        config.set("llm.api_url", "http://localhost:11434/v1")
        config.set("llm.model_name", "qwen2.5")
        config.set("meeting.auto_generate", True)
        # Prevent actual worker dispatch while verifying auto_enqueue in queue table.
        controller._importing_media = False

        record = controller.begin(MeetingOptions(title="终态写库失败测试"), _caps())
        long_text = "大家好，我是陈明，今天我们正式同步一下本季度的后端可靠性改造计划与排期。" * 6
        history.enqueue(_row(record.id, 0, long_text, speaker_id=1, started_at=record.started_at))
        assert history.flush(timeout=2.0)

        # Reject UPDATE meetings SET status = 'ended' in SQLite.
        history.enqueue_write(
            lambda conn: conn.execute(
                "CREATE TRIGGER reject_finalize BEFORE UPDATE ON meetings "
                "WHEN NEW.status = 'ended' BEGIN SELECT RAISE(ABORT, 'disk full'); END;"
            )
        )
        assert history.flush(timeout=2.0)

        ended_signals: list[str] = []
        failed_signals: list[tuple[str, str]] = []
        errors: list[str] = []
        queued_signals: list[str] = []
        controller.meeting_ended.connect(ended_signals.append)
        controller.finalize_save_failed.connect(lambda mid, msg: failed_signals.append((mid, msg)))
        controller.error.connect(errors.append)
        controller.generation_queued.connect(queued_signals.append)

        controller.request_end()

        # Controller MUST return to IDLE and clear current so capture/exit/new meetings never wedge!
        assert controller.state is MeetingState.IDLE
        assert controller.current is None
        assert ended_signals == []
        assert queued_signals == []
        assert len(failed_signals) == 1 and failed_signals[0][0] == record.id
        assert errors
        assert controller.has_unsaved_finalize() is True
        assert controller.unsaved_finalize_title() == "终态写库失败测试"
        assert controller.store.get_meeting(record.id).status == "live"

        # Retry while trigger still active fails honestly and keeps retry snapshot.
        retry_err = controller.retry_finalize_save()
        assert isinstance(retry_err, str) and retry_err
        assert controller.has_unsaved_finalize() is True
        assert ended_signals == []

        # Drop trigger and retry -> succeeds, updates status=ended, names speaker, and queues minutes!
        drop_t1 = history.enqueue_write(lambda conn: conn.execute("DROP TRIGGER reject_finalize;"))
        assert history.flush_ticket(drop_t1, timeout=2.0)
        controller._generator.generate = lambda _req: None
        assert controller.retry_finalize_save() is None
        assert controller.has_unsaved_finalize() is False
        saved = controller.store.get_meeting(record.id)
        assert saved is not None and saved.status == "ended"
        assert ended_signals == [record.id]
        assert controller.speaker_names(record.id) == {1: "陈明"}
        assert queued_signals == [record.id]

        # Also verify discard_unsaved_finalize on a second failed finalize.
        rec2 = controller.begin(MeetingOptions(title="放弃终态重试"), _caps())
        trig_t2 = history.enqueue_write(
            lambda conn: conn.execute(
                "CREATE TRIGGER reject_finalize_2 BEFORE UPDATE ON meetings "
                "WHEN NEW.status = 'ended' BEGIN SELECT RAISE(ABORT, 'disk full'); END;"
            )
        )
        assert history.flush_ticket(trig_t2, timeout=2.0)
        controller.request_end()
        assert controller.has_unsaved_finalize() is True
        assert controller.discard_unsaved_finalize() is True
        assert controller.has_unsaved_finalize() is False
        assert controller.discard_unsaved_finalize() is False
        drop_t2 = history.enqueue_write(lambda conn: conn.execute("DROP TRIGGER reject_finalize_2;"))
        assert history.flush_ticket(drop_t2, timeout=2.0)
        assert rec2.id != record.id

    def test_duration_freezes_at_capture_stop_across_pause_and_long_drain_queue(
        self, controller, history, monkeypatch
    ):
        clock = {"ms": 1_000_000.0}
        monkeypatch.setattr("sayink.meeting_session.time.time", lambda: clock["ms"] / 1000.0)
        monkeypatch.setattr("sayink.meeting_store.time.time", lambda: clock["ms"] / 1000.0)

        pending = {"n": 1}
        controller._pending_segments = lambda: pending["n"]

        rec = controller.begin(MeetingOptions(title="排空不计入时长"), _caps())
        assert rec.started_at == 1_000_000

        # Speak 4s, pause 5s, speak 6s -> active capture elapsed = 10_000ms (wall = 1_015_000).
        clock["ms"] = 1_004_000.0
        controller.pause("临时接电话")
        clock["ms"] = 1_009_000.0
        controller.resume()
        clock["ms"] = 1_015_000.0

        controller.request_end()
        assert controller.state is MeetingState.DRAINING
        assert controller.elapsed_ms() == 10_000

        # Advance wall clock by 60s while ASR drains!
        clock["ms"] = 1_075_000.0
        assert controller.elapsed_ms() == 10_000

        # Segment with captured_at == 0 fallback arriving at 75s wall time is capped at capture stop (1_015_000).
        history.enqueue(
            SegmentRecord(
                session_id=rec.id,
                seq=0,
                created_at=1_075_000,
                raw_text="排空期才落库的尾句",
                duration_ms=2_000,
                trigger_mode="meeting",
                speaker_id=1,
                captured_at=0,
            )
        )
        assert history.flush(timeout=2.0)

        pending["n"] = 0
        controller._poll_drain()

        assert controller.state is MeetingState.IDLE
        saved = controller.store.get_meeting(rec.id)
        assert saved is not None
        assert saved.duration_ms == 10_000
        segs = controller.store.get_segments(rec.id)
        assert segs[0].captured_at == 1_008_000  # (1_015_000 - 2_000) - 5_000 pause = 1_008_000 -> end 1_010_000!

    def test_unsaved_media_blocks_entry_points_preserves_options_across_both_retry_branches_and_supports_discard(
        self, config, controller, history, tmp_path
    ):
        from sayink.media_import import MEDIA_SOURCE, MediaTurn, RecognitionResult

        config.set("llm.api_url", "http://localhost:11434/v1")
        config.set("llm.model_name", "qwen2.5")
        config.set("meeting.auto_generate", False)
        controller._generator.generate = lambda _req: None

        wav_a = tmp_path / "alpha.wav"
        wav_b = tmp_path / "beta.wav"
        wav_a.write_bytes(b"RIFF")
        wav_b.write_bytes(b"RIFF")

        custom_start = 1_650_000_000_000
        custom_glossary = [{"term": "SayInk", "variants": ["say ink"]}]
        long_turn = MediaTurn(1, 0, 3_000, "这是一段完整的导入录音识别文本，需要验证重试后依然保留自定义时间与模型并触发自动生成。" * 6)
        res_a = RecognitionResult((long_turn,), cancelled=False, audio_ms=3_000, audio_path=str(wav_a))

        # Block INSERT INTO meetings for media source to force MediaCommitError.
        trig_m = history.enqueue_write(
            lambda conn: conn.execute(
                f"CREATE TRIGGER reject_media BEFORE INSERT ON meetings "
                f"WHEN NEW.source = '{MEDIA_SOURCE}' BEGIN SELECT RAISE(ABORT, 'db locked'); END;"
            )
        )
        assert history.flush_ticket(trig_m, timeout=2.0)

        controller._importing_media = True
        controller._media_title = "客户访谈A"
        controller._media_source_path = str(wav_a)
        controller._media_options = {
            "started_at": custom_start,
            "model_id": "sense-voice",
            "language": "zh",
            "auto_generate": True,
            "explicit_auto_generate": True,
            "glossary": custom_glossary,
        }
        controller._on_media_job_done(res_a)

        assert controller.has_unsaved_media() is True
        assert controller.unsaved_media_title() == "客户访谈A"
        block = controller.media_block_reason()
        assert "客户访谈A" in block
        assert controller.begin_media_import() == block
        assert controller.start_media_import(str(wav_b), title="客户访谈B") == block

        # Branch 1 (re-commit after dropping trigger): preserves started_at, model_id, glossary, and auto_generate!
        drop_m = history.enqueue_write(lambda conn: conn.execute("DROP TRIGGER reject_media;"))
        assert history.flush_ticket(drop_m, timeout=2.0)

        assert controller.retry_media_save() == ""
        assert controller.has_unsaved_media() is False
        saved_a = controller.store.list_meetings()[0]
        assert saved_a.title == "客户访谈A"
        assert saved_a.started_at == custom_start
        assert saved_a.model_id == "sense-voice"
        assert saved_a.glossary == custom_glossary
        assert controller.store.queued_generation(saved_a.id) is not None

        # Branch 2 (late-flush recovery): row already landed in DB after initial timeout -> still triggers auto_generate!
        res_b = RecognitionResult((long_turn,), cancelled=False, audio_ms=3_000, audio_path=str(wav_b))
        orig_flush = controller.store.flush
        controller.store.flush = lambda timeout=10.0, **kw: False
        controller._importing_media = True
        controller._media_title = "客户访谈B"
        controller._media_source_path = str(wav_b)
        controller._media_options = {
            "started_at": custom_start + 60_000,
            "model_id": "paraformer",
            "auto_generate": True,
            "explicit_auto_generate": True,
        }
        controller._on_media_job_done(res_b)
        assert controller.has_unsaved_media() is True
        controller.store.flush = orig_flush
        assert history.flush(timeout=2.0)

        assert controller.retry_media_save() == ""
        assert controller.has_unsaved_media() is False
        by_title = {m.title: m for m in controller.store.list_meetings()}
        assert by_title["客户访谈B"].started_at == custom_start + 60_000
        assert by_title["客户访谈B"].model_id == "paraformer"
        assert controller.store.queued_generation(by_title["客户访谈B"].id) is not None

        # Discard escape hatch clears unsaved media and kicks waiting queue!
        controller._remember_unsaved(res_b, "卡死任务", "stuck-id", str(wav_b), options={"auto_generate": False})
        assert controller.media_block_reason() != ""
        assert controller.discard_unsaved_media() is True
        assert controller.has_unsaved_media() is False
        assert controller.media_block_reason() == ""
        assert controller.discard_unsaved_media() is False


class TestMeetingPageAuxDownload:
    @pytest.fixture
    def page(self, config, controller):
        from sayink.ui.meeting_page import MeetingPage

        widget = MeetingPage(config, controller)
        yield widget
        widget.deleteLater()

    def test_start_card_offers_download_when_models_missing(self, page, monkeypatch):
        missing = [{"id": "speaker-campplus", "name": "说话人嵌入 CAM++", "size_mb": 28}]
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", lambda: missing)
        page.show_start_card()
        assert page._card_dl_btn.isVisibleTo(page)
        assert "28 MB" in page._card_dl_btn.text()
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", list)
        page._update_card_notes()
        assert not page._card_dl_btn.isVisibleTo(page)

    def test_start_card_explains_mixed_speaker_separation(self, page, monkeypatch):
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", list)
        page._opt_source.setCurrentIndex(page._opt_source.findData("mixed"))
        page._update_card_notes()
        text = page._card_notes.text()
        assert "自动区分发言人" in text
        assert "麦克风" in text
        assert "电脑" in text
        assert "姓名需要核对" in text

    def test_start_card_names_a_missing_speaker_model(self, page, monkeypatch):
        monkeypatch.setattr(
            "sayink.ui.meeting_page.missing_aux_models",
            lambda: [{"id": "speaker-campplus", "name": "说话人嵌入 CAM++", "size_mb": 28}],
        )
        page._update_card_notes()
        text = page._card_notes.text()
        assert "不能按完整方式自动区分" in text
        assert "姓名需要核对" not in text

    def test_live_review_uses_the_meeting_recording_choice(self, page, controller, config):
        from sayink.meeting_session import MeetingOptions, resolve_capabilities

        options = MeetingOptions(title="本场录音", vad="energy", save_audio=True)
        caps = resolve_capabilities(config, options, dictation_model_id="funasr-nano")
        controller.begin(options, caps)
        config.set("meeting.save_audio", False)
        assert page._session_recording_saved() is True

    def test_live_view_offers_download_and_reports_result(self, page, controller, monkeypatch):
        missing = [{"id": "silero-vad", "name": "Silero VAD", "size_mb": 2}]
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", lambda: missing)
        controller.begin(MeetingOptions(title="x"), _caps())
        _pump(20)
        assert page._live_dl_btn.isVisibleTo(page)
        changed = []
        page.aux_models_changed.connect(lambda: changed.append(True))
        monkeypatch.setattr(page._aux_dl, "start", lambda ids=None: True)
        page._download_aux_models()
        assert not page._live_dl_btn.isEnabled()
        page._on_aux_progress(42)
        assert "42%" in page._live_dl_btn.text()
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", list)
        page._on_aux_finished(True, "")
        assert changed == [True]
        assert "下一场会议生效" in page._live_caps.text()
        assert not page._live_dl_btn.isVisibleTo(page)

    def test_failed_download_is_explained_on_card(self, page, monkeypatch):
        from tests.test_aux_models import _factory

        missing = [{"id": "silero-vad", "name": "Silero VAD", "size_mb": 2}]
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", lambda: missing)
        installed = set()
        monkeypatch.setattr("sayink.aux_models.is_model_downloaded", installed.__contains__)
        workers = []
        monkeypatch.setattr(page._aux_dl, "_factory", _factory(workers))
        changed = []
        page.aux_models_changed.connect(lambda: changed.append(True))
        page.show_start_card()
        page._download_aux_models()
        installed.add(workers[0].model_id)
        workers[0].finished_ok.emit(workers[0].model_id)
        workers[1].error.emit("网络超时")
        assert changed == [True]
        assert "网络超时" in page._card_notes.text()
        assert page._card_dl_btn.isVisibleTo(page) and page._card_dl_btn.isEnabled()

    def test_start_card_has_no_manual_recognition_switches_and_aux_copy_is_automatic(
        self, page, monkeypatch
    ):
        from sayink.ui.settings_components import ToggleOptionRow

        missing = [{"id": "speaker-campplus", "name": "说话人嵌入 CAM++", "size_mb": 28}]
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", lambda: missing)
        page.show_start_card()
        assert page._start_scroll.findChildren(ToggleOptionRow) == []
        card_texts = [lb.text() for lb in page._start_scroll.findChildren(QLabel)]
        for forbidden in ("轻声增强", "增强说话人区分", "多人发言检测", "按共享识别设置"):
            assert all(forbidden not in text for text in card_texts), forbidden
        assert "自动加载" in page._card_dl_btn.toolTip()
        assert "按共享识别设置" not in page._card_dl_btn.toolTip()
        monkeypatch.setattr("sayink.ui.meeting_page.missing_aux_models", list)
        page._on_aux_finished(True, "")
        assert "自动加载" in page._card_notes.text()
        assert "按共享识别设置" not in page._card_notes.text()
