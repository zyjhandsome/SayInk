"""Shared speech segmentation for hold-to-talk, continuous listening and meetings.

The segmenter decides *where* an utterance starts and ends from a per-block
"is this speech?" verdict. All modes can use :class:`SileroGate`; the adaptive
RMS :class:`EnergyGate` remains the fallback when its model is unavailable.
Pause durations are mode-specific while the detection algorithm is shared.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Callable

import numpy as np

from sayink.audio_utils import MAX_SEGMENT_SEC, TARGET_SAMPLE_RATE, rms_volume
from sayink.speaker_session import dominant_route

log = logging.getLogger("SayInk")

SPEECH_RMS_THRESHOLD = 0.002
SILENCE_HOLD_SEC = 1.2
MIN_SPEECH_SEC = 0.25
# The first syllable starts below the gate (soft consonant, breath), so the
# quiet audio just before the gate opened is kept and prepended.
PRE_ROLL_SEC = 0.3
# A clip with less voiced audio than this ("嗯", "一个") gives the ASR model no
# context to pick homophones or even the language; wait longer for the talker
# to go on so it can join the next words instead of being recognized alone.
SHORT_SPEECH_SEC = 0.8
SHORT_SILENCE_HOLD_SEC = 1.8
# Silence after the last word adds nothing to recognize and invites the model
# to hallucinate; at most this much of it stays on the segment.
TRAILING_SILENCE_KEEP_SEC = 0.5
# Once open, the gate closes only below this fraction of the opening level
# (but still above the noise floor), so the soft end of a word or a quiet
# syllable mid-sentence is not taken for a pause.
HOLD_GATE_RATIO = 0.5
HOLD_GATE_FLOOR_RATIO = 1.5
# Stay inside the Fun-ASR-Nano / Qwen3-ASR context window so a long
# monologue emits a slice while the user is still talking (shared with the
# speaker detectors, see audio_utils.MAX_SEGMENT_SEC).
MAX_SPEECH_SEC = MAX_SEGMENT_SEC
# A fixed RMS gate never sees silence once the room / mic noise floor sits
# above it, so a steady hiss turns into back-to-back MAX_SPEECH_SEC slices.
# Track the quietest recent block instead and lift the gate above it.
NOISE_FLOOR_WINDOW_SEC = 8.0
NOISE_FLOOR_RATIO = 3.0
# Never lift the gate past this, or quiet speech (a soft talker, a far mic,
# RMS around 0.01–0.02) would be treated as silence.
ADAPTIVE_THRESHOLD_CAP = 0.01
# ...except that the gate never sits below the noise itself: with a floor
# above the cap (fan, café, music under a meeting) every block counted as
# speech, pauses vanished, and 15 s slices cut words in half.
NOISE_FLOOR_MIN_RATIO = 1.5
# Only once this much audio was measured: before that the quietest block may
# be the talker's own voice (first words right after start), not the room.
NOISE_FLOOR_TRUST_SEC = 3.0
# A transient (key click, cough) is loud for one block only; speech keeps the
# gate open for at least this long before a segment is worth transcribing.
MIN_LOUD_SEC = 0.2
# When an utterance runs into MAX_SPEECH_SEC the cut lands on the quietest
# block inside this window before the limit (a breath or syllable gap) rather
# than exactly at the limit, so words are not sliced in half.
CUT_SEARCH_SEC = 3.0
# The quietest block only counts as a gap when its RMS is below this fraction
# of the window's median; otherwise the cut stays at the limit.
QUIET_CUT_RATIO = 0.6
# When MAX_SPEECH_SEC forces a cut and no quiet breath gap was found, carry a
# short trailing audio overlap into the next speech buffer so non-CTC models
# (Fun-ASR-Nano, Qwen3-ASR, SenseVoice) do not slice words mid-syllable.
FORCED_CUT_OVERLAP_SEC = 0.24

VAD_ENERGY = "energy"
VAD_SILERO = "silero"
# Silero's exported model takes exactly 512 samples (32 ms) at 16 kHz.
SILERO_WINDOW = 512
# Silero's default 0.5 drops quiet or distant talkers wholesale: on real
# far-field meetings 9–14 % of labelled speech never left the segmenter,
# concentrated on the softest speakers. 0.3 halved that; 0.25 halves it
# again (8.3 % → 5 % / 5.8 % → 3 % of labelled speech on two AISHELL-4
# meetings) for about half a minute more non-speech per 40 minutes, and the
# recovered sentences are long enough to embed, so the end-of-meeting DER
# drops too (32.0 % → 27.4 %, 7.7 % → 5.9 %). 0.2 keeps opening on room noise
# instead: more false alarms, one extra speaker, no DER gain. The RMS floor
# still has to agree, so digital silence never opens the gate.
SILERO_THRESHOLD = 0.25
# A meeting pause is longer than a dictation pause: speakers think, look at
# slides, wait for someone else. Holding longer keeps a sentence together.
MEETING_SILENCE_HOLD_SEC = 1.5
# A talker who goes on for a long time: cut at a breath, not mid-word, but
# well inside the ASR context window.
MEETING_MAX_SPEECH_SEC = MAX_SEGMENT_SEC
# Real-time ambient noise-floor zones for dynamic quiet-speech boost (Silero):
# <= 0.0008 (~-62 dBFS): quiet room, ramp detection gain toward 4x and relax
# neural RMS floor toward 0.1x when voice is soft;
# 0.0008..0.0018: smooth cosine falloff + asymmetric EMA;
# >= 0.0018 (~-55 dBFS): busy/fan floor, stay at 1.0x gain & standard floor.
QUIET_FLOOR_LOW = 0.0008
QUIET_FLOOR_HIGH = 0.0018
QUIET_VOICE_SOFT_RMS = 0.008
QUIET_VOICE_LOUD_RMS = 0.025
QUIET_BOOST_MAX_GAIN = 4.0
QUIET_BOOST_MIN_FLOOR_SCALE = 0.1
QUIET_FLOOR_WINDOW_SEC = 2.5
QUIET_TRUST_SEC = 0.6
QUIET_ACTIVE_LEVEL = 0.15
QUIET_SPEECH_MEMORY_HALF_LIFE_SEC = 15.0
_DIGITAL_ZERO_RMS = 1e-5


def _cosine_falloff(value: float, low: float, high: float) -> float:
    if value <= low:
        return 1.0
    if value >= high or high <= low:
        return 0.0
    t = (value - low) / (high - low)
    return 0.5 * (1.0 + math.cos(math.pi * t))


class SegmentedAudio(np.ndarray):
    """Emitted mono segment carrying real-time acoustic metadata for ASR."""

    noise_floor: float | None
    quiet_level: float
    overlap_samples: int
    lane_energy: tuple[tuple[int, float, float], ...] | None

    def __array_finalize__(self, obj) -> None:
        if obj is None:
            return
        self.noise_floor = getattr(obj, "noise_floor", None)
        self.quiet_level = getattr(obj, "quiet_level", 0.0)
        self.overlap_samples = int(getattr(obj, "overlap_samples", 0) or 0)
        self.lane_energy = (
            getattr(obj, "lane_energy", None)
            if getattr(obj, "shape", None) == self.shape
            else None
        )


def attach_segment_acoustics(
    audio: np.ndarray,
    *,
    noise_floor: float | None = None,
    quiet_level: float = 0.0,
    overlap_samples: int | None = None,
    lane_energy: tuple[tuple[int, float, float], ...] | None = None,
) -> np.ndarray:
    prev_overlap = int(getattr(audio, "overlap_samples", 0) or 0)
    prev_lane_energy = getattr(audio, "lane_energy", None)
    view = audio.view(SegmentedAudio) if type(audio) is np.ndarray else audio
    try:
        view.noise_floor = None if noise_floor is None else float(noise_floor)
        view.quiet_level = float(quiet_level)
        view.overlap_samples = prev_overlap if overlap_samples is None else max(0, int(overlap_samples))
        view.lane_energy = prev_lane_energy if lane_energy is None else tuple(lane_energy)
    except AttributeError:
        pass
    return view


def slice_dominant_route(
    audio: np.ndarray,
    start: int,
    stop: int,
    *,
    ratio: float = 3.0,
) -> str:
    """Return dominant capture route (``"mic"`` / ``"system"`` / ``""``) over ``[start, stop]``."""
    lane_energy = getattr(audio, "lane_energy", None)
    if not lane_energy:
        return ""
    total_size = int(np.asarray(audio).size)
    begin = max(0, int(start))
    end = min(total_size, int(stop))
    if end <= begin:
        return ""
    mic = 0.0
    system = 0.0
    cursor = 0
    for entry in lane_energy:
        if len(entry) < 3:
            continue
        count = int(entry[0])
        if count <= 0:
            continue
        block_start = cursor
        block_stop = cursor + count
        cursor = block_stop
        if block_stop <= begin:
            continue
        if block_start >= end:
            break
        overlap = min(block_stop, end) - max(block_start, begin)
        if overlap <= 0:
            continue
        if overlap == count:
            mic += float(entry[1])
            system += float(entry[2])
        else:
            fraction = overlap / count
            mic += float(entry[1]) * fraction
            system += float(entry[2]) * fraction
    return dominant_route(mic, system, ratio=ratio)


class SpeechGate:
    """Per-block speech verdict used by :class:`SpeechSegmenter`."""

    name = "gate"
    fallback_reason = ""

    def is_speech(self, block: np.ndarray, rms: float, *, in_speech: bool) -> bool:
        raise NotImplementedError

    def reset(self) -> None:
        """Forget state between utterances (Silero keeps an LSTM state)."""


class EnergyGate(SpeechGate):
    """The adaptive RMS gate: speech is anything louder than the room."""

    name = VAD_ENERGY

    def __init__(self, segmenter: "SpeechSegmenter"):
        self._segmenter = segmenter

    def is_speech(self, block: np.ndarray, rms: float, *, in_speech: bool) -> bool:
        seg = self._segmenter
        gate = seg.hold_threshold if in_speech else seg.effective_threshold
        return rms >= gate


class SileroGate(SpeechGate):
    """Silero VAD (via sherpa-onnx ``VadModel``) with the energy gate as a floor.

    Each block is scored in 512-sample windows; any speech window makes the
    block speech. A static RMS floor still has to agree that *something* is
    there (``rms >= min(hold threshold, speech threshold)`` — the fixed
    0.002 / 0.0006, not the adaptive room floor), so Silero cannot open on
    digital silence; the segmenter's noise-floor tracking keeps running
    underneath for the energy fallback.
    """

    name = VAD_SILERO

    def __init__(self, model_path: str | Path, *, threshold: float = SILERO_THRESHOLD,
                 num_threads: int = 1):
        import sherpa_onnx

        silero = sherpa_onnx.SileroVadModelConfig(
            model=str(model_path),
            threshold=float(threshold),
            window_size=SILERO_WINDOW,
        )
        config = sherpa_onnx.VadModelConfig()
        config.silero_vad = silero
        config.sample_rate = TARGET_SAMPLE_RATE
        config.num_threads = int(num_threads)
        self._model = sherpa_onnx.VadModel.create(config)
        if self._model is None:
            raise RuntimeError("Silero VAD 模型未能载入")
        # A property in older sherpa-onnx builds, a method in 1.13.x.
        window = getattr(self._model, "window_size", SILERO_WINDOW)
        if callable(window):
            window = window()
        self._window = int(window or SILERO_WINDOW)
        self._carry = np.zeros(0, dtype=np.float32)
        self._last_verdict = False
        self.input_gain = 1.0
        self._prev_gain = 1.0

    def is_speech(self, block: np.ndarray, rms: float, *, in_speech: bool) -> bool:
        source = np.asarray(block, dtype=np.float32).reshape(-1)
        raw_samples = np.concatenate([self._carry, source]) if self._carry.size else source
        scored_end = (raw_samples.size // self._window) * self._window
        if scored_end == 0:
            # Block shorter than one window (a drained remainder): keep unscaled
            # carry and the previous verdict so a trailing word is not cut off.
            self._carry = raw_samples.copy()
            return self._last_verdict
        raw_chunk = raw_samples[:scored_end]
        gain_cfg = float(self.input_gain)
        if abs(gain_cfg - 1.0) <= 1e-3 and abs(self._prev_gain - 1.0) <= 1e-3:
            target_gain = 1.0
            samples = raw_chunk
        else:
            peak = float(np.max(np.abs(raw_chunk), initial=0.0))
            target_gain = min(gain_cfg, max(1.0, 0.9 / max(peak, 1e-8)))
            if abs(target_gain - self._prev_gain) > 1e-3:
                ramp = np.linspace(self._prev_gain, target_gain, scored_end, dtype=np.float32)
                samples = np.clip(raw_chunk * ramp, -1.0, 1.0)
            elif target_gain != 1.0:
                samples = np.clip(raw_chunk * np.float32(target_gain), -1.0, 1.0)
            else:
                samples = raw_chunk
        self._prev_gain = float(target_gain)
        self._carry = raw_samples[scored_end:].copy()

        verdict = False
        offset = 0
        while offset + self._window <= samples.size:
            window = samples[offset:offset + self._window]
            if self._model.is_speech(window):
                verdict = True
            offset += self._window
        self._last_verdict = verdict
        return verdict

    def reset(self) -> None:
        self._model.reset()
        self._carry = np.zeros(0, dtype=np.float32)
        self._last_verdict = False
        self._prev_gain = 1.0


def make_speech_gate(kind: str, segmenter: "SpeechSegmenter", *, model_path: str | Path | None = None) -> SpeechGate:
    """Build the requested gate; falls back to energy when Silero is unavailable."""
    if kind == VAD_SILERO and model_path:
        try:
            gate = SileroGate(model_path)
            log.info("公共 VAD: Silero (%s)", model_path)
            return gate
        except Exception as exc:  # sherpa_onnx missing, model file bad, …
            log.warning("Silero VAD 不可用，改用能量门限: %s", exc)
            gate = EnergyGate(segmenter)
            gate.fallback_reason = str(exc)
            return gate
    return EnergyGate(segmenter)


def make_meeting_segmenter(
    *,
    speech_threshold: float = SPEECH_RMS_THRESHOLD,
    vad: str = VAD_ENERGY,
    model_path: str | Path | None = None,
    gate_factory: Callable[["SpeechSegmenter"], SpeechGate] | None = None,
    quiet_boost: bool | None = None,
    forced_cut_overlap_sec: float = FORCED_CUT_OVERLAP_SEC,
) -> "SpeechSegmenter":
    """The meeting-profile segmenter exactly as the recorder runs it.

    One constructor for the app, ``tools/asr_bench.py`` and
    ``tools/meeting_timeline_bench.py``: the pause length, the cut length and
    the gate choice (with its energy fallback) can no longer drift apart
    between what users hear and what the benches measure. The recorder passes
    ``gate_factory`` so its cached Silero session is reused instead of loaded
    again on the UI thread.
    """
    segmenter = SpeechSegmenter(
        speech_threshold=speech_threshold,
        silence_hold_sec=MEETING_SILENCE_HOLD_SEC,
        max_speech_sec=MEETING_MAX_SPEECH_SEC,
        quiet_boost=quiet_boost,
        forced_cut_overlap_sec=forced_cut_overlap_sec,
    )
    if gate_factory is not None:
        segmenter.set_gate(gate_factory(segmenter))
    else:
        segmenter.set_gate(make_speech_gate(vad, segmenter, model_path=model_path))
    return segmenter


class SpeechSegmenter:
    """Accumulates 16 kHz mono audio; returns a segment when speech ends."""

    def __init__(
        self,
        sample_rate: int = TARGET_SAMPLE_RATE,
        speech_threshold: float = SPEECH_RMS_THRESHOLD,
        silence_hold_sec: float = SILENCE_HOLD_SEC,
        min_speech_sec: float = MIN_SPEECH_SEC,
        max_speech_sec: float = MAX_SPEECH_SEC,
        *,
        adaptive: bool = True,
        min_loud_sec: float = MIN_LOUD_SEC,
        pre_roll_sec: float = PRE_ROLL_SEC,
        short_speech_sec: float = SHORT_SPEECH_SEC,
        short_silence_hold_sec: float = SHORT_SILENCE_HOLD_SEC,
        trailing_silence_keep_sec: float = TRAILING_SILENCE_KEEP_SEC,
        forced_cut_overlap_sec: float = FORCED_CUT_OVERLAP_SEC,
        gate: SpeechGate | None = None,
        quiet_boost: bool | None = None,
    ):
        self._rate = sample_rate
        self._gate: SpeechGate = gate if gate is not None else EnergyGate(self)
        self._quiet_boost: bool | None = None if quiet_boost is None else bool(quiet_boost)
        self._speech_threshold = speech_threshold
        self._silence_hold_samples = int(sample_rate * silence_hold_sec)
        self._pre_roll_samples = int(sample_rate * max(0.0, pre_roll_sec))
        self._short_speech_samples = int(sample_rate * max(0.0, short_speech_sec))
        self._short_hold_samples = max(
            self._silence_hold_samples, int(sample_rate * short_silence_hold_sec)
        )
        self._trailing_keep_samples = int(sample_rate * max(0.0, trailing_silence_keep_sec))
        self._forced_overlap_samples = int(sample_rate * max(0.0, forced_cut_overlap_sec))
        self._min_samples = int(sample_rate * min_speech_sec)
        self._max_samples = int(sample_rate * max_speech_sec)
        self._adaptive = adaptive
        self._min_loud_samples = int(sample_rate * min(min_loud_sec, min_speech_sec))
        self._cut_search_samples = int(sample_rate * min(CUT_SEARCH_SEC, max_speech_sec / 2))
        self._floor_window_samples = int(sample_rate * NOISE_FLOOR_WINDOW_SEC)
        self._floor_trust_samples = int(sample_rate * NOISE_FLOOR_TRUST_SEC)
        self._floor_blocks: list[tuple[int, float]] = []
        self._floor_total = 0
        self._quiet_window_samples = int(sample_rate * QUIET_FLOOR_WINDOW_SEC)
        self._quiet_trust_samples = int(sample_rate * QUIET_TRUST_SEC)
        self._nonzero_blocks: list[tuple[int, float]] = []
        self._nonzero_total = 0
        self._ambient_ema: float | None = None
        self._speech_rms_ema: float | None = None
        self._quiet_level: float = (
            1.0 if (self._quiet_boost is True and not isinstance(self._gate, EnergyGate)) else 0.0
        )
        self._sync_gate_gain()
        self.reset()

    @property
    def speech_threshold(self) -> float:
        """Configured base gate (system loopback uses a lower one)."""
        return self._speech_threshold

    @property
    def forced_cut_overlap_sec(self) -> float:
        return self._forced_overlap_samples / self._rate if self._rate > 0 else 0.0

    @forced_cut_overlap_sec.setter
    def forced_cut_overlap_sec(self, value: float) -> None:
        self._forced_overlap_samples = int(self._rate * max(0.0, float(value)))

    @property
    def gate(self) -> SpeechGate:
        return self._gate

    def set_gate(self, gate: SpeechGate | None) -> None:
        self._gate = gate if gate is not None else EnergyGate(self)
        self._gate.reset()
        if isinstance(self._gate, EnergyGate) or self._quiet_boost is False:
            self._quiet_level = 0.0
        elif self._quiet_boost is True:
            self._quiet_level = 1.0
        self._sync_gate_gain()

    @property
    def gate_name(self) -> str:
        return self._gate.name

    @property
    def quiet_boost(self) -> bool | None:
        """Tri-state quiet boost mode: ``None`` = dynamic closed-loop, ``bool`` = forced."""
        return self._quiet_boost

    @quiet_boost.setter
    def quiet_boost(self, value: bool | None) -> None:
        self._quiet_boost = None if value is None else bool(value)
        if isinstance(self._gate, EnergyGate) or self._quiet_boost is False:
            self._quiet_level = 0.0
        elif self._quiet_boost is True:
            self._quiet_level = 1.0
        self._sync_gate_gain()

    @property
    def quiet_speech(self) -> bool:
        """Whether neural quiet-speech boost is currently active."""
        if isinstance(self._gate, EnergyGate):
            return False
        if self._quiet_boost is True:
            return True
        if self._quiet_boost is False or not self._adaptive:
            return False
        return self._quiet_level >= QUIET_ACTIVE_LEVEL

    @quiet_speech.setter
    def quiet_speech(self, value: bool | None) -> None:
        self.quiet_boost = value

    @property
    def quiet_level(self) -> float:
        """Current smoothed quiet-boost factor in ``[0.0, 1.0]``."""
        if isinstance(self._gate, EnergyGate) or self._quiet_boost is False:
            return 0.0
        if self._quiet_boost is True:
            return 1.0
        if not self._adaptive:
            return 0.0
        return float(self._quiet_level)

    @property
    def dynamic_input_gain(self) -> float:
        return 1.0 + (QUIET_BOOST_MAX_GAIN - 1.0) * self.quiet_level

    @property
    def quiet_floor_scale(self) -> float:
        return 1.0 - (1.0 - QUIET_BOOST_MIN_FLOOR_SCALE) * self.quiet_level

    @property
    def ambient_noise_floor(self) -> float | None:
        """Real-time ambient noise estimate filtering out digital-zero padding."""
        candidates: list[float] = []
        if self._nonzero_blocks:
            candidates.append(float(np.percentile([r for _c, r in self._nonzero_blocks], 10)))
        if self._ambient_ema is not None:
            candidates.append(float(self._ambient_ema))
        return max(candidates) if candidates else None

    def _sync_gate_gain(self) -> None:
        gate = getattr(self, "_gate", None)
        if gate is not None and not isinstance(gate, EnergyGate) and hasattr(gate, "input_gain"):
            gate.input_gain = self.dynamic_input_gain

    def _update_quiet_state(self, block_size: int, rms: float, *, raw_loud: bool) -> None:
        if rms >= _DIGITAL_ZERO_RMS:
            self._nonzero_blocks.append((block_size, rms))
            self._nonzero_total += block_size
            while self._nonzero_total > self._quiet_window_samples and len(self._nonzero_blocks) > 1:
                count, _ = self._nonzero_blocks.pop(0)
                self._nonzero_total -= count
            if not raw_loud:
                if self._ambient_ema is None:
                    self._ambient_ema = rms
                else:
                    alpha_amb = 0.40 if rms > self._ambient_ema else 0.15
                    self._ambient_ema += alpha_amb * (rms - self._ambient_ema)
            else:
                if self._speech_rms_ema is None:
                    self._speech_rms_ema = rms
                else:
                    self._speech_rms_ema += 0.25 * (rms - self._speech_rms_ema)
        if not raw_loud and not self._in_speech and self._speech_rms_ema is not None:
            half_life_samples = max(1.0, self._rate * QUIET_SPEECH_MEMORY_HALF_LIFE_SEC)
            decay = 0.5 ** (max(0, int(block_size)) / half_life_samples)
            self._speech_rms_ema = max(rms, self._speech_rms_ema * decay)

        if isinstance(self._gate, EnergyGate) or self._quiet_boost is False:
            self._quiet_level = 0.0
            self._sync_gate_gain()
            return
        if self._quiet_boost is True:
            self._quiet_level = 1.0
            self._sync_gate_gain()
            return
        if not self._adaptive or self._nonzero_total < self._quiet_trust_samples:
            target = 0.0
        else:
            noise_est = self.ambient_noise_floor
            if noise_est is None:
                target = 0.0
            else:
                env_factor = _cosine_falloff(noise_est, QUIET_FLOOR_LOW, QUIET_FLOOR_HIGH)
                voice_rms = self._speech_rms_ema if self._speech_rms_ema is not None else 0.0
                voice_factor = _cosine_falloff(voice_rms, QUIET_VOICE_SOFT_RMS, QUIET_VOICE_LOUD_RMS)
                target = env_factor * voice_factor
        alpha = 0.40 if target < self._quiet_level else 0.25
        self._quiet_level += alpha * (target - self._quiet_level)
        if self._quiet_level < 1e-4:
            self._quiet_level = 0.0
        elif self._quiet_level > 0.999:
            self._quiet_level = 1.0
        self._sync_gate_gain()

    @property
    def effective_threshold(self) -> float:
        """Gate in use right now: the base gate lifted above the recent noise floor."""
        if not self._adaptive or not self._floor_blocks:
            return self._speech_threshold
        floor = self._noise_floor()
        lifted = min(floor * NOISE_FLOOR_RATIO, ADAPTIVE_THRESHOLD_CAP)
        if self._floor_total >= self._floor_trust_samples:
            lifted = max(lifted, floor * NOISE_FLOOR_MIN_RATIO)
        return max(self._speech_threshold, lifted)

    @property
    def hold_threshold(self) -> float:
        """Lower gate that keeps an utterance going once it has started."""
        opening = self.effective_threshold
        hold = opening * HOLD_GATE_RATIO
        if self._adaptive and self._floor_blocks:
            hold = max(hold, self._noise_floor() * HOLD_GATE_FLOOR_RATIO)
        return min(hold, opening)

    def _noise_floor(self) -> float:
        return min(rms for _count, rms in self._floor_blocks)

    def _track_noise_floor(self, block_size: int, rms: float) -> None:
        self._floor_blocks.append((block_size, rms))
        self._floor_total += block_size
        while self._floor_total > self._floor_window_samples and len(self._floor_blocks) > 1:
            count, _ = self._floor_blocks.pop(0)
            self._floor_total -= count

    def reset(self) -> None:
        """Start a new input timeline as well as clearing utterance state."""
        self._input_samples = 0
        self._reset_buffer()

    def _reset_buffer(self, *, reset_gate: bool = True) -> None:
        # The noise-floor window deliberately survives reset(): it describes
        # the room, not the utterance. On forced MAX_SPEECH_SEC cuts where speech
        # is still ongoing, preserve Silero's LSTM hidden state so soft voiceless
        # boundary consonants are not swallowed.
        gate = getattr(self, "_gate", None)
        if reset_gate and gate is not None and not isinstance(gate, EnergyGate):
            gate.reset()
        self._buffer: list[np.ndarray] = []
        # (sample count, mic energy, system energy, block RMS) per buffered block.
        self._energy: list[tuple[int, float, float, float]] = []
        self._total_samples = 0
        self._loud_samples = 0
        self._silence_run = 0
        self._in_speech = False
        self._continuation = False
        self._continuation_wait = 0
        self._last_route = ""
        self._last_bounds: tuple[int, int] | None = None
        self.last_forced = False
        # Quiet blocks heard before the gate opened, newest last.
        self._pre_roll: list[tuple[np.ndarray, float, float, float]] = []
        self._pre_roll_total = 0
        # How much of the buffer came from the pre-roll or forced-cut overlap (not new speech).
        self._lead_samples = 0
        self._overlap_samples = 0

    @property
    def last_route(self) -> str:
        """mic, system, or empty for the segment most recently emitted."""
        return self._last_route

    @property
    def last_bounds(self) -> tuple[int, int] | None:
        """Original input sample bounds of the last emitted segment.

        Silence, dropped noise and pre-roll retain their place in this clock.
        Only an explicit reset starts the input timeline over.
        """
        return self._last_bounds

    @property
    def in_speech(self) -> bool:
        """True while an utterance is being buffered (gate has opened)."""
        return self._in_speech

    @property
    def pending_start(self) -> int:
        """Earliest input sample that can still belong to a future segment."""
        return self._input_samples - (self._total_samples if self._in_speech else self._pre_roll_total)

    def feed(
        self,
        mono_block: np.ndarray,
        *,
        mic_energy: float = 0.0,
        system_energy: float = 0.0,
    ) -> np.ndarray | None:
        block = np.asarray(mono_block, dtype=np.float32).reshape(-1)
        if block.size == 0:
            return None

        self._input_samples += int(block.size)

        rms = rms_volume(block)
        self._track_noise_floor(int(block.size), float(rms))
        self._sync_gate_gain()
        raw_loud = self._gate.is_speech(block, float(rms), in_speech=self._in_speech)
        self._update_quiet_state(int(block.size), float(rms), raw_loud=bool(raw_loud))
        loud = raw_loud
        if loud and not isinstance(self._gate, EnergyGate):
            # A neural gate still needs *something* above the static RMS
            # floor (not the adaptive room floor, which would mute quiet
            # talkers Silero can hear); a hum scored as speech must not open
            # the gate on digital silence.
            floor = min(self.hold_threshold, self._speech_threshold)
            loud = rms >= max(_DIGITAL_ZERO_RMS, floor * self.quiet_floor_scale)
        if loud:
            if not self._in_speech:
                self._in_speech = True
                self._take_pre_roll()
            self._silence_run = 0
            self._remember_block(block, mic_energy, system_energy, float(rms))
            self._loud_samples += int(block.size)
            if self._total_samples >= self._max_samples:
                cut, quiet_cut = self._find_cut_point()
                return self._take_segment(limit=cut, quiet_cut=quiet_cut)
            return None

        if not self._in_speech:
            self._keep_pre_roll(block, mic_energy, system_energy, float(rms))
            self._continuation_wait += int(block.size)
            if self._continuation_wait >= self._silence_hold_samples:
                self._continuation = False
            return None

        self._remember_block(block, mic_energy, system_energy, float(rms))
        self._silence_run += block.size
        if self._total_samples >= self._max_samples:
            cut, quiet_cut = self._find_cut_point()
            return self._take_segment(limit=cut, quiet_cut=quiet_cut)
        hold = (
            self._short_hold_samples
            if (
                self._loud_samples < self._short_speech_samples
                and not (self._continuation and self._loud_samples == 0)
            )
            else self._silence_hold_samples
        )
        if self._silence_run >= hold:
            trim = max(0, self._silence_run - self._trailing_keep_samples)
            return self._take_segment(limit=self._total_samples - trim, tail_is_speech=False)
        return None

    def _keep_pre_roll(
        self, block: np.ndarray, mic_energy: float, system_energy: float, rms: float
    ) -> None:
        if self._pre_roll_samples <= 0:
            return
        self._pre_roll.append((block, mic_energy, system_energy, rms))
        self._pre_roll_total += int(block.size)
        while self._pre_roll and self._pre_roll_total > self._pre_roll_samples:
            oldest, mic, system, old_rms = self._pre_roll[0]
            excess = self._pre_roll_total - self._pre_roll_samples
            if oldest.size <= excess:
                self._pre_roll.pop(0)
                self._pre_roll_total -= int(oldest.size)
                continue
            kept = (oldest.size - excess) / oldest.size
            self._pre_roll[0] = (oldest[excess:], mic * kept, system * kept, old_rms)
            self._pre_roll_total -= excess

    def _take_pre_roll(self) -> None:
        for block, mic, system, rms in self._pre_roll:
            self._remember_block(block, mic, system, rms)
        self._lead_samples = self._pre_roll_total
        self._pre_roll = []
        self._pre_roll_total = 0

    def _find_cut_point(self) -> tuple[int, bool]:
        """Return ``(cut_offset, found_quiet_gap)`` before ``MAX_SPEECH_SEC``."""
        limit = self._max_samples
        window_start = limit - self._cut_search_samples
        candidates: list[tuple[int, float]] = []
        end = 0
        for count, _mic, _system, rms in self._energy:
            end += count
            if end > limit:
                break
            if end >= window_start:
                candidates.append((end, rms))
        if not candidates:
            return limit, False
        best_end, best_rms = min(candidates, key=lambda c: c[1])
        typical = float(np.median([rms for _end, rms in candidates]))
        # A "breath" must be clearly quieter than the rest of the window;
        # on a flat signal every block ties and the limit itself is the cut.
        if best_rms > typical * QUIET_CUT_RATIO or best_end < self._min_samples:
            return limit, False
        return best_end, True

    def _quiet_cut_point(self) -> int:
        """Sample offset to cut a too-long utterance: the end of the quietest
        block within CUT_SEARCH_SEC before the limit, else the limit itself."""
        return self._find_cut_point()[0]

    def _should_drop(self) -> bool:
        spoken = self._total_samples - self._lead_samples
        relax = int(getattr(self, "_relax_flush_samples", 0) or 0)
        if spoken < self._min_samples or self._loud_samples < self._min_loud_samples:
            # This is the tail of speech we already accepted, not an isolated
            # click. Do not discard it merely because the time limit split it.
            if self._continuation and self._loud_samples > 0:
                return False
            if relax and spoken >= relax and self._loud_samples > 0 and not self._noise_only():
                self._relax_flush_samples = 0
                return False
            return True
        return self._noise_only()

    def relax_final_hold_flush(self, min_sec: float = 0.08) -> None:
        """Let one final hold flush keep a short clear word such as 「好」."""
        self._relax_flush_samples = max(1, int(self._rate * float(min_sec)))

    def _noise_only(self) -> bool:
        # A segment opened by loud noise before the floor was trusted: once it
        # is, nothing in it rises above the room, and the ASR would only
        # hallucinate words into it.
        if (self.quiet_speech and not isinstance(self._gate, EnergyGate)):
            return False  # Neural speech evidence is required in quiet mode.
        if not self._adaptive or self._floor_total < self._floor_trust_samples:
            return False
        peak = max((rms for _count, _mic, _system, rms in self._energy), default=0.0)
        return peak < self.effective_threshold

    def flush(self) -> np.ndarray | None:
        """Emit buffered speech that has not yet reached the silence threshold."""
        # A neural gate may need more than the final few milliseconds to open
        # again after a forced cut. Recover only the immediate audible tail,
        # never a later independent click or an arbitrary silent pre-roll.
        min_cont_rms = self._speech_threshold * (0.05 if self.quiet_speech else 1)
        if (not self._in_speech and self._continuation and self._pre_roll
                and self._continuation_wait <= self._pre_roll_samples
                and any(rms >= min_cont_rms for _b, _m, _s, rms in self._pre_roll)):
            self._take_pre_roll()
            self._lead_samples = 0
            self._loud_samples = self._total_samples
            self._in_speech = True
        elif (
            self._in_speech
            and self._continuation
            and self._loud_samples == 0
            and self._total_samples > self._lead_samples
            and self._silence_run <= self._pre_roll_samples
            and self._buffer
        ):
            post_samples = np.concatenate(self._buffer)[self._lead_samples:]
            if post_samples.size > 0 and rms_volume(post_samples) >= min_cont_rms:
                self._loud_samples = int(post_samples.size)
                self._silence_run = 0
        if not self._in_speech or self._should_drop():
            self._reset_buffer()
            return None
        if not self._buffer:
            self._reset_buffer()
            return None
        start = self._input_samples - self._total_samples
        prev_overlap = self._overlap_samples
        out = np.concatenate(self._buffer).astype(np.float32, copy=False)
        trim = max(0, self._silence_run - self._trailing_keep_samples)
        if trim:
            out = out[: out.size - trim]
        mic, system, _tail = self._split_energy(out.size)
        lane_energy = self._head_lane_energy(out.size)
        noise_floor = self.ambient_noise_floor
        quiet_level = self.quiet_level
        self._reset_buffer()
        self._last_route = dominant_route(mic, system)
        self._last_bounds = (start, start + int(out.size))
        return attach_segment_acoustics(
            out,
            noise_floor=noise_floor,
            quiet_level=quiet_level,
            overlap_samples=min(prev_overlap, int(out.size)),
            lane_energy=lane_energy,
        )

    def _remember_block(
        self, block: np.ndarray, mic_energy: float, system_energy: float, rms: float = 0.0
    ) -> None:
        self._buffer.append(block)
        self._energy.append((int(block.size), float(mic_energy), float(system_energy), float(rms)))
        self._total_samples += int(block.size)

    def _head_lane_energy(self, sample_count: int) -> tuple[tuple[int, float, float], ...]:
        head: list[tuple[int, float, float]] = []
        remaining = int(sample_count)
        for count, mic_part, system_part, _rms in self._energy:
            count = int(count)
            if count <= 0 or remaining <= 0:
                continue
            if count <= remaining:
                head.append((count, float(mic_part), float(system_part)))
                remaining -= count
                continue
            fraction = remaining / count
            head.append((remaining, float(mic_part) * fraction, float(system_part) * fraction))
            remaining = 0
        return tuple(head)

    def _split_energy(
        self, sample_count: int
    ) -> tuple[float, float, list[tuple[int, float, float, float]]]:
        mic = 0.0
        system = 0.0
        remaining = int(sample_count)
        tail: list[tuple[int, float, float, float]] = []
        for count, mic_part, system_part, rms in self._energy:
            count = int(count)
            if count <= 0:
                continue
            if remaining <= 0:
                tail.append((count, mic_part, system_part, rms))
                continue
            if count <= remaining:
                mic += mic_part
                system += system_part
                remaining -= count
                continue
            fraction = remaining / count
            mic += mic_part * fraction
            system += system_part * fraction
            tail.append((
                count - remaining,
                mic_part * (1.0 - fraction),
                system_part * (1.0 - fraction),
                rms,
            ))
            remaining = 0
        return mic, system, tail

    def _take_segment(
        self,
        limit: int | None = None,
        *,
        tail_is_speech: bool = True,
        quiet_cut: bool = True,
    ) -> np.ndarray | None:
        if self._should_drop():
            self._reset_buffer()
            return None
        if not self._buffer:
            self._reset_buffer()
            return None
        start = self._input_samples - self._total_samples
        prev_overlap = self._overlap_samples
        prev_silence_run = self._silence_run
        audio = np.concatenate(self._buffer).astype(np.float32, copy=False)
        take = audio.size if limit is None else min(int(limit), int(audio.size))
        mic, system, tail_energy = self._split_energy(take)
        lane_energy = self._head_lane_energy(take)
        noise_floor = self.ambient_noise_floor
        quiet_level = self.quiet_level
        overlap_carry = 0
        if tail_is_speech and not quiet_cut and self._forced_overlap_samples > 0:
            overlap_carry = min(self._forced_overlap_samples, take // 4)
        keep_from = max(0, take - overlap_carry)
        actual_overlap = take - keep_from
        tail = audio[keep_from:] if keep_from < audio.size else None
        carried_energy = tail_energy
        if actual_overlap > 0:
            _, _, carried_energy = self._split_energy(keep_from)
        self._reset_buffer(reset_gate=not tail_is_speech)
        self._continuation = tail_is_speech
        self._last_route = dominant_route(mic, system)
        self._last_bounds = (start, start + take)
        self.last_forced = tail_is_speech
        if tail is not None and tail.size and not tail_is_speech:
            # Trimmed trailing silence: the next utterance's pre-roll.
            self._keep_pre_roll(
                tail,
                sum(part[1] for part in tail_energy),
                sum(part[2] for part in tail_energy),
                rms_volume(tail),
            )
        elif tail is not None and tail.size:
            new_after_take = max(0, audio.size - take)
            new_silence = min(prev_silence_run, new_after_take)
            new_loud = max(0, new_after_take - new_silence)
            self._in_speech = True
            self._buffer = [tail]
            self._total_samples = int(tail.size)
            self._overlap_samples = actual_overlap
            self._lead_samples = actual_overlap
            # Only samples beyond ``take`` count as new loud speech; carried
            # overlap provides ASR context without double-counting duration.
            self._loud_samples = new_loud
            self._silence_run = new_silence
            self._energy = carried_energy
        return attach_segment_acoustics(
            audio[:take],
            noise_floor=noise_floor,
            quiet_level=quiet_level,
            overlap_samples=min(prev_overlap, take),
            lane_energy=lane_energy,
        )
