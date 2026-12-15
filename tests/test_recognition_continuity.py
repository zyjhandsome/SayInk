"""Protect original content and overlap recognition with ordered output."""
from unittest.mock import patch

import numpy as np
import pytest

from sayink.speech_recognizer import SpeechRecognizer, TranscribeWorker, normalize_asr_output
from sayink.vad_segmenter import SpeechGate, SpeechSegmenter, make_meeting_segmenter
from tests.helpers.app_harness import app_harness
from tests.test_speech_recognizer import _FakeRecognizer

RATE = 16000
LLM = {"audio.trigger_mode": "continuous", "llm.enabled": True,
       "llm.api_url": "https://example.test/v1", "llm.api_key": "test", "llm.model_name": "test"}


class SequenceRecognizer:
    def __init__(self, texts):
        self.texts = iter(texts)
        self.audio = []

    def create_stream(self):
        from types import SimpleNamespace
        return SimpleNamespace(result=SimpleNamespace(text=next(self.texts)),
                               accept_waveform=lambda _rate, audio: self.audio.append(audio))

    def decode_stream(self, stream):
        if isinstance(stream.result.text, Exception):
            raise stream.result.text


def test_overflow_retry_uses_all_audio_and_an_acoustic_candidate():
    from sayink.speech_recognizer import decode_asr_slice

    audio = np.linspace(0.02, 0.1, 2 * RATE, dtype=np.float32)
    rec = SequenceRecognizer(["那个车，" * 40, "今天那个车", "那个车已经卖了"])
    assert decode_asr_slice(rec, audio) == "今天那个车已经卖了"
    assert len(rec.audio) == 3
    np.testing.assert_array_equal(rec.audio[1], audio[:19200])
    np.testing.assert_array_equal(rec.audio[2], audio[12800:])


@pytest.mark.parametrize("text", [
    "请注意。" * 8, "对，" * 4, "对对对", "那个那个那个", "对不起，开始吧",
    "对不对", "那个车，" * 6, "哈" * 30, " ".join(["8888"] * 100),
])
def test_realistic_repeats_and_numbers_do_not_trigger_extra_decodes(text):
    from sayink.speech_recognizer import decode_asr_slice

    rec = SequenceRecognizer([text])
    assert decode_asr_slice(rec, np.ones(15 * RATE, np.float32)) == text
    assert len(rec.audio) == 1


@pytest.mark.parametrize("spoken,expected", [
    ("对，" * 15, "对，对，对，"),
    ("对，" * 7, "对，" * 7),
    ("对" * 30, "对对对"),
    ("那个" * 13, "那个那个"),
    ("这个方案可以。" + "对，" * 12, "这个方案可以。对，对，对，"),
    ("嗯，" * 9 + "好的", "嗯，嗯，嗯，好的"),
    ("就是" * 8, "就是就是"),
    ("请注意。" * 8, "请注意。" * 8),
    ("那个车，" * 12, "那个车，" * 12),
    ("哈" * 30, "哈" * 30),
])
def test_filler_loop_compression_keeps_a_short_remnant(spoken, expected):
    from sayink.speech_recognizer import compress_asr_filler_loops

    assert compress_asr_filler_loops(spoken) == expected
    assert compress_asr_filler_loops(expected) == expected


def test_filler_loop_retries_and_keeps_recovered_speech():
    from sayink.speech_recognizer import decode_asr_slice

    # Under the character budget (13×2 chars, 8 s), so the old length gate
    # would have stored the loop. The halves hear the actual sentence.
    rec = SequenceRecognizer(["那个" * 13, "我们下周", "讨论预算"])
    assert decode_asr_slice(rec, np.ones(8 * RATE, np.float32)) == "我们下周讨论预算"
    assert len(rec.audio) == 3


def test_filler_loop_collapses_when_the_retry_still_loops():
    from sayink.speech_recognizer import decode_asr_slice

    loop = "对，" * 20
    rec = SequenceRecognizer([loop, loop, loop])
    assert decode_asr_slice(rec, np.ones(8 * RATE, np.float32)) == "对，对，对，"
    assert len(rec.audio) == 3


