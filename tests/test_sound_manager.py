import io
import sys
import threading
import types
import wave

import numpy as np
import pytest

import sayink.audio_devices as audio_devices  # imported before any test fakes sounddevice
from sayink.sound_manager import SoundManager


def _fake_winsound(play_sound):
    return types.SimpleNamespace(
        SND_MEMORY=0x0004, SND_NODEFAULT=0x0002, SND_ASYNC=0x0001, PlaySound=play_sound
    )


def _wait_idle():
    """Block until every cue already queued on the shared "sound" worker has run."""
    SoundManager._ensure_executor().submit(lambda: None).result(timeout=2.0)


class TestSoundManagerConstants:
    def test_sample_rate(self):
        assert SoundManager.SAMPLE_RATE == 44100


class TestSoundManagerInit:
    def test_init_enabled(self):
        manager = SoundManager()
        assert manager._enabled is True

    def test_init_disabled(self):
        manager = SoundManager(enabled=False)
        assert manager._enabled is False

    def test_init_with_default(self):
        manager = SoundManager(True)
        assert manager._enabled is True


class TestSoundManagerEnabled:
    def test_enabled_property(self):
        manager = SoundManager()
        assert manager.enabled is True

    def test_enabled_setter(self):
        manager = SoundManager()
        manager.enabled = False
        assert manager._enabled is False
        manager.enabled = True
        assert manager._enabled is True


class TestSoundManagerGenerateTone:
    def test_generate_tone_returns_array(self):
        manager = SoundManager()
        tone = manager._generate_tone(440, 0.1)
        assert isinstance(tone, np.ndarray)

    def test_generate_tone_correct_length(self):
        manager = SoundManager()
        duration = 0.1
        expected_samples = int(SoundManager.SAMPLE_RATE * duration)
        tone = manager._generate_tone(440, duration)
        assert len(tone) == expected_samples

    def test_generate_tone_dtype(self):
        manager = SoundManager()
        tone = manager._generate_tone(440, 0.1)
        assert tone.dtype == np.float32

    def test_generate_tone_has_envelope(self):
        manager = SoundManager()
        tone = manager._generate_tone(440, 0.1, volume=0.5)
        assert tone.max() <= 0.5
        assert tone.min() >= -0.5

    def test_generate_tone_different_frequencies(self):
        manager = SoundManager()
        tone_440 = manager._generate_tone(440, 0.1)
        tone_880 = manager._generate_tone(880, 0.1)
        assert len(tone_440) == len(tone_880)

    def test_generate_tone_volume_parameter(self):
        manager = SoundManager()
        tone_low = manager._generate_tone(440, 0.1, volume=0.1)
        tone_high = manager._generate_tone(440, 0.1, volume=0.9)
        assert tone_high.max() > tone_low.max()


class TestSoundManagerPlayMethods:
    def test_play_start_exists(self):
        manager = SoundManager()
        assert hasattr(manager, "play_start")
        assert callable(manager.play_start)

    def test_play_stop_exists(self):
        manager = SoundManager()
        assert hasattr(manager, "play_stop")
        assert callable(manager.play_stop)

    def test_play_error_exists(self):
        manager = SoundManager()
        assert hasattr(manager, "play_error")
        assert callable(manager.play_error)


class TestSoundManagerDisabled:
    def test_play_start_when_disabled(self, monkeypatch):
        manager = SoundManager(enabled=False)
        called = []
        monkeypatch.setattr(manager, "_play_async", called.append)
        manager.play_start()
        assert called == []

    def test_play_stop_when_disabled(self, monkeypatch):
        manager = SoundManager(enabled=False)
        called = []
        monkeypatch.setattr(manager, "_play_async", called.append)
        manager.play_stop()
        assert called == []

    def test_play_error_when_disabled(self, monkeypatch):
        manager = SoundManager(enabled=False)
        called = []
        monkeypatch.setattr(manager, "_play_async", called.append)
        manager.play_error()
        assert called == []


class TestSoundManagerPlayAsync:
    def test_play_async_exists(self):
        manager = SoundManager()
        assert hasattr(manager, "_play_async")
        assert callable(manager._play_async)

    def test_play_async_accepts_array(self, monkeypatch):
        import threading
        import types

        played = []
        played_event = threading.Event()

        def _fake_play(audio, samplerate=None, **kwargs):
            played.append((audio, samplerate, kwargs))
            played_event.set()

        fake_sd = types.SimpleNamespace(play=_fake_play, wait=lambda: None)
        monkeypatch.setitem(__import__("sys").modules, "winsound", None)
        monkeypatch.setitem(__import__("sys").modules, "sounddevice", fake_sd)
        monkeypatch.setattr("sayink.sound_manager.sd", fake_sd, raising=False)

        manager = SoundManager()
        tone = manager._generate_tone(440, 0.1)
        manager._play_async(tone)
        assert played_event.wait(timeout=2.0)
        assert len(played) == 1
        assert np.array_equal(played[0][0], tone)
        assert played[0][1] == SoundManager.SAMPLE_RATE
        assert played[0][2].get("blocking") is True


