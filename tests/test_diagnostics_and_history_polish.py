"""Public-contract tests for chunked history re-polishing and redacted diagnostics export."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime

from sayink.config import Config
from sayink.diagnostics_export import (
    build_diagnostics_summary,
    export_diagnostics_bundle,
    redact_diagnostic_text,
    sanitize_endpoint_url,
    suggest_diagnostics_filename,
)
from sayink.history_store import SegmentRecord
from sayink.ui.history_polish import (
    HISTORY_POLISH_CHUNK_CHARS,
    assemble_polished_segments,
    plan_history_polish_chunks,
    split_long_segment_text,
)


def _seg(seq: int, text: str) -> SegmentRecord:
    return SegmentRecord("s1", seq, 1_700_000_000_000 + seq * 1000, text, "", "mic", 1000, "", "hotkey", "tiny")


# -- history polish chunk planning & assembly --------------------------------


def test_short_session_stays_a_single_chunk():
    segs = [_seg(0, "第一段测试。"), _seg(1, "第二段测试。")]
    chunks = plan_history_polish_chunks(segs)
    assert len(chunks) == 1
    assert chunks[0].raw_text == "第一段测试。\n\n第二段测试。"
    assert chunks[0].split_seq is None


def test_long_multi_segment_session_splits_on_segment_boundaries():
    segs = [_seg(i, f"第{i}段" + "讨论项目进度与交付时间。" * 30) for i in range(10)]
    chunks = plan_history_polish_chunks(segs, max_chars=HISTORY_POLISH_CHUNK_CHARS)
    assert len(chunks) >= 3
    assert all(len(c.raw_text) <= HISTORY_POLISH_CHUNK_CHARS for c in chunks)
    assert all(c.split_seq is None for c in chunks)
    covered = [s.seq for c in chunks for s in c.segments]
    assert covered == list(range(10))

    replies = ["\n\n".join(f"润色-{s.seq}" for s in c.segments) for c in chunks]
    mapping = assemble_polished_segments(
        chunks,
        replies,
        lambda chunk_segs, text: {s.seq: p for s, p in zip(chunk_segs, text.split("\n\n"), strict=True)},
    )
    assert mapping == {i: f"润色-{i}" for i in range(10)}


def test_single_oversized_segment_splits_cleanly_and_preserves_separators():
    long_text = ("第一部分说明架构方案。" * 40) + "\n\n" + ("第二部分明确回滚步骤。" * 40)
    pieces = split_long_segment_text(long_text, max_chars=500)
    assert len(pieces) >= 2
    assert all(len(piece) <= 500 for _, piece in pieces)

    chunks = plan_history_polish_chunks([_seg(0, long_text)], max_chars=500)
    assert len(chunks) == len(pieces)
    assert all(c.split_seq == 0 for c in chunks)
    mapping = assemble_polished_segments(
        chunks,
        [c.raw_text for c in chunks],
        lambda _segs, _txt: None,
    )
    assert mapping is not None
    assert "\n\n" in mapping[0]
    assert "第一部分说明架构方案。" in mapping[0]
    assert "第二部分明确回滚步骤。" in mapping[0]


def test_assemble_rejects_mismatched_or_empty_replies():
    chunks = plan_history_polish_chunks([_seg(0, "甲"), _seg(1, "乙")])
    assert assemble_polished_segments(chunks, [], lambda _s, _t: {}) is None
    assert assemble_polished_segments(chunks, ["   "], lambda _s, _t: {}) is None


# -- redacted diagnostics bundle export --------------------------------------


def test_sanitize_endpoint_url_drops_userinfo_and_query():
    raw = "https://user:pass@api.example.com:8443/v1/chat?api_key=sk-secret-999#frag"
    assert sanitize_endpoint_url(raw) == "https://api.example.com:8443/v1/chat"
    assert sanitize_endpoint_url("") == ""


def test_redact_diagnostic_text_scrubs_secrets_and_os_usernames():
    sample = (
        "Authorization: Bearer sk-live-secret123\n"
        "https://api.test/v1?api_key=sk-query-456\n"
        "raw secret: sk-my-configured-key-789\n"
        r"File C:\Users\alice\AppData\Local\SayInk\main.py" + "\n"
        "File /Users/bob/project/app.py\n"
    )
    cleaned = redact_diagnostic_text(sample, extra_secrets=("sk-my-configured-key-789",))
    for secret in ("sk-live-secret123", "sk-query-456", "sk-my-configured-key-789", "alice", "bob"):
        assert secret not in cleaned
    assert r"C:\Users\[USER]\AppData" in cleaned
    assert "/Users/[USER]/project" in cleaned


def test_diagnostics_export_bundle_contains_allowlisted_summary_and_redacted_logs(tmp_path, monkeypatch):
    monkeypatch.setattr("sayink.config.default_secret_store", lambda: None)
    monkeypatch.setattr("sayink.config.Config._sync_registry_auto_start", lambda self: None)
    cfg = Config(config_dir=tmp_path / ".sayink")
    try:
        cfg.set("llm.api_url", "https://alice:pw@internal.corp/v1?token=tok-secret-111")
        cfg.set("llm.api_key", "sk-super-secret-value-999")
        cfg.set("llm.model_name", "DSV4-0731-internal")
        cfg.set("llm.prompt", "机密自定义提示词不应该导出")
        cfg.set("stt.glossary", [{"term": "绝密项目代号", "variants": []}])
        cfg.set("meeting.max_output_tokens", 8192)
        cfg.set("meeting.context_window_tokens", 65536)

        logs_dir = tmp_path / ".sayink" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "sayink.log").write_text(
            "header line\n"
            + ("filler log entry line\n" * 120)
            + "Bearer sk-bearer-abc123 key=sk-super-secret-value-999\n",
            encoding="utf-8",
        )
        (logs_dir / "crash.log").write_text(
            "===== [SESSION START] 2026-12-02 SayInk 3.0.13 pid=42 session=deadbeef =====\n"
            r'File "C:\Users\zyjhandsome\app\main.py", line 10' + "\n",
            encoding="utf-8",
        )

        dest = tmp_path / suggest_diagnostics_filename(now=datetime(2026, 12, 2, 20, 15, 0))
        result = export_diagnostics_bundle(
            dest,
            config=cfg,
            log_dir=logs_dir,
            max_log_bytes=1200,
            session_id="deadbeef",
        )
        assert result.path == dest
        assert dest.is_file()
        assert "summary.json" in result.included_files
        assert "logs/sayink.log" in result.included_files
        assert "logs/crash.log" in result.included_files

        with zipfile.ZipFile(dest, "r") as zf:
            summary_raw = zf.read("summary.json").decode("utf-8")
            sayink_log = zf.read("logs/sayink.log").decode("utf-8")
            crash_log = zf.read("logs/crash.log").decode("utf-8")

        summary = json.loads(summary_raw)
        assert summary["session_id"] == "deadbeef"
        assert summary["llm"]["api_endpoint"] == "https://internal.corp/v1"
        assert summary["llm"]["api_key_configured"] is True
        assert summary["meeting"]["max_output_tokens"] == 8192
        assert summary["meeting"]["context_window_tokens"] == 65536
        # Sensitive config fields must never appear in summary.json
        for forbidden in ("sk-super-secret-value-999", "tok-secret-111", "alice", "机密自定义提示词", "绝密项目代号"):
            assert forbidden not in summary_raw
        # Logs must be redacted and tail-truncated on a line boundary
        assert "sk-bearer-abc123" not in sayink_log
        assert "sk-super-secret-value-999" not in sayink_log
        assert "[diagnostics: truncated" in sayink_log
        assert "zyjhandsome" not in crash_log
        assert r"C:\Users\[USER]\app\main.py" in crash_log
        sayink_entry = next(item for item in summary["logs"] if item["archive_path"] == "logs/sayink.log")
        assert sayink_entry["truncated"] is True
    finally:
        cfg._save_timer.stop()


def test_diagnostics_export_succeeds_even_when_log_dir_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("sayink.config.default_secret_store", lambda: None)
    monkeypatch.setattr("sayink.config.Config._sync_registry_auto_start", lambda self: None)
    cfg = Config(config_dir=tmp_path / ".empty")
    try:
        summary = build_diagnostics_summary(cfg, session_id="abcd1234")
        assert summary["session_id"] == "abcd1234"
        dest = tmp_path / "diag.zip"
        result = export_diagnostics_bundle(dest, config=cfg, log_dir=tmp_path / "no-such-dir")
        assert result.included_files == ("summary.json",)
        with zipfile.ZipFile(dest, "r") as zf:
            assert zf.namelist() == ["summary.json"]
    finally:
        cfg._save_timer.stop()


def test_minutes_advanced_settings_toggle_persists_budgets_and_thinking(qapp, tmp_path, monkeypatch):
    from sayink.ui.settings_window import SettingsWindow

    monkeypatch.setattr("sayink.config.default_secret_store", lambda: None)
    monkeypatch.setattr("sayink.config.Config._sync_registry_auto_start", lambda self: None)
    monkeypatch.setattr(SettingsWindow, "_rebuild_model_cards", lambda self: None)
    monkeypatch.setattr(SettingsWindow, "_refresh_audio_device_lists", lambda self: None)
    monkeypatch.setattr("sayink.speech_recognizer.is_model_downloaded", lambda _mid: False)

    cfg = Config(config_dir=tmp_path / ".adv")
    settings = SettingsWindow(cfg)
    try:
        pp = settings.polish_page
        assert pp.minutes_advanced_wrap.isHidden()
        pp.minutes_advanced_toggle.click()
        assert not pp.minutes_advanced_wrap.isHidden()

        pp.minutes_context_spin.setValue(8192)
        pp.minutes_max_output_spin.setValue(8192)
        pp.minutes_disable_thinking_row.setChecked(True)
        # Context window must automatically stay >= max_output + 4096.
        assert cfg.get("meeting.max_output_tokens") == 8192
        assert cfg.get("meeting.context_window_tokens") >= 8192 + 4096
        assert cfg.get("meeting.disable_thinking") is True
    finally:
        settings.close()
        settings.deleteLater()
        cfg._save_timer.stop()