def test_filler_tail_keeps_the_sentence_when_retry_repeats_it():
    from sayink.speech_recognizer import decode_asr_slice

    spoken = "这个方案可以。" + "对，" * 12
    # Each half still carries a loop long enough to collapse; overlap drops the
    # duplicated tail before the remnant is shortened to three.
    rec = SequenceRecognizer([spoken, "这个方案可以。" + "对，" * 10, "对，" * 10])
    assert decode_asr_slice(rec, np.ones(8 * RATE, np.float32)) == "这个方案可以。对，对，对，"


def test_joined_slices_collapse_a_filler_loop_across_the_boundary():
    from sayink.speech_recognizer import finish_slice_texts

    merged = finish_slice_texts(["我们开始。" + "对，" * 10, "对，" * 10 + "下一个议题。"])
    assert merged.startswith("我们开始。")
    assert merged.endswith("下一个议题。")
    assert merged.count("对") == 3


@pytest.mark.parametrize("retry", [["", ""], [RuntimeError("native failure")],
                                   ["很多字" * 80, "很多字" * 80]])
def test_unsuccessful_overflow_retry_preserves_first_result_collapsed(retry):
    from sayink.speech_recognizer import decode_asr_slice

    original = "那个车，" * 40
    rec = SequenceRecognizer([original, *retry])
    assert decode_asr_slice(rec, np.ones(2 * RATE, np.float32)) == "那个车，"
    assert len(rec.audio) <= 3

    # Whole-sentence repetition that overflowed a 2 s clip still preserves the
    # first pass verbatim when the retry fails (sentence terminators are never folded).
    sentence_overflow = "请注意。" * 30
    rec_sent = SequenceRecognizer([sentence_overflow, *retry])
    assert decode_asr_slice(rec_sent, np.ones(2 * RATE, np.float32)) == sentence_overflow


def test_cancelled_overflow_does_not_start_another_native_decode():
    from sayink.speech_recognizer import decode_asr_slice

    original = "那个车，" * 40
    rec = SequenceRecognizer([original])
    assert decode_asr_slice(rec, np.ones(2 * RATE, np.float32), cancelled=lambda: True) == "那个车，"
    assert len(rec.audio) == 1


@pytest.mark.parametrize("seconds", [1, 2, 5, 8, 15])
def test_phrase_loop_under_length_budget_retries_and_recovers_or_collapses(seconds):
    from sayink.speech_recognizer import decode_asr_slice

    sample = "所有可以解" + "都已" * 17
    clip = np.ones(seconds * RATE, np.float32)

    # 1) Acoustic retry recovers the actual words even on 8 s / 15 s meeting segments.
    rec_recover = SequenceRecognizer([sample, "所有可以解决，", "都已经闭环"])
    assert decode_asr_slice(rec_recover, clip) == "所有可以解决，都已经闭环"
    assert len(rec_recover.audio) == 3

    # 2) When the second half still loops on the tail, the prefix stays and the loop folds to one copy.
    rec_still_loops = SequenceRecognizer([sample, "所有可以解", "都已" * 14])
    assert decode_asr_slice(rec_still_loops, clip) == "所有可以解都已"
    assert len(rec_still_loops.audio) == 3

    # 3) When both halves come back empty, the first pass's prefix is preserved with the loop folded.
    rec_empty = SequenceRecognizer([sample, "", ""])
    assert decode_asr_slice(rec_empty, clip) == "所有可以解都已"
    assert len(rec_empty.audio) == 3


@pytest.mark.parametrize("spoken,expected", [
    ("所有可以解" + "都已" * 17, "所有可以解都已"),
    ("目前进度" + "可以" * 6, "目前进度可以"),
    ("所有可以解" + "都已都已，都已都已，都已都已，都已都已", "所有可以解都已"),
    ("我们出发吧" + "神の" * 20, "我们出发吧神の"),
    ("I think " + "the " * 8 + "theater is open", "I think the theater is open"),
    ("I think " + "the, " * 7 + "theater is open", "I think " + "the, " * 7 + "theater is open"),
    ("请注意。" * 8, "请注意。" * 8),
    ("那个车，" * 6, "那个车，" * 6),
    ("哈" * 30, "哈" * 30),
    ("哈哈，" * 15, "哈哈，" * 15),
    (" ".join(["8888"] * 100), " ".join(["8888"] * 100)),
])
def test_general_repetition_loop_folding_preserves_valid_speech_and_word_boundaries(spoken, expected):
    from sayink.speech_recognizer import compress_asr_repetition_loops

    assert compress_asr_repetition_loops(spoken) == expected
    assert compress_asr_repetition_loops(expected) == expected


