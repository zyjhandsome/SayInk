"""
Integration tests aligned with README「操作指南」与「声音收录」。

覆盖：按住快捷键录音、松开识别、Esc 取消、短按防误触、
持续转写模式、三种音频来源配置、ASR 标签清洗后输出。
"""

from __future__ import annotations

import sys

import numpy as np
from PyQt6.QtWidgets import QApplication
from pynput import keyboard
from unittest.mock import patch

from tests.helpers.app_harness import app_harness
from sayink.app import MIN_AUDIO_SAMPLES
from sayink.hotkey_manager import HotKeyManager
from sayink.text_paster import PasteResult


def test_readme_version_matches_the_package():
    from pathlib import Path

    from sayink.version import __version__

    text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert f"当前 **{__version__}**" in text
    assert f"SayInk-Setup-{__version__}.exe" in text
    assert f"SayInk-Setup-{__version__}-full.exe" in text


def test_recording_bar_receives_the_saved_esc_preference_on_startup():
    with app_harness({"audio.esc_stops_continuous": False}) as h:
        h["floating"].set_esc_stops_continuous.assert_called_with(False)


class TestReadmeSharedRecognition:
    def test_dictation_does_not_keep_audio_even_if_legacy_recovery_flag_is_set(self):
        with app_harness() as h:
            h["recorder"].set_recovery_directory.assert_called_once_with(None)
            h["recorder"].set_separate_lanes.assert_called_once_with(False)
        with app_harness({"audio.recovery_enabled": True}) as h:
            h["recorder"].set_recovery_directory.assert_called_once_with(None)

    def test_boundary_context_requires_user_choice_and_a_timestamp_model(self):
        for enabled in (False, True):
            with app_harness({"stt.boundary_context_enabled": enabled}) as h:
                app = h["app"]
                app._set_boundary_context_for_model("funasr-nano")
                h["recorder"].set_boundary_context.assert_called_with(False)
                app._set_boundary_context_for_model("fireredasr2-ctc")
                h["recorder"].set_boundary_context.assert_called_with(enabled)

    def test_repeated_speech_and_mixed_languages_reach_output_intact(self):
        spoken = "请注意。" * 8 + "こんにちは。继续中文。"
        with app_harness() as h:
            h["app"]._on_recording_finished(np.ones(3200, dtype=np.float32))
            h["app"]._on_final_result("<asr_text>" + spoken + "</asr_text>")
            assert h["paster"].paste_async.call_args.args[0] == spoken
            h["paster"].paste_async.call_args.args[1]("sent")
            assert h["history"].enqueue.call_args.args[0].raw_text == spoken

    def test_glossary_output_still_keeps_the_asr_original_in_history(self):
        with app_harness({"stt.glossary": [{"term": "五证", "variants": ["五中"]}]}) as h:
            h["app"]._on_recording_finished(np.ones(3200, dtype=np.float32))
            h["app"]._on_final_result("五中资料")
            assert h["paster"].paste_async.call_args.args[0] == "五证资料"
            h["paster"].paste_async.call_args.args[1]("sent")
            record = h["history"].enqueue.call_args.args[0]
            assert record.raw_text == "五中资料" and record.polished_text == "五证资料"

    def test_meeting_keeps_its_own_audio_source_and_shares_recognition_parameters(self):
        from sayink.meeting_session import MeetingOptions

        # A legacy empty meeting source used to mean 「跟随转写」; it is mixed now.
        with app_harness({"audio.input_source": "microphone", "meeting.input_source": "",
                          "stt.language": "en", "stt.glossary": [{"term": "SayInk"}]}) as h:
            options = MeetingOptions.from_config(h["config"])
            assert options.input_source == "mixed"
            h["recorder"].start_continuous.side_effect = lambda: setattr(h["recorder"], "is_continuous", True)
            assert h["app"].start_meeting(options)
            assert h["recorder"].configure.call_args.kwargs["input_source"] == "mixed"
            assert h["recognizer"].configure.call_args.kwargs["hotwords"] == "SayInk"
            assert h["recognizer"].configure.call_args.kwargs["language"] == "en"

    def test_single_transcription_keeps_output_until_key_release(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            app = h["app"]
            h["recorder"].is_recording = True
            app._on_segment_ready(np.ones(3200, dtype=np.float32))
            app._on_final_result("内部已断句")
            h["paster"].paste_async.assert_not_called()
            h["recorder"].is_recording = False
            assert app._emit_hold_output_if_ready()
            assert h["paster"].paste_async.call_args.args[0] == "内部已断句"


def test_refinement_completion_notification_matches_saved_template():
    from sayink.meeting_store import MeetingNotes

    with app_harness() as h:
        app = h["app"]
        app._main = None
        for template_id, expected in (("refine", "原文已精整"), ("general", "会议纪要已生成")):
            with patch.object(app.meeting.store, "get_notes", return_value=MeetingNotes("m", template_id=template_id)):
                app._on_minutes_generated("m")
            assert expected in h["tray"].showMessage.call_args.args[1]


class TestReadmeExitProtection:
    """Returning from exit allows the current session to finish normally."""

    def test_return_then_stop_and_finish_before_exit(self):
        with app_harness({"audio.trigger_mode": "continuous", "llm.enabled": False}) as h:
            app = h["app"]
            app._current_session_id = "exit-session"
            h["recorder"].is_recording = True
            h["recorder"].is_continuous = True
            audio = np.ones(MIN_AUDIO_SAMPLES * 2, dtype=np.float32)
            app._on_segment_ready(audio)
            app._on_segment_ready(audio)
            with patch("sayink.app.QMessageBox") as boxes, patch("sayink.app.QApplication.quit") as quit_app:
                dialog = boxes.return_value
                dialog.addButton.side_effect = ["return", "discard"]
                dialog.clickedButton.return_value = "return"
                app._quit()
                quit_app.assert_not_called()

            app._stop_continuous_user_session()
            h["recorder"].is_continuous = False
            h["recorder"].is_recording = False
            for text in ("第一句", "第二句"):
                app._on_final_result(text)
                h["paster"].paste_async.call_args.args[1]("sent")
                app._pump_segment_queue()
            records = [call.args[0] for call in h["history"].enqueue.call_args_list]
            assert [record.raw_text for record in records] == ["第一句", "第二句"]
            assert {record.session_id for record in records} == {"exit-session"}
            with patch("sayink.app.QMessageBox") as boxes, patch("sayink.app.QApplication.quit") as quit_app:
                app._quit()
                boxes.assert_not_called()
                quit_app.assert_called_once()


class TestReadmeHoldHotkeyFlow:
    """README: 按住 Ctrl+Space 开始录音，松开停止。"""

    def test_hotkey_mode_starts_recording_when_model_ready(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            app = h["app"]
            app._on_recording_start()

            h["floating"].show_recording.assert_called_once()
            h["recorder"].start.assert_called_once_with(continuous=False)
            h["sound"].play_start.assert_called_once()
            h["tray"].set_recording.assert_called_with(True)

    def test_hotkey_mode_blocked_when_model_not_ready(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recognizer"].is_ready = False
            h["recognizer"].is_loading = False
            h["app"]._on_recording_start()

            h["floating"].show_recording.assert_not_called()
            h["recorder"].start.assert_not_called()
            h["floating"].show_error.assert_called_once()

    def test_continuous_mode_uses_hotkey_start_handler(self):
        with app_harness({"audio.trigger_mode": "continuous"}) as h:
            h["app"]._on_recording_start()

            h["floating"].show_recording.assert_not_called()
            h["recorder"].start.assert_not_called()

    def test_continuous_hotkey_start_begins_listening(self):
        with app_harness({"audio.trigger_mode": "continuous"}) as h:
            with patch.object(h["app"], "_start_continuous_listening") as start_cont:
                h["app"]._on_continuous_hotkey_start()
                start_cont.assert_called_once()

    def test_release_stops_recording_and_starts_asr(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recorder"].is_recording = True
            h["app"]._on_recording_stop()

            h["sound"].play_stop.assert_called_once()
            h["recorder"].stop.assert_called_once()
            h["tray"].set_recording.assert_called_with(False)

    def test_short_release_without_recording_resets_ui(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recorder"].is_recording = False
            h["app"]._on_recording_stop()

            h["recorder"].stop.assert_not_called()
            h["tray"].set_recording.assert_called_with(False)
            h["tray"].set_activity_tooltip.assert_called_with(None)

    def test_release_of_refused_hold_keeps_the_reason_on_screen(self):
        """README P0: 加载中不被其它错误盖住. Letting go of a hold refused
        while the model loads (or the previous utterance is still being
        recognized) used to hide the bar and drop the loading lock."""
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recorder"].is_recording = False
            h["recognizer"].is_loading = True
            h["floating"].reset_mock()
            h["tray"].reset_mock()
            h["app"]._on_recording_stop()
            h["floating"].dismiss_if_idle.assert_not_called()
            h["tray"].set_activity_tooltip.assert_not_called()

            h["recognizer"].is_loading = False
            h["app"]._is_transcribing = True
            h["app"]._on_recording_stop()
            h["floating"].dismiss_if_idle.assert_not_called()
            h["tray"].set_activity_tooltip.assert_not_called()

    def test_esc_during_hold_cancels_once_and_keeps_cancelled_visible(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            app = h["app"]
            h["recorder"].is_recording = True
            h["recorder"].cancel.side_effect = lambda: setattr(h["recorder"], "is_recording", False)
            h["floating"].reset_mock()
            # The hotkey manager emits both signals for one Esc press.
            app._on_esc_pressed()
            app._on_recording_cancel()

            h["recorder"].cancel.assert_called_once()
            h["floating"].show_cancelled.assert_called_once()
            assert h["floating"].mock_calls[-1][0] == "show_cancelled"

    def test_esc_cancels_recording(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recorder"].is_recording = True
            h["app"]._on_recording_cancel()

            h["recorder"].cancel.assert_called_once()
            h["floating"].show_cancelled.assert_called_once()
            h["floating"].dismiss_if_idle.assert_called()

    def test_esc_without_a_live_recording_cancels_nothing(self):
        """README: 录音中 Esc 取消。A hold that never started (refused while
        the previous utterance was still recognizing) leaves nothing to cancel."""
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recorder"].is_recording = False
            h["floating"].reset_mock()
            h["app"]._on_recording_cancel()

            h["recorder"].cancel.assert_not_called()
            h["floating"].show_cancelled.assert_not_called()
            h["floating"].dismiss_if_idle.assert_not_called()

    def test_recording_too_short_shows_friendly_error(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            short = np.zeros(MIN_AUDIO_SAMPLES - 1, dtype=np.float32)
            h["app"]._on_recording_finished(short)

            h["floating"].show_error.assert_called_once()
            err_msg = h["floating"].show_error.call_args[0][0]
            assert "录音过短" in err_msg

    def test_valid_recording_begins_transcription(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            audio = np.zeros(MIN_AUDIO_SAMPLES, dtype=np.float32)
            h["app"]._on_recording_finished(audio)

            h["recognizer"].transcribe_final.assert_called_once()
            h["floating"].show_recognizing.assert_called_once()
            assert h["app"]._is_transcribing is True

    def test_confirmed_text_accumulates_on_the_listening_bar(self):
        with app_harness({"audio.trigger_mode": "continuous", "llm.enabled": False}) as h:
            h["app"]._on_final_result("今天天气不错")
            h["app"]._on_final_result("我们出发吧")
            shown = [
                call.args[0]
                for call in h["floating"].show_live_transcript.call_args_list
            ]
            assert shown[-1] == "今天天气不错我们出发吧"

    def test_hold_slice_text_shows_while_the_key_is_still_down(self):
        with app_harness({"audio.trigger_mode": "hotkey", "llm.enabled": False}) as h:
            h["recorder"].is_recording = True
            h["app"]._on_partial_result("前十五秒")
            h["app"]._on_final_result("前十五秒还在说")
            shown = [
                call.args[0]
                for call in h["floating"].show_live_transcript.call_args_list
            ]
            assert shown[0] == "前十五秒"
            assert shown[-1] == "前十五秒还在说"
            h["floating"].dismiss_if_idle.assert_not_called()


class TestReadmeHotkeyManagerToApp:
    """README: 单次转写按住约 0.18 秒、持续转写约 0.30 秒；短按不进入。"""

    def test_ctrl_space_hold_emits_recording_start(self):
        app = QApplication.instance() or QApplication(sys.argv)
        mgr = HotKeyManager("ctrl+space", parent=app)
        started = []
        mgr.recording_start.connect(lambda: started.append(True))
        mgr._on_press(keyboard.Key.ctrl_l)
        mgr._on_press(keyboard.Key.space)
        assert mgr._hold_pending
        mgr._on_hold_timeout()
        assert started

    def test_app_connects_hotkey_recording_start_signal(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["hotkey"].recording_start.connect.assert_called()


class TestReadmeHotkeyBindingRules:
    """README: 录制支持 F1–F12；Esc 不能作为录音键；短按先松 Shift 也输入 X。"""

    def test_function_keys_parse_with_a_modifier(self):
        from sayink.hotkey_manager import parse_hotkey

        for n in (1, 5, 12):
            assert parse_hotkey(f"ctrl+f{n}") == {keyboard.Key.ctrl_l, getattr(keyboard.Key, f"f{n}")}

    def test_capture_box_never_produces_an_esc_binding(self):
        from sayink.ui.hotkey_edit import _qt_key_to_name
        from PyQt6.QtCore import Qt

        assert _qt_key_to_name(Qt.Key.Key_Escape) == ""

    def test_shift_first_short_tap_does_not_hint_too_short(self, monkeypatch):
        app = QApplication.instance() or QApplication(sys.argv)
        mgr = HotKeyManager("shift+x", parent=app)
        hints = []
        mgr.hotkey_tap_too_short.connect(lambda: hints.append(True))
        mgr._on_press(keyboard.Key.shift_l)
        mgr._on_press(keyboard.KeyCode.from_char("x"))
        assert mgr._hold_pending
        mgr._hold_started_at -= 0.1
        mgr._on_release(keyboard.Key.shift_l)
        assert not mgr._hold_pending
        assert hints == []


class TestReadmeAutoStart:
    """README: 开机自启命令须能从任意目录启动，源码运行时经由解释器执行 run.py。"""

    def test_registry_command_is_absolute_and_quoted(self, monkeypatch):
        import os
        from sayink.app import auto_start_command

        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        command = auto_start_command()
        assert command.endswith(" --autostart")
        quoted_portion = command[: -len(" --autostart")]
        parts = [p for p in quoted_portion.split('"') if p.strip()]
        assert all(os.path.isabs(p) for p in parts)
        assert parts[-1].endswith("run.py")


class TestReadmeContinuousMode:
    """README FAQ: 持续转写 — 按住快捷键开始，Esc 或转写条「结束」结束。"""

    def test_stt_ready_does_not_auto_start_continuous(self):
        with app_harness({"audio.trigger_mode": "continuous", "hotkey": "ctrl+space"}) as h:
            with patch.object(h["app"], "_start_continuous_listening") as start_cont:
                # Cold boot ready stays completely silent (no floating bar, no tray toast).
                h["app"]._on_stt_ready()
                start_cont.assert_not_called()
                h["floating"].show_continuous_idle.assert_not_called()
                h["floating"].clear_model_loading_lock.assert_called()
                h["floating"].dismiss_if_idle.assert_called()
                h["tray"].showMessage.assert_not_called()

                # When user explicitly awaited model readiness, single-surface HUD shows stop hint without tray duplicate.
                h["app"]._reload_coordinator().user_awaited_model_ready = True
                h["app"]._on_stt_ready()
                h["floating"].show_success.assert_called_once()
                title, subtitle = h["floating"].show_success.call_args.args
                assert "持续转写" in title
                assert "Esc 或转写条「结束」" in subtitle
                h["tray"].showMessage.assert_not_called()

    def test_continuous_short_tap_does_not_show_idle_float(self):
        with app_harness({"audio.trigger_mode": "continuous", "hotkey": "ctrl+space"}) as h:
            h["recorder"].is_continuous = False
            h["app"]._on_hotkey_tap_too_short()
            h["floating"].show_continuous_idle.assert_not_called()
            h["tray"].showMessage.assert_called()

    def test_recognition_error_after_session_ended_does_not_reopen_the_mic(self):
        """Settings save / model reload / device loss end the session; a late
        recognition error must not start listening again on its own."""
        with app_harness({"audio.trigger_mode": "continuous"}) as h:
            h["recorder"].is_continuous = False
            h["app"]._continuous_user_stopped = False
            with patch("sayink.app.QTimer.singleShot") as later:
                h["app"]._on_recognizer_error("识别失败")
            assert not any(
                c.args[1] == h["app"]._start_continuous_listening
                for c in later.call_args_list
            )

    def test_close_button_stops_continuous_session(self):
        with app_harness({"audio.trigger_mode": "continuous"}) as h:
            h["recorder"].is_continuous = True
            h["app"]._stop_continuous_user_session()
            h["recorder"].stop_continuous.assert_called_once()
            h["floating"].show_continuous_stopped.assert_called_once()
            assert h["app"]._continuous_user_stopped is True

    def test_stt_ready_shows_hotkey_hint_in_hotkey_mode(self):
        with app_harness({"audio.trigger_mode": "hotkey", "hotkey": "ctrl+space"}) as h:
            with patch.object(h["app"], "_start_continuous_listening") as start_cont:
                # Cold boot ready stays silent.
                h["app"]._on_stt_ready()
                start_cont.assert_not_called()
                h["floating"].show_success.assert_not_called()
                h["tray"].showMessage.assert_not_called()

                # User awaited model load -> shows hotkey hint on FloatingWindow without duplicating tray toast.
                h["app"]._reload_coordinator().user_awaited_model_ready = True
                h["app"]._on_stt_ready()
                h["floating"].show_success.assert_called_once()
                msg = " ".join(h["floating"].show_success.call_args.args)
                assert "Ctrl" in msg or "ctrl" in msg.lower()
                h["tray"].showMessage.assert_not_called()

    def test_settings_switch_defers_while_continuous_listening(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["recorder"].is_continuous = True
            with patch.object(h["app"], "_stop_continuous_listening") as stop_cont:
                h["app"]._on_settings_changed()
                stop_cont.assert_not_called()
            assert h["app"]._reload_coordinator().deferred_audio_settings is True

    def test_segment_queue_processed_after_transcription(self):
        with app_harness({"audio.trigger_mode": "continuous"}) as h:
            app = h["app"]
            app._is_transcribing = True
            seg = np.zeros(MIN_AUDIO_SAMPLES, dtype=np.float32)
            app._enqueue_audio(seg)
            app._is_transcribing = False
            app._recorder.is_continuous = True

            app._pump_segment_queue()
            h["recognizer"].transcribe_final.assert_called_once_with(seg, retry_empty=True)


def test_readme_single_short_retry_preserves_one_output_and_history_row_after_release():
    """The shared retry recovers words while a held utterance still outputs once."""
    from sayink.speech_recognizer import TranscribeWorker
    from tests.test_app_history_wiring import _enqueued_records
    from tests.test_asr_short_retry import Recognizer, audio

    with app_harness({"audio.trigger_mode": "hotkey", "llm.enabled": False}) as h:
        app = h["app"]
        engine = Recognizer(["", "<asr_text>前半句</asr_text>", "后半句"])

        def transcribe(samples, **options):
            worker = TranscribeWorker(engine, samples, **options)
            worker.result_ready.connect(app._on_final_result)
            worker.error.connect(app._on_recognizer_error)
            worker.run()

        h["recognizer"].transcribe_final.side_effect = transcribe
        h["recorder"].is_recording = True
        with patch("sayink.app.QTimer.singleShot"):
            app._begin_transcription(audio())
            assert len(engine.seen) == 2  # the empty first decode was recovered
            h["paster"].paste_async.assert_not_called()
            app._begin_transcription(audio())
            assert len(engine.seen) == 3  # valid text is not decoded again
            h["paster"].paste_async.assert_not_called()
            h["history"].enqueue.assert_not_called()

            h["recorder"].is_recording = False
            app._on_recording_finished(np.zeros(1, dtype=np.float32))
            assert h["paster"].paste_async.call_count == 1
            assert h["paster"].paste_async.call_args.args[0] == "前半句后半句"
            h["paster"].paste_async.call_args.args[1]("pasted")
            assert not app._emit_hold_output_if_ready()

        records = _enqueued_records(h["history"])
        assert len(records) == 1
        assert records[0].raw_text == "前半句后半句"
        assert records[0].duration_ms == 700 and records[0].trigger_mode == "hotkey"
        assert records[0].speaker_id == 0
        assert h["paster"].paste_async.call_count == 1
        assert h["recognizer"].transcribe_final.call_count == 2


class TestReadmeAsrOutputAndPaste:
    """README: 识别结果去掉 <asr_text>；可选润色后粘贴。"""

    def test_final_result_strips_asr_tags_before_output(self):
        with app_harness({"audio.trigger_mode": "hotkey", "llm.enabled": False}) as h:
            with patch.object(h["app"], "_output_text") as out:
                h["app"]._on_final_result("<asr_text>你好世界</asr_text>")
                out.assert_called_once_with("你好世界")

    def test_empty_recognition_shows_error_in_hotkey_mode(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            h["app"]._on_final_result("   ")
            h["floating"].show_error.assert_called()
            assert h["app"]._is_transcribing is False

    def test_llm_enabled_routes_to_polisher(self):
        with app_harness(
            {
                "audio.trigger_mode": "hotkey",
                "llm.enabled": True,
                "llm.api_url": "http://localhost/v1",
                "llm.api_key": "k",
                "llm.model_name": "m",
            }
        ) as h:
            h["app"]._on_final_result("测试文本")
            h["polisher"].polish.assert_called_once()
            h["floating"].show_polishing.assert_called_once()
            assert h["floating"].show_polishing.call_args.kwargs["action"] == "润色"
            assert h["tray"].set_activity_tooltip.call_args[0][0] == "polishing"

    def test_correct_mode_shows_correcting_not_polishing(self):
        with app_harness(
            {
                "audio.trigger_mode": "hotkey",
                "llm.enabled": True,
                "llm.mode": "correct",
                "llm.api_url": "http://localhost/v1",
                "llm.api_key": "k",
                "llm.model_name": "m",
            }
        ) as h:
            h["app"]._on_final_result("测试文本")
            h["polisher"].polish.assert_called_once()
            assert h["floating"].show_polishing.call_args.kwargs["action"] == "润色"
            assert h["tray"].set_activity_tooltip.call_args[0][0] == "polishing"
            assert h["polisher"].polish.call_args.kwargs.get("mode", "polish") == "polish"

    def test_polish_disabled_skips_model_even_if_configured(self):
        with app_harness(
            {
                "audio.trigger_mode": "hotkey",
                "llm.enabled": False,
                "llm.api_url": "http://localhost/v1",
                "llm.api_key": "k",
                "llm.model_name": "m",
            }
        ) as h:
            with patch.object(h["app"], "_output_text") as out:
                h["app"]._on_final_result("测试文本")
                h["polisher"].polish.assert_not_called()
                out.assert_called_once_with("测试文本")

    def test_polish_enabled_without_model_outputs_raw(self):
        with app_harness(
            {
                "audio.trigger_mode": "hotkey",
                "llm.enabled": True,
                "llm.api_url": "",
                "llm.api_key": "",
                "llm.model_name": "",
            }
        ) as h:
            with patch.object(h["app"], "_output_text") as out:
                h["app"]._on_final_result("测试文本")
                h["polisher"].polish.assert_not_called()
                out.assert_called()

    def test_output_text_pastes_without_polish(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            with patch.object(h["app"], "_on_polish_complete", wraps=h["app"]._on_polish_complete):
                h["app"]._output_text("直接粘贴")
                h["paster"].paste_async.assert_called_once()
                assert h["paster"].paste_async.call_args[0][0] == "直接粘贴"

    def test_user_spoken_html_tags_survive_while_asr_markers_go(self):
        """README: 只去识别器自身的标记，口述的 <div> 保留。"""
        from sayink.speech_recognizer import normalize_asr_output

        assert normalize_asr_output("<|zh|><asr_text>写一个 <div> 标签<sil>") == "写一个 <div> 标签"

    def test_whole_japanese_utterance_is_kept(self):
        """README: 整句都是日语时原样保留。"""
        from sayink.speech_recognizer import normalize_asr_output

        text = "こんにちは、今日はいい天気ですね。"
        assert normalize_asr_output(text) == text

    def test_unverified_paste_tells_the_user_to_check(self):
        """README: 粘贴键发出后前台变了 → 「已发送 · 未确认」。"""
        with app_harness({"audio.trigger_mode": "hotkey", "llm.enabled": False}) as h:
            app = h["app"]
            app._output_text("你好")
            h["paster"].paste_async.call_args[0][1](PasteResult("unverified", detail="focus_changed_after_send"))
            title = h["floating"].show_info.call_args[0][0]
            assert "未确认" in title

    def test_long_hold_is_sliced_at_a_quiet_frame(self):
        """README: 超过 15 秒的长句在最安静处分片。"""
        from sayink.speech_recognizer import SAMPLE_RATE, plan_audio_slices

        audio = np.full(int(20 * SAMPLE_RATE), 0.5, dtype=np.float32)
        quiet = slice(int(13.0 * SAMPLE_RATE), int(13.1 * SAMPLE_RATE))
        audio[quiet] = 0.01
        first = plan_audio_slices(audio, SAMPLE_RATE, slice_sec=15.0, overlap_sec=0.4)[0]
        assert 12.9 * SAMPLE_RATE <= first.size <= 13.2 * SAMPLE_RATE


class TestReadmeAudioSources:
    """README: 麦克风 / 电脑播放 / 混合 三种音频来源。"""

    def test_apply_audio_config_microphone(self):
        with app_harness({"audio.input_source": "microphone"}) as h:
            h["recorder"].configure.assert_called()
            args, kwargs = h["recorder"].configure.call_args
            assert kwargs.get("input_source") == "microphone" or args[0] == "microphone"

    def test_apply_audio_config_system(self):
        with app_harness(
            {"audio.input_source": "system", "audio.system_device_index": 17}
        ) as h:
            h["recorder"].configure.reset_mock()
            h["app"]._apply_audio_config()
            kwargs = h["recorder"].configure.call_args.kwargs
            assert kwargs["input_source"] == "system"
            assert kwargs["mic_device_index"] == -1
            assert "system_device_index" in kwargs

    def test_apply_audio_config_mixed(self):
        with app_harness(
            {
                "audio.input_source": "mixed",
                "audio.mic_device_index": 0,
                "audio.system_device_index": 17,
            }
        ) as h:
            h["app"]._apply_audio_config()
            kwargs = h["recorder"].configure.call_args.kwargs
            assert kwargs["input_source"] == "mixed"

    def test_invalid_source_falls_back_to_microphone(self):
        with app_harness({"audio.input_source": "invalid"}) as h:
            h["app"]._apply_audio_config()
            kwargs = h["recorder"].configure.call_args.kwargs
            assert kwargs["input_source"] == "microphone"


class TestReadmeIslandCopy:
    def test_readme_and_build_point_to_engine_nav(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        readme = (root / "README.md").read_text(encoding="utf-8")
        build = (root / "build.py").read_text(encoding="utf-8")
        assert "设置 → 模型" not in readme
        assert "设置 → 引擎" in readme
        assert "模型加载中" not in readme
        assert "模型载入中" in readme
        assert "设置 → 模型" not in build
        assert "设置 → 引擎" in build

    def test_readme_describes_main_window_not_island(self):
        from pathlib import Path

        text = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        assert "打开 SayInk" in text
        assert "转写条" in text or "薄" in text
        assert "双击托盘会唤醒空间岛" not in text


class TestReadmeReliabilityPromises:
    """README states the guarantees covered by the reliability regression tests."""

    def _readme(self) -> str:
        from pathlib import Path

        return (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")

    def test_positioning_and_output_mode_are_documented(self):
        """P-01: dictation first; meeting capture never types into the front window."""
        from sayink.config import DEFAULT_CONFIG, TRIGGER_MODE_HOTKEY, OUTPUT_MODE_PASTE

        text = self._readme()
        assert DEFAULT_CONFIG["audio"]["trigger_mode"] == TRIGGER_MODE_HOTKEY
        assert DEFAULT_CONFIG["output"]["mode"] == OUTPUT_MODE_PASTE
        assert "**单次转写**（默认）" in text
        assert "持续转写（默认）" not in text
        assert "仅保存到历史" in text
        assert "自动模式下，麦克风默认输入光标" in text
        assert "两种固定选择都会在切换音源与重启后保留" in text
        assert "未保存 · 历史已关闭" in text

    def test_expected_latency_is_documented_and_matches_vad_hold(self):
        """F-19: README states measured latency; the silence figure tracks the code."""
        from sayink.vad_segmenter import SILENCE_HOLD_SEC

        text = self._readme()
        assert "预期延迟（本机实测" in text
        assert "实时率约 **0.5–0.8**" in text
        assert f"约 **{SILENCE_HOLD_SEC:.2f} 秒**静音判定" in text
        assert "说完要等几秒才出字，正常吗" in text

    def test_feedback_entry_and_truth_source_are_documented(self):
        """P-06 / P-10: README points at the issue tracker and names itself the truth source.
        The About page feedback row is hidden, so the README must not send users to it."""
        from pathlib import Path

        from sayink.updater import ISSUES_URL

        text = self._readme()
        assert "「GitHub 反馈」" not in text
        assert ISSUES_URL in text
        assert "**真相源：**" in text
        assert "不必再起 OpenSpec 变更" in text
        root = Path(__file__).resolve().parents[1]
        assert (root / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").exists()
        assert (root / ".github" / "ISSUE_TEMPLATE" / "feature_request.yml").exists()
        assert not (root / "1761310000").exists()
        assert list(root.glob("*.spec")) == []
        # OpenSpec keeps only config.yaml, historical merged specs/, and archived changes.
        assert {p.name for p in (root / "openspec").iterdir()} <= {"config.yaml", "specs", "changes"}
        live = [p for p in (root / "openspec" / "changes").iterdir() if p.name != "archive"]
        assert live == []

    def test_output_and_polish_guarantees_are_documented(self):
        text = self._readme()
        assert "就不发送粘贴键" in text
        assert "回退它自己的原文" in text
        assert "删改了原话里的数字" in text
        assert "「三万五」等中文数字换算后比对" in text
        assert "少了否定词" in text
        assert "已发送 · 未确认" in text
        assert "输出超时 · 已复制" in text
        assert "默认拒绝公网明文" in text
        assert "已确认的 `https://` 端点改为 `http://` 时会重新询问" in text
        assert "Key 可留空" in text

    def test_storage_and_update_guarantees_are_documented(self):
        text = self._readme()
        assert "Key 只在本次运行中有效" in text
        assert "残留的明文 Key 也会被清掉" in text
        assert "旧版 VoiceInk 还在运行时 SayInk 不会再开一个实例" in text
        assert "没有公布该安装包 SHA-256 时，SayInk 不会下载或自动安装" in text
        assert "SAYINK_SIGNTOOL_CMD" in text
        assert "SAYINK_RELEASE_PRIVATE_KEY" in text
        assert "Ed25519" in text
        assert "tools/run_tests_parallel.py" in text
        assert "长时间监听只在内存中保留当前这句话" not in text
        assert "自动暂停监听" in text

    # P-04: lite installer is the default download and the update channel.
    def test_lite_and_full_installers_are_documented(self):
        text = self._readme()
        assert "轻量包，默认" in text
        assert "-full.exe" in text
        assert "应用内自动更新一律下载轻量包" in text
        assert "升级会不会重新下载模型" in text
        assert "build_release.py --with-model" in text
        assert "Fun-ASR-Nano、说话人嵌入 CAM++、Silero VAD、多人发言检测（实验性）随安装包装好" in text
        assert "轻量包和完整包都带上这个模型" in text
        assert "轻量包和完整包都带上 CAM++ 和 Silero VAD" in text
        assert "不含 Fun-ASR-Nano" in text

    def test_unverified_claims_are_marked(self):
        from pathlib import Path

        text = self._readme()
        assert "准确率最高" not in text
        assert "（实验性）" in text
        assert "专注于 Windows 10/11 原生桌面体验" in text
        assert "xdotool" not in text
        eval_doc = (
            Path(__file__).resolve().parents[1] / "docs" / "meeting-speaker-eval.md"
        ).read_text(encoding="utf-8")
        assert "尚无数据" not in eval_doc
        assert "27.369%" in eval_doc and "5.865%" in eval_doc


class TestReadmeSettingsLifecycle:
    """README: 修改触发方式/音频来源后保存生效；关闭设置恢复快捷键。"""

    def test_settings_closed_resumes_hotkey_listener(self):
        with app_harness({"audio.trigger_mode": "hotkey"}) as h:
            settings = type("W", (), {"cancel_hotkey_capture": lambda self: None})()
            h["app"]._main = type("M", (), {"settings_panel": settings})()
            h["hotkey"].pause()
            h["app"]._on_settings_closed()
            h["hotkey"].resume.assert_called_once()


class TestReadmeMeetingNotes:
    """README「会议」promises, backed by tests/test_app_meeting_wiring.py
    and tests/test_meeting_*.py."""

    def _readme(self) -> str:
        from pathlib import Path

        return (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")

    def test_readme_documents_the_meeting_feature(self):
        text = self._readme()
        assert "### 会议" in text
        assert "开始会议" in text and "生成纪要" in text
        assert "不保存音频" in text
        assert "（待核对）" in text
        assert "历史 / 会议 / 通用 / 引擎 / AI 服务 / 关于" in text
        assert "Ctrl+1…6" in text
        # Speaker continuity + guided aux-model download are user-visible promises.
        assert "下载辅助模型" in text and "下载后开始" in text
        assert "沿用上一位" in text
        assert "docs/asr-benchmark.md" in text and "tools/asr_bench.py" in text
        assert "docs/recognition-optimization-20261022.md" in text
        assert "27.37%" in text and "5.87%" in text
        assert "离开输入框" in text and "后台静默加载新热词" in text
        assert "导入文字稿" in text and "GB18030" in text and ".vtt" in text
        assert "不会自动开始生成" in text
        assert "导入音视频" in text and "不会把原文件复制" in text and "声纹不写入磁盘" in text
        assert "取消后已识别的部分会保留" in text
        assert "全选只作用于已经加载出来的会议" in text
        assert "无法撤销" in text and "8 秒撤销" in text
        assert "录音保留期限" in text and "仅删除本场录音" in text and "清理已保存录音" in text
        assert "向远端模型发送『我的笔记』" in text and "建议姓名待确认" in text
        assert "只发文字稿，不发音频" not in text
        assert "纪要只发文字稿且远程端点首次需确认" not in text

    def test_readme_says_dictation_shares_the_meeting_stack(self):
        """持续转写 reuses the meeting speaker / VAD / glossary stack
        (tests/test_app_history_wiring.py::TestDictationShares*)."""
        text = self._readme()
        assert "持续转写与会议共用谨慎的说话人匹配" in text
        assert "再用可靠样本重新聚类" in text
        assert "高级识别设置" in text and "单次转写、持续转写与会议共用" in text
        assert "轻声自适应增益" in text and "按模式与音源自动启停" in text
        assert "麦克风 + 电脑声音" in text and "不随转写音源变化" in text and "仅用于本场" in text
        assert "跟随转写设置" not in text
        assert "加载失败并回退" in text and "已保存，待生效" in text
        assert "chat_completion()" in text
        # Settings copy uses the shared names; the old 会议-prefixed ones and retired manual switch guides are gone.
        for stale in (
            "设置 → 通用 → 会议 ",
            "会议断句方式",
            "会议术语表",
            "公共识别页可开关 CAM++ 增强",
            "轻声增强（默认关闭）",
        ):
            assert stale not in text

    def test_shared_recognition_settings_live_under_stt(self, tmp_path):
        from sayink.config import Config, DEFAULT_CONFIG, SHARED_RECOGNITION_KEYS
        from sayink.recognition_settings import RecognitionSettings

        assert tuple(SHARED_RECOGNITION_KEYS) == ("glossary", "language")
        for key in SHARED_RECOGNITION_KEYS:
            assert key in DEFAULT_CONFIG["stt"] and key not in DEFAULT_CONFIG["meeting"]
        cfg = Config(config_dir=tmp_path)
        assert RecognitionSettings.from_config(cfg).vad == "silero"

    def test_main_window_has_six_pages_in_readme_order(self):
        from sayink.ui.main_window import NAV_LABELS, PAGE_KEYS

        assert NAV_LABELS == ("历史", "会议", "通用", "引擎", "AI 服务", "关于")
        assert PAGE_KEYS == ("history", "meeting", "general", "engine", "polish", "about")

    def test_meeting_rows_are_saved_even_with_history_off(self):
        from sayink.meeting_session import MeetingOptions

        with app_harness({"history.enabled": False}) as h:
            app = h["app"]
            h["recorder"].start_continuous.side_effect = lambda: setattr(h["recorder"], "is_continuous", True)
            with patch("sayink.meeting_session.aux_model_path", return_value=None):
                assert app.start_meeting(MeetingOptions())
            app._on_segment_ready(np.ones(MIN_AUDIO_SAMPLES * 4, dtype=np.float32))
            app._on_final_result("会议里说的话")
            h["paster"].paste_async.assert_not_called()
            rows = [c.args[0] for c in h["history"].enqueue.call_args_list]
            assert [r.trigger_mode for r in rows] == ["meeting"]

    def test_esc_and_dictation_hotkeys_never_end_a_meeting(self):
        from sayink.meeting_session import MeetingOptions

        with app_harness({"audio.trigger_mode": "continuous", "audio.esc_stops_continuous": True}) as h:
            app = h["app"]
            h["recorder"].start_continuous.side_effect = lambda: setattr(h["recorder"], "is_continuous", True)
            with patch("sayink.meeting_session.aux_model_path", return_value=None):
                assert app.start_meeting(MeetingOptions())
            app._on_esc_pressed()
            app._on_recording_start()
            app._on_continuous_hotkey_start()
            assert app.meeting.is_active
            h["recorder"].stop_continuous.assert_not_called()

    def test_meeting_transcripts_survive_history_cleanup_and_clear_all(self, tmp_path):
        from sayink.history_store import HistoryStore, SegmentRecord
        from sayink.meeting_store import MeetingStore

        history = HistoryStore(db_path=tmp_path / "history.db")
        try:
            meetings = MeetingStore(history)
            record = meetings.create_meeting(title="周会")
            history.enqueue(SegmentRecord(
                session_id=record.id, seq=0, created_at=1, raw_text="会议原话", source="mixed",
                duration_ms=1000, trigger_mode="meeting", model="m",
            ))
            history.enqueue(SegmentRecord(
                session_id="dictation", seq=0, created_at=1, raw_text="转写原话", source="mic",
                duration_ms=1000, trigger_mode="hotkey", model="m",
            ))
            history.flush(timeout=2.0)
            history.enqueue_cleanup(retention_days=0, max_entries=0, active_session_id=None)
            history.enqueue_delete_all()
            history.flush(timeout=2.0)
            assert [s.raw_text for s in meetings.get_segments(record.id)] == ["会议原话"]
            assert history.get_session_segments("dictation") == []
            assert all(s.session_id != record.id for s in history.list_sessions())
        finally:
            history.close(timeout=2.0)

    def test_readme_and_terminology_sync_with_code_constants(self):
        from pathlib import Path

        from sayink.audio_recovery import (
            INCOMPLETE_QUOTA_GRACE_SECONDS,
            INCOMPLETE_RETENTION_SECONDS,
            MAX_RECOVERY_BYTES,
            MIN_FREE_BYTES,
            RETENTION_SECONDS,
        )
        from sayink.asr_correction import MAX_GLOSSARY_ENTRIES
        from sayink.config import DEFAULT_CONFIG
        from sayink.reload_coordinator import DEFERRED_APPLY_NOTICE
        from sayink.speech_recognizer import MAX_HOTWORD_CHARS, MAX_HOTWORDS

        root = Path(__file__).resolve().parents[1]
        text = (root / "README.md").read_text(encoding="utf-8")
        terminology = (root / "docs" / "terminology.md").read_text(encoding="utf-8")

        recovery_gb = MAX_RECOVERY_BYTES // (1024**3)
        assert recovery_gb == 5
        assert f"总量上限 {recovery_gb} GB" in text
        assert "录音缓存上限 2 GB" not in text
        assert "异常中断缓存需手动删除" not in text

        grace_hours = INCOMPLETE_QUOTA_GRACE_SECONDS // 3600
        incomplete_days = INCOMPLETE_RETENTION_SECONDS // 86400
        complete_days = RETENTION_SECONDS // 86400
        free_mb = MIN_FREE_BYTES // (1024**2)
        assert grace_hours == 24 and f"{grace_hours} 小时保护期" in text
        assert incomplete_days == 30 and f"超 {incomplete_days} 天自动清理" in text
        assert complete_days == 7 and f"保留 {complete_days} 天" in text
        assert free_mb == 128 and f"低于约 {free_mb} MB" in text

        # Lite installer size must be unified across Quick Start and FAQ.
        assert text.count("约 89 MB") >= 2
        assert "约 81 MB" not in text

        #Glossary & History defaults match truth-source constants.
        assert f"最多 {MAX_GLOSSARY_ENTRIES} 条、每条 {MAX_HOTWORD_CHARS} 字" in text
        assert f"前 {MAX_HOTWORDS} 条会作为**热词**" in text
        assert f"默认保留 **{DEFAULT_CONFIG['history']['retention_days']} 天**" in text
        assert f"最多 **{DEFAULT_CONFIG['history']['max_entries']} 场**" in text

        # Deferred-apply notice is documented consistently in README and terminology.md.
        assert DEFERRED_APPLY_NOTICE in text
        assert DEFERRED_APPLY_NOTICE in terminology
        assert "reload_coordinator.DEFERRED_APPLY_NOTICE" in terminology

        # Live incremental speaker reclustering & mixed stream continuity are documented in README and shared-recognition.md.
        shared_doc = (root / "docs" / "shared-recognition.md").read_text(encoding="utf-8")
        assert "后台增量重聚类" in text
        assert "会中增量重聚类与会后自动分组都不会合并两个已手动确认的身份" in text
        assert "增量重聚类" in shared_doc
        assert "默认混合单流采集统一使用" in shared_doc

    def test_readme_live_meeting_incrementally_reclusters_speakers_before_finalize(self, tmp_path):
        from dataclasses import replace as dc_replace
        from sayink.config import Config
        from sayink.history_store import HistoryStore, SegmentRecord
        from sayink.meeting_session import MeetingController, MeetingOptions, MeetingState, resolve_capabilities

        cfg = Config(config_dir=tmp_path / "cfg")
        history = HistoryStore(db_path=tmp_path / "live_readme.db")
        controller = MeetingController(cfg, history, pending_segments=lambda: 0)
        try:
            opts = MeetingOptions(title="增量聚类验证", vad="energy")
            caps = resolve_capabilities(cfg, opts, dictation_model_id="funasr-nano")
            record = controller.begin(opts, dc_replace(caps, speaker_model_available=False))
            v_a = np.array([1.0, 0.0, 0.0], dtype=np.float32)
            v_b = np.array([0.0, 1.0, 0.0], dtype=np.float32)
            for seq, (vec, learnable) in enumerate(((v_a, False), (v_a, True), (v_b, True))):
                start = record.started_at + seq * 4000
                sid = controller.speakers.assign(
                    vec, start_ms=start, end_ms=start + 3000, sample_key=seq, learnable=learnable
                )
                history.enqueue(
                    SegmentRecord(
                        record.id, seq, start + 3000, raw_text=f"段落{seq}", speaker_id=sid,
                        trigger_mode="meeting", duration_ms=3000, captured_at=start,
                    )
                )
            assert history.flush(timeout=2.0)
            assert controller.state is MeetingState.LIVE
            changed = controller.reconcile_live_speakers()
            assert changed == {0: 1}
            assert controller.store.flush(timeout=2.0)
            assert [s.speaker_id for s in controller.store.get_segments(record.id)] == [1, 1, 2]
        finally:
            controller.shutdown()
            history.close(timeout=2.0)