class TestSoundManagerWindowsBackend:
    """Windows cues go through winsound (16-bit PCM WAV), outside PortAudio."""

    @pytest.fixture(autouse=True)
    def _isolated(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(audio_devices, "_active_portaudio_streams", 0)

        def _unexpected_sd_play(*_a, **_k):
            raise AssertionError("sounddevice must not be used when winsound works")

        self.sd_play = _unexpected_sd_play
        monkeypatch.setitem(
            sys.modules, "sounddevice", types.SimpleNamespace(play=lambda *a, **k: self.sd_play(*a, **k))
        )

    def test_cues_play_as_cached_16bit_pcm_wav_synchronously(self, monkeypatch):
        calls = []
        monkeypatch.setitem(
            sys.modules, "winsound", _fake_winsound(lambda data, flags: calls.append((data, flags)))
        )
        manager = SoundManager()
        manager.play_start()
        manager.play_start()
        manager.play_error()
        _wait_idle()

        assert len(calls) == 3
        for _data, flags in calls:
            assert flags == 0x0004 | 0x0002  # SND_MEMORY | SND_NODEFAULT, never SND_ASYNC
        assert calls[0][0] is calls[1][0]  # converted once per cue, then cached
        with wave.open(io.BytesIO(calls[0][0]), "rb") as wav:
            assert wav.getnchannels() == 1
            assert wav.getsampwidth() == 2
            assert wav.getframerate() == SoundManager.SAMPLE_RATE
            assert wav.getnframes() == len(manager._get_cue("start"))
        assert calls[2][0] != calls[0][0]

    def test_winsound_failure_falls_back_to_sounddevice_and_pins_portaudio(self, monkeypatch):
        def _no_device(_data, _flags):
            raise RuntimeError("Failed to play sound")

        monkeypatch.setitem(sys.modules, "winsound", _fake_winsound(_no_device))
        seen = []

        def _sd_play(audio, samplerate, blocking=False):
            # A device refresh racing the cue must not tear PortAudio down.
            refreshed = audio_devices.refresh_audio_devices()
            seen.append((len(audio), samplerate, blocking, audio_devices._active_portaudio_streams, refreshed))

        self.sd_play = _sd_play
        manager = SoundManager()
        manager.play_stop()
        _wait_idle()

        assert seen == [(len(manager._get_cue("stop")), SoundManager.SAMPLE_RATE, True, 1, False)]
        assert audio_devices._active_portaudio_streams == 0

    def test_missing_winsound_uses_sounddevice_and_releases_counter_on_error(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "winsound", None)
        attempted = threading.Event()

        def _sd_play(*_a, **_k):
            attempted.set()
            raise OSError("Invalid sample rate [PaErrorCode -9997]")

        self.sd_play = _sd_play
        manager = SoundManager()
        manager.play_error()
        _wait_idle()

        assert attempted.is_set()
        assert audio_devices._active_portaudio_streams == 0


class TestSoundManagerThreadPool:
    def test_executor_exists(self):
        assert hasattr(SoundManager, "_executor")
        from concurrent.futures import ThreadPoolExecutor
        assert isinstance(SoundManager._executor, ThreadPoolExecutor)


class TestToneGeneration:
    def test_silence_tone(self):
        manager = SoundManager()
        tone = manager._generate_tone(0, 0.1)
        assert isinstance(tone, np.ndarray)

    def test_high_frequency_tone(self):
        manager = SoundManager()
        tone = manager._generate_tone(20000, 0.1)
        assert isinstance(tone, np.ndarray)

    def test_long_duration_tone(self):
        manager = SoundManager()
        tone = manager._generate_tone(440, 1.0)
        expected_samples = int(SoundManager.SAMPLE_RATE * 1.0)
        assert len(tone) == expected_samples

    def test_short_duration_tone(self):
        manager = SoundManager()
        tone = manager._generate_tone(440, 0.01)
        expected_samples = int(SoundManager.SAMPLE_RATE * 0.01)
        assert len(tone) == expected_samples