def test_joined_slices_collapse_a_general_phrase_loop_across_the_boundary():
    from sayink.speech_recognizer import finish_slice_texts

    # Neither slice alone reaches 6 glued repeats after the 12-char overlap seam
    # unless combined: 5 copies + 7 copies minus 5 overlapped copies = 7 copies.
    merged = finish_slice_texts(["所有可以解" + "都已" * 5, "都已" * 7 + "处理完毕。"])
    assert merged == "所有可以解都已处理完毕。"


@pytest.mark.parametrize("mode", ["single", "continuous", "meeting"])
@pytest.mark.parametrize("seconds", [15.0, 15.01, 15.1, 15.2, 30.01, 1800.1, 7200.1])
def test_continuous_speech_has_no_missing_or_duplicated_samples(mode, seconds):
    seg = make_meeting_segmenter() if mode == "meeting" else SpeechSegmenter()
    seg._adaptive = False  # Isolate splitting from the synthetic signal's noise floor.
    rng = np.random.default_rng(10)
    total = round(RATE * seconds)
    cursor = 0

    def check(out):
        nonlocal cursor
        if out is not None:
            overlap = getattr(out, "overlap_samples", 0)
            assert seg.last_bounds == (cursor - overlap, cursor - overlap + len(out))
            assert len(out) > overlap
            assert len(out) <= 15 * RATE
            cursor += len(out) - overlap

    for start in range(0, total, 1600):
        block = rng.uniform(0.04, 0.06, min(1600, total - start)).astype(np.float32)
        check(seg.feed(block))
    check(seg.flush())
    assert cursor == total


def test_immediate_tail_is_kept_even_if_neural_gate_has_not_reopened():
    class Gate(SpeechGate):
        calls = 0

        def is_speech(self, *_args, **_kwargs):
            self.calls += 1
            return self.calls <= 150

    seg = SpeechSegmenter(adaptive=False, gate=Gate())
    for _ in range(150):
        out = seg.feed(np.full(1600, 0.1, np.float32))
    assert out.size == 15 * RATE
    tail = np.full(160, 0.1, np.float32)
    assert seg.feed(tail) is None
    flushed = seg.flush()
    assert flushed is not None
    overlap = getattr(flushed, "overlap_samples", 0)
    assert overlap == int(RATE * 0.24)
    np.testing.assert_array_equal(flushed[overlap:], tail)
    assert seg.last_bounds == (15 * RATE - overlap, 15 * RATE + 160)
    assert seg.flush() is None


def test_continuation_protection_expires_after_a_real_pause():
    seg = SpeechSegmenter(adaptive=False)
    for _ in range(150):
        seg.feed(np.full(1600, 0.1, np.float32))
    for _ in range(20):
        seg.feed(np.zeros(1600, np.float32))
    seg.feed(np.full(1600, 0.1, np.float32))
    assert seg.flush() is None  # Independent 100 ms click still rejected.


@pytest.mark.parametrize("mode", ["hotkey", "continuous"])
def test_app_passes_validated_sub_100ms_tail_to_recognizer(mode):
    with app_harness({"audio.trigger_mode": mode}) as h:
        tail = np.full(160, 0.1, np.float32)
        h["app"]._on_segment_ready(tail)
        assert h["recognizer"].transcribe_final.call_args.args[0] is tail


@pytest.mark.parametrize("spoken", [
    "请注意。" * 8 + "下一项。", "哈" * 30, "对，" * 10 + "就这样。",
    "然后你这个月又有点长了，" * 12, "我们出发吧" + "神の" * 20,
    "我来说中文。こんにちは。继续中文。", "中文。안녕하세요 만나서 반갑습니다.再继续。",
    "مرحبا بالعالم", "Привет, мир!", "नमस्ते दुनिया",
])
def test_normalization_preserves_repetition_and_mixed_languages(spoken):
    assert normalize_asr_output(spoken) == spoken
    assert normalize_asr_output("<asr_text>" + spoken + "</asr_text>") == spoken
    assert normalize_asr_output(normalize_asr_output(spoken)) == spoken


def _two_segments(h):
    app = h["app"]
    h["recognizer"].supports_prefetch = True
    h["recorder"].is_continuous = True
    audio = np.full(4800, 0.1, np.float32)
    app._on_segment_ready(audio)
    app._on_segment_ready(audio.copy())
    app._on_final_result("第一句")
    app._pump_segment_queue()
    return app, h["recognizer"].prefetch_final.call_args.kwargs


def _finish_first_output(h):
    h["app"]._on_polish_complete("第一句")
    h["paster"].paste_async.call_args.args[1]("sent")
    h["app"]._pump_segment_queue()


@pytest.mark.parametrize("arrival", ["during-asr", "during-polish"])
def test_event_loop_starts_prefetch_before_polish_completes(arrival):
    from PyQt6.QtCore import QEventLoop, QTimer

    with app_harness(LLM) as h:
        app = h["app"]
        h["recognizer"].supports_prefetch = True
        h["recorder"].is_continuous = True
        audio = np.full(4800, 0.1, np.float32)
        loop = QEventLoop()
        h["recognizer"].prefetch_final.side_effect = lambda *_args, **_kwargs: loop.quit()
        app._on_segment_ready(audio)
        if arrival == "during-asr":
            app._on_segment_ready(audio.copy())
        app._on_final_result("第一句")
        if arrival == "during-polish":
            app._on_segment_ready(audio.copy())
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        timeout.start(1000)
        loop.exec()
        timeout.stop()
        h["recognizer"].prefetch_final.assert_called_once()
        h["paster"].paste_async.assert_not_called()
        assert app._record_for_output().raw_text == "第一句"
        app._clear_queued_audio()


def test_prefetch_finishes_during_polish_without_changing_current_output():
    with app_harness(LLM) as h, patch("sayink.app.QTimer.singleShot"):
        app, callbacks = _two_segments(h)
        session = app._record_for_output().session_id
        callbacks["on_text"]("第二句")
        assert app._record_for_output().raw_text == "第一句"
        assert app.output_pipeline.raw_text == "第一句"
        assert len(app._segment_queue) == 1
        h["paster"].paste_async.assert_not_called()
        _finish_first_output(h)
        assert h["recognizer"].transcribe_final.call_count == 1
        assert h["polisher"].polish.call_args.args[0] == "第二句"
        app._on_polish_error("offline")
        h["paster"].paste_async.call_args.args[1]("sent")
        records = [c.args[0] for c in h["history"].enqueue.call_args_list]
        assert [r.raw_text for r in records] == ["第一句", "第二句"]
        assert [r.seq for r in records] == [0, 1]
        assert {r.session_id for r in records} == {session}
        assert [c.args[0] for c in h["paster"].paste_async.call_args_list] == ["第一句", "第二句"]


def test_output_finishing_first_waits_for_prefetch_and_keeps_one_decode():
    with app_harness(LLM) as h, patch("sayink.app.QTimer.singleShot"):
        app, callbacks = _two_segments(h)
        _finish_first_output(h)
        assert app._pipeline_busy()
        assert len(app._segment_queue) == 1
        assert h["recognizer"].transcribe_final.call_count == 1
        callbacks["on_text"]("第二句")
        app._pump_segment_queue()
        assert h["polisher"].polish.call_args.args[0] == "第二句"
        assert h["recognizer"].transcribe_final.call_count == 1


def test_failed_prefetch_retries_its_original_audio_once_in_normal_path():
    with app_harness(LLM) as h, patch("sayink.app.QTimer.singleShot"):
        app, callbacks = _two_segments(h)
        original = app._segment_queue[0].audio
        callbacks["on_error"]("decode failed")
        app._pump_segment_queue()
        assert h["recognizer"].prefetch_final.call_count == 1
        assert app._segment_queue[0].audio is original
        _finish_first_output(h)
        assert h["recognizer"].transcribe_final.call_count == 2
        assert h["recognizer"].transcribe_final.call_args.args[0] is original


def test_cancelled_prefetch_cannot_restore_discarded_queue():
    with app_harness(LLM) as h, patch("sayink.app.QTimer.singleShot"):
        app, callbacks = _two_segments(h)
        app._clear_queued_audio()
        h["recognizer"].cancel_current.assert_called_once()
        callbacks["on_text"]("已取消")
        assert app._prefetch_segment is None
        assert app._segment_queue == []
        assert app._record_for_output().raw_text == "第一句"


def test_prefetched_old_session_keeps_its_identity_after_restart():
    with app_harness(LLM) as h, patch("sayink.app.QTimer.singleShot"):
        app, callbacks = _two_segments(h)
        old_id = app._segment_queue[0].context.session_id
        app._current_session_id, app._current_seq = "new-session", 0
        h["recorder"].is_continuous = False
        callbacks["on_text"]("旧场尾句")
        _finish_first_output(h)
        assert app._record_for_output().session_id == old_id
        assert app._current_session_id == "new-session" and app._current_seq == 0
        assert h["polisher"].polish.call_args.args[0] == "旧场尾句"


def test_prefetched_meeting_turns_drain_in_order_with_original_timestamps():
    from tests.test_app_meeting_turns import batch, make_context
    from tests.test_app_meeting_wiring import _start

    with app_harness({**LLM, "meeting.polish_segments": True}) as h, patch("sayink.app.QTimer.singleShot"):
        app = h["app"]
        h["recognizer"].supports_prefetch = True
        meeting_id = _start(app, h)
        audio = np.full(48000, 0.1, np.float32)
        app._begin_transcription(audio, context=make_context(app, 10_000))
        app._on_speaker_turn_result(batch()[:1])
        context = make_context(app, 20_000)
        app._enqueue_audio(audio, "mic", context=context)
        app._pump_segment_queue()
        callbacks = h["recognizer"].prefetch_final.call_args.kwargs
        assert callbacks["turn_analyzer"] is not None
        callbacks["on_turns"](batch())
        app._end_meeting()
        for _ in range(4):
            app._on_polish_error("offline")
            app._pump_segment_queue()
        h["paster"].paste_async.assert_not_called()
        records = [c.args[0] for c in h["history"].enqueue.call_args_list]
        assert [r.raw_text for r in records] == ["甲说方案可行", "甲说方案可行", "乙说预算不足", "甲继续说明"]
        assert [r.seq for r in records] == [0, 1, 2, 3]
        assert [r.captured_at for r in records] == [10_000, 20_000, 21_000, 22_000]
        assert all(r.session_id == meeting_id for r in records)
        assert h["recognizer"].transcribe_final.call_count == 1


def test_output_watchdog_keeps_prefetch_while_falling_back_to_original():
    with app_harness(LLM) as h, patch("sayink.app.QTimer.singleShot"):
        app, callbacks = _two_segments(h)
        app.output_pipeline.release_stuck_output(app.output_pipeline.token)
        assert h["paster"].paste_async.call_args.args[0] == "第一句"
        callbacks["on_text"]("第二句")
        h["paster"].paste_async.call_args.args[1]("sent")
        app._pump_segment_queue()
        assert h["polisher"].polish.call_args.args[0] == "第二句"


@pytest.mark.parametrize("mode", ["hotkey", "continuous"])
def test_history_keeps_original_before_glossary_replacement(mode):
    glossary = [{"term": "五证", "variants": ["五中"]}, {"term": "GitHub"}]
    with app_harness({"audio.trigger_mode": mode, "stt.glossary": glossary}) as h:
        app = h["app"]
        app._begin_transcription(np.full(4800, 0.1, np.float32))
        app._on_final_result("五中资料放在GITHUB")
        h["paster"].paste_async.call_args.args[1]("sent")
        record = h["history"].enqueue.call_args.args[0]
        assert record.raw_text == "五中资料放在GITHUB"
        assert record.polished_text == "五证资料放在GitHub"


def test_native_prefetch_routes_only_to_cache_and_ignores_cancelled_results(monkeypatch):
    monkeypatch.setattr(TranscribeWorker, "start", lambda self: self.run())
    rec = SpeechRecognizer()
    rec._recognizer, rec._is_ready = _FakeRecognizer("<asr_text>保留原文</asr_text>"), True
    normal, prepared, errors = [], [], []
    rec.final_result.connect(normal.append)
    rec.prefetch_final(np.ones(RATE, np.float32), on_text=prepared.append,
                       on_turns=prepared.append, on_error=errors.append)
    assert normal == [] and prepared == ["保留原文"] and errors == []
    rec.cancel_current()
    rec._current_worker.result_ready.emit("late")
    assert prepared == ["保留原文"]
