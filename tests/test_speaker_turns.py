"""Sustained speaker changes partition audio without treating silence as a person."""
from __future__ import annotations

import numpy as np
import pytest

from sayink.speaker_turns import MAX_ANALYSIS_SEC, SpeakerTurnDetector
from sayink.speaker_activity import ActivityEvidence

RATE = 16000


def voice(person, seconds=3.2):
    # Distinguishable artificial channels for testing orchestration only;
    # these are not real voices or an accuracy benchmark.
    return np.full(int(seconds * RATE), person * 0.1, dtype=np.float32)


class Embedder:
    threshold = 0.55
    supports_turn_detection = True

    def __init__(self):
        self.calls = 0

    def __call__(self, audio):
        self.calls += 1
        parts = [np.mean(np.isclose(audio, marker * 0.1, atol=0.001)) for marker in (1, 2, 3)]
        vector = np.array(parts, dtype=np.float32)
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 1e-6 else vector


def test_embed_failure_logs_one_warning_until_the_throttle_window_passes(caplog):
    import logging

    class Boom:
        threshold = 0.55

        def __call__(self, _audio):
            raise RuntimeError("onnx exploded")

    detector = SpeakerTurnDetector(Boom())
    audio = voice(1, 0.2)
    with caplog.at_level(logging.WARNING, logger="SayInk"):
        assert detector._embed_or_none(audio) is None
        assert detector._embed_or_none(audio) is None
    assert [r.message for r in caplog.records if "onnx exploded" in r.message] == [
        "说话人声纹计算失败，本段暂不判断说话人: onnx exploded"
    ]


def test_one_person_without_pauses_stays_one_turn():
    audio = voice(1, 8)
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 1 and result[0].learnable
    assert result[0].start == 0 and result[0].stop == len(audio)


@pytest.mark.parametrize("route", ["system:", "mixed:system"])
def test_clear_playback_pause_checks_both_voices_without_losing_samples(route):
    class SimilarVoices(Embedder):
        def __call__(self, audio):
            # Different voices, cosine 0.48. The normal no-pause change
            # detector (0.35) cannot confidently cut these short windows.
            x, y, _ = super().__call__(audio)
            return np.array([x + 0.48 * y, np.sqrt(1 - 0.48**2) * y], dtype=np.float32)

    pause = np.zeros(RATE, dtype=np.float32)
    detector = SpeakerTurnDetector(SimilarVoices(), route=route)
    clip = np.concatenate([voice(1), pause, voice(2), pause, voice(1)])
    turns = detector(clip)
    assert len(turns) == 3
    assert all(t.learnable for t in turns)
    assert np.array_equal(np.concatenate([clip[t.start:t.stop] for t in turns]), clip)
    assert [t.stop / RATE for t in turns] == pytest.approx([3.7, 7.9, 11.6], abs=0.1)
    assert len(detector(np.concatenate([voice(1), pause, voice(1)]))) == 1
    assert len(detector(np.concatenate([voice(1), pause, voice(2, 0.6)]))) == 1
    assert len(SpeakerTurnDetector(SimilarVoices(), route="microphone:mic")(clip)) == 1


def _bursty(seconds=4.8):
    """Speech shorter than a 1.2 s window can prove, with enough of it overall.

    Each burst is 0.35 s and the gap is 0.95 s, so no analysis window contains
    the 1.0 s of loud frames ``voice_sample_is_clear`` requires. The whole clip
    still does.
    """
    speech = int(0.35 * RATE)
    gap = int(0.95 * RATE)
    total = int(seconds * RATE)
    cycle = np.concatenate((
        np.full(speech, 0.1, dtype=np.float32),
        np.zeros(gap, dtype=np.float32),
    ))
    repeats = int(np.ceil(total / len(cycle)))
    return np.tile(cycle, repeats)[:total]


def test_a_clear_opening_without_a_stable_window_can_seed_a_speaker():
    """The first utterance is often longer than 2.8 s and full of short pauses.

    Missing window anchors must not force the whole clear clip to stay unknown,
    or the meeting cannot open speaker 1.
    """
    from sayink.meeting_speakers import MeetingSpeakerSession, voice_sample_is_clear
    from sayink.speaker_turns import HOP_SEC, WINDOW_SEC

    audio = _bursty()
    window = int(WINDOW_SEC * RATE)
    hop = int(HOP_SEC * RATE)
    assert audio.size >= 2 * window + hop
    assert voice_sample_is_clear(audio)
    assert not any(
        voice_sample_is_clear(audio[start:start + window])
        for start in range(0, audio.size - window + 1, hop)
    )
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 1 and result[0].learnable
    assert result[0].start == 0 and result[0].stop == len(audio)
    assert np.any(result[0].embedding)

    session = MeetingSpeakerSession(threshold=0.55, margin=0.08, keep_history=True)
    assert session.assign(result[0].embedding, sample_key=1, learnable=result[0].learnable) == 1


def test_overlap_still_blocks_seeding_when_no_window_is_stable():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(overlaps=((0, len(audio)),))

    model = Embedder()
    model.activity_guard = Guard()
    result = SpeakerTurnDetector(model)(_bursty())
    assert len(result) == 1 and not result[0].learnable
    assert np.any(result[0].embedding)


def test_a_safe_activity_check_can_seed_a_clear_clip_with_no_stable_window():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence()

    model = Embedder()
    model.activity_guard = Guard()
    result = SpeakerTurnDetector(model)(_bursty())
    assert len(result) == 1 and result[0].learnable
    assert np.any(result[0].embedding)


def test_activity_cuts_do_not_split_a_clip_that_never_formed_an_anchor():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(cuts=(2 * RATE,))

    model = Embedder()
    model.activity_guard = Guard()
    audio = _bursty()
    result = SpeakerTurnDetector(model)(audio)
    assert [(t.start, t.stop) for t in result] == [(0, len(audio))]
    assert not result[0].learnable
    assert np.any(result[0].embedding)


def test_two_people_with_no_silence_are_split_without_audio_loss():
    audio = np.concatenate([voice(1), voice(2)])
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 2
    assert abs(result[0].stop / RATE - 3.2) <= 0.45
    assert result[0].stop == result[1].start
    assert np.array_equal(np.concatenate([audio[t.start:t.stop] for t in result]), audio)
    assert np.argmax(result[0].embedding) == 0
    assert np.argmax(result[1].embedding) == 1


def test_a_b_a_without_silence_has_three_ordered_turns():
    audio = np.concatenate([voice(1), voice(2), voice(1)])
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 3
    assert [int(np.argmax(t.embedding)) for t in result] == [0, 1, 0]
    assert sum(t.stop - t.start for t in result) == len(audio)


def test_repeated_isolated_incompatible_windows_do_not_create_a_mixed_profile():
    # Each burst supplies just one clear analysis window. The ordinary
    # consecutive-window rule cannot locate a safe cut even though two
    # different voices recur. Keep all speech for ASR but do not label or
    # learn the mixed whole-clip embedding as a single person.
    gap = np.zeros(int(1.2 * RATE), dtype=np.float32)
    audio = np.concatenate([voice(1, 1.2), gap, voice(2, 1.2), gap,
                            voice(1, 1.2), gap, voice(2, 1.2)])
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 1
    assert (result[0].start, result[0].stop) == (0, len(audio))
    assert not result[0].learnable
    assert not np.any(result[0].embedding)
    from sayink.meeting_speakers import MeetingSpeakerSession

    session = MeetingSpeakerSession(threshold=0.55, margin=0.08)
    assert session.assign(result[0].embedding, learnable=result[0].learnable) == 0
    assert session.speaker_count == 0


def test_repeated_windows_at_a_normal_match_still_refuse_a_blended_profile():
    from sayink.speaker_turns import _conflicting_repeated_windows

    voice_a = np.array([1.0, 0.0], dtype=np.float32)
    voice_a_again = np.array([0.8, 0.6], dtype=np.float32)
    voice_b = np.array([-1.0, 0.0], dtype=np.float32)
    voice_b_again = np.array([-0.8, 0.6], dtype=np.float32)
    assert _conflicting_repeated_windows([voice_a, voice_b, voice_a_again, voice_b_again])


def test_one_isolated_different_window_does_not_block_a_clear_voice():
    # A single short feature change does not establish a second recurring
    # voice; preserve the established behavior for normal speaker variation.
    gap = np.zeros(int(1.2 * RATE), dtype=np.float32)
    audio = np.concatenate([voice(1, 1.2), gap, voice(2, 1.2), gap,
                            voice(1, 1.2), gap, voice(1, 1.2)])
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 1 and result[0].learnable


def test_short_interjection_does_not_create_an_unstable_extra_turn():
    audio = np.concatenate([voice(1, 3.2), voice(2, 0.25), voice(1, 3.2)])
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 1


def test_detected_multiple_voices_keep_all_samples_but_cannot_train_a_profile():
    class Guard:
        def is_unsafe(self, audio, **kwargs):
            return True

    model = Embedder()
    model.activity_guard = Guard()
    audio = voice(1, 1.8)  # Strict mode checks even clean short clips.
    result = SpeakerTurnDetector(model, activity_mode="strict")(audio)
    assert len(result) == 1 and not result[0].learnable
    assert not np.any(result[0].embedding)
    assert result[0].start == 0 and result[0].stop == len(audio)


def test_a_failed_activity_check_cannot_silently_approve_profile_learning():
    class BrokenGuard:
        def is_unsafe(self, audio, **kwargs):
            raise RuntimeError("inference failed")

    model = Embedder()
    model.activity_guard = BrokenGuard()
    result = SpeakerTurnDetector(model, activity_mode="strict")(voice(1, 5))
    assert len(result) == 1 and not result[0].learnable
    assert not np.any(result[0].embedding)


def test_activity_is_checked_for_each_final_turn_including_returning_voices():
    class Guard:
        def __init__(self):
            self.seen = []

        def is_unsafe(self, audio, **kwargs):
            self.seen.append(audio.copy())
            return len(self.seen) == 2

    model = Embedder()
    guard = model.activity_guard = Guard()
    audio = np.concatenate([voice(1), voice(2), voice(1)])
    result = SpeakerTurnDetector(model, activity_mode="strict")(audio)
    assert len(result) == 3 and len(guard.seen) == 3
    assert [t.learnable for t in result] == [True, False, True]
    assert not np.any(result[1].embedding)
    assert np.array_equal(np.concatenate(guard.seen), audio)


def test_unstable_short_windows_do_not_force_a_speaker_change():
    class Unstable(Embedder):
        def __call__(self, audio):
            self.calls += 1
            return np.array([self.calls % 2, (self.calls + 1) % 2], dtype=np.float32)

    result = SpeakerTurnDetector(Unstable())(voice(1, 6.4))
    assert len(result) == 1


def test_longer_voice_context_rejects_false_short_window_changes():
    class SamePersonWithVariableShortFeatures(Embedder):
        def __call__(self, audio):
            if len(audio) > int(1.3 * RATE):
                return np.array([1, 0, 0], dtype=np.float32)
            # Short phonetic/laughter windows look different, although longer
            # observations consistently describe the same person.
            return super().__call__(audio)

    clip = np.concatenate([voice(1), voice(2), voice(1)])
    result = SpeakerTurnDetector(SamePersonWithVariableShortFeatures())(clip)
    assert len(result) == 1 and result[0].learnable
    assert result[0].stop == len(clip)


def test_quiet_windows_do_not_open_a_new_voice():
    audio = np.concatenate([voice(1), np.zeros(RATE * 2), voice(1)])
    result = SpeakerTurnDetector(Embedder())(audio)
    assert len(result) == 1


def test_neural_proposals_recover_short_turns_but_only_clear_long_turns_can_train():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(cuts=(int(2.4 * RATE), int(3.2 * RATE)))

    model = Embedder()
    model.activity_guard = Guard()
    clip = np.concatenate([voice(1, 2.4), voice(2, 0.8), voice(1, 2.4)])
    result = SpeakerTurnDetector(model, activity_mode="strict")(clip)
    assert [int(np.argmax(t.embedding)) for t in result] == [0, 1, 0]
    assert [t.learnable for t in result] == [True, False, True]
    assert np.array_equal(np.concatenate([clip[t.start:t.stop] for t in result]), clip)


def test_overlap_only_abstains_locally_and_cannot_create_a_mixed_profile():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(overlaps=((2 * RATE, 3 * RATE),))

    model = Embedder()
    model.activity_guard = Guard()
    clip = voice(1, 5)
    result = SpeakerTurnDetector(model, activity_mode="strict")(clip)
    assert [(t.start, t.stop) for t in result] == [(0, 2 * RATE), (2 * RATE, 3 * RATE), (3 * RATE, 5 * RATE)]
    assert [t.learnable for t in result] == [False, False, False]
    assert np.any(result[1].embedding)
    from sayink.meeting_speakers import MeetingSpeakerSession

    session = MeetingSpeakerSession(threshold=0.55, keep_history=True)
    session.assign(model(voice(1)), sample_key=0)
    ids = [session.assign(t.embedding, sample_key=i + 1, learnable=t.learnable) for i, t in enumerate(result)]
    assert ids == [1, 1, 1] and len(session.history) == 1


def test_unresolved_single_voice_offers_its_embedding_but_cannot_train():
    """An inconclusive check leaves the clip unlearnable, yet its whole-clip
    embedding is still offered so a strong match can label it instead of
    leaving a whole sentence 待确认."""
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(unresolved=True)

    model = Embedder()
    model.activity_guard = Guard()
    result = SpeakerTurnDetector(model, activity_mode="strict")(voice(1, 5))
    assert len(result) == 1 and not result[0].learnable
    assert np.argmax(result[0].embedding) == 0 and np.any(result[0].embedding)


@pytest.mark.parametrize("unresolved,cuts", [(True, ()), (False, (RATE,))])
def test_unresolved_or_rejected_change_keeps_overlap_local_and_out_of_clustering(unresolved, cuts):
    from sayink.meeting_speakers import MeetingSpeakerSession
    from sayink.speaker_clustering import reassign_turns

    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(overlaps=((2 * RATE, 3 * RATE),), cuts=cuts, unresolved=unresolved)

    model = Embedder()
    model.activity_guard = Guard()
    audio = voice(1, 5)
    turns = SpeakerTurnDetector(model, activity_mode="strict")(audio)
    assert [(t.start, t.stop) for t in turns] == [(0, 2 * RATE), (2 * RATE, 3 * RATE), (3 * RATE, 5 * RATE)]
    assert np.array_equal(np.concatenate([audio[t.start:t.stop] for t in turns]), audio)
    assert not any(t.learnable for t in turns)
    assert np.any(turns[1].embedding)
    session = MeetingSpeakerSession(threshold=0.55, keep_history=True)
    for key, turn in enumerate(turns):
        assert session.assign(turn.embedding, sample_key=key, learnable=turn.learnable) == 0
    session.assign(model(voice(1)), sample_key=3)
    final = reassign_turns(session.turns, threshold=0.6)
    assert final == {0: 1, 1: 1, 2: 1, 3: 1}


def test_an_already_uncertain_turn_still_preserves_clear_sides_of_overlap():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(overlaps=((2 * RATE, 3 * RATE),), cuts=(RATE,))

    model = Embedder()
    model.activity_guard = Guard()
    turns = SpeakerTurnDetector(model, activity_mode="strict")._single(voice(1, 5), uncertain=True)
    assert [(t.start, t.stop) for t in turns] == [(0, 2 * RATE), (2 * RATE, 3 * RATE), (3 * RATE, 5 * RATE)]
    assert [bool(np.any(t.embedding)) for t in turns] == [True, True, True]
    assert not any(t.learnable for t in turns)


def test_a_long_overlap_does_not_slice_the_sentence_or_train_a_profile():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(overlaps=((2 * RATE, 6 * RATE),))

    model = Embedder()
    model.activity_guard = Guard()
    turns = SpeakerTurnDetector(model, activity_mode="strict")(voice(1, 8))
    assert [(t.start, t.stop) for t in turns] == [(0, 8 * RATE)]
    assert np.any(turns[0].embedding) and not turns[0].learnable


def test_too_many_overlap_regions_cannot_fall_back_to_a_mixed_embedding():
    from sayink.speaker_turns import MAX_TURNS

    detector = SpeakerTurnDetector(Embedder())
    audio = voice(1, 15)
    overlaps = tuple((i * RATE + RATE // 2, (i + 1) * RATE) for i in range(MAX_TURNS))
    turns = detector._activity_turns(audio, ActivityEvidence(overlaps=overlaps, unresolved=True))
    assert len(turns) == 1 and turns[0].stop == len(audio)
    assert not np.any(turns[0].embedding) and not turns[0].learnable


def test_fallback_embedding_labels_only_a_strong_known_match_and_never_opens_a_speaker():
    from sayink.meeting_speakers import MeetingSpeakerSession

    model = Embedder()
    session = MeetingSpeakerSession(threshold=0.55, margin=0.08, keep_history=True)
    assert session.assign(model(voice(1)), sample_key=0) == 1
    # Same voice, unresolved: labelled through the strong match, not learned.
    assert session.assign(model(voice(1)), sample_key=1, learnable=False) == 1
    # A new voice that is only unresolved evidence stays unknown rather than
    # becoming speaker 2 on the strength of a single uncertain clip.
    assert session.assign(model(voice(2)), sample_key=2, learnable=False) == 0
    assert session.speaker_count == 1 and len(session.history) == 1
    # Both uncertain turns are still remembered for the end-of-session pass.
    assert [t.key for t in session.turns] == [0, 1, 2]
    assert session.turns[2].vector is not None


def test_local_labels_without_a_cam_voice_change_cannot_split_one_person():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(cuts=(2 * RATE,))

    model = Embedder()
    model.activity_guard = Guard()
    result = SpeakerTurnDetector(model, activity_mode="strict")(voice(1, 5))
    assert len(result) == 1 and not result[0].learnable


def test_tiny_unknown_edge_expands_abstention_without_dropping_the_edge_audio():
    class Guard:
        def analyze(self, audio, **kwargs):
            return ActivityEvidence(overlaps=((int(0.1 * RATE), RATE),))

    model = Embedder()
    model.activity_guard = Guard()
    result = SpeakerTurnDetector(model, activity_mode="strict")(voice(1, 4))
    assert [(t.start, t.stop) for t in result] == [(0, RATE), (RATE, 4 * RATE)]
    assert np.any(result[0].embedding) and np.any(result[1].embedding)
    assert not result[0].learnable and not result[1].learnable


def test_failure_to_embed_still_returns_original_audio_unknown():
    class Broken(Embedder):
        def __call__(self, audio):
            raise RuntimeError("model unavailable")

    audio = voice(1, 4)
    result = SpeakerTurnDetector(Broken())(audio)
    assert len(result) == 1 and not result[0].learnable
    assert result[0].stop == len(audio) and not np.any(result[0].embedding)


def test_cancellation_stops_between_neural_windows():
    model = Embedder()
    result = SpeakerTurnDetector(model)(voice(1, 12), cancelled=lambda: model.calls >= 3)
    assert result == [] and model.calls == 3


def test_long_unbounded_audio_does_not_trigger_unbounded_model_work():
    model = Embedder()
    audio = voice(1, MAX_ANALYSIS_SEC + 1)
    result = SpeakerTurnDetector(model)(audio)
    assert model.calls == 0
    assert len(result) == 1 and not result[0].learnable


@pytest.mark.parametrize("audio", [np.zeros(0), np.array([np.nan]), np.array([np.inf])])
def test_invalid_audio_is_rejected(audio):
    with pytest.raises(ValueError):
        SpeakerTurnDetector(Embedder())(audio)


class TestOnDemandActivityGuardrail:
    """Default on-demand voiceprint guardrail skips clean turns and never vetoes primary CAM++."""

    def test_clean_single_and_verified_multi_speaker_turns_skip_guard_saving_over_80_percent(self):
        from sayink.meeting_speakers import MeetingSpeakerSession

        class CountingGuard:
            def __init__(self):
                self.calls = 0

            def analyze(self, audio, **kwargs):
                self.calls += 1
                # Even if a guard would falsely flag laughter as overlap, clean turns skip it!
                return ActivityEvidence(overlaps=((RATE, 2 * RATE),))

        model = Embedder()
        guard = model.activity_guard = CountingGuard()
        session = MeetingSpeakerSession(threshold=0.55, margin=0.08, keep_history=True)
        chunks = [
            voice(1, 1.8),
            voice(1, 5.0),
            voice(2, 4.2),
            np.concatenate([voice(1, 3.2), voice(2, 3.2)]),
            voice(1, 4.5),
            voice(2, 3.8),
        ]
        assigned = []
        clock_ms = 1000
        for idx, chunk in enumerate(chunks):
            detector = SpeakerTurnDetector(model, context=session.turn_context, start_ms=clock_ms, route="system")
            turns = detector(chunk)
            for sub_idx, turn in enumerate(turns):
                assert turn.learnable
                spk = session.assign(turn.embedding, sample_key=idx * 10 + sub_idx, learnable=turn.learnable)
                assigned.append(spk)
            clock_ms += int(len(chunk) * 1000 / RATE) + 500
        assert guard.calls == 0
        assert assigned == [1, 1, 2, 1, 2, 1, 2]

    def test_dubious_cut_proposal_triggers_guard_on_demand_without_chopping_or_vetoing_speaker(self):
        from sayink.meeting_speakers import MeetingSpeakerSession

        class LaughterFalseChange(Embedder):
            def __call__(self, audio):
                if len(audio) > int(1.3 * RATE):
                    return np.array([1.0, 0.0, 0.0], dtype=np.float32)
                return super().__call__(audio)

        class OverlapGuard:
            def __init__(self):
                self.calls = 0

            def analyze(self, audio, **kwargs):
                self.calls += 1
                return ActivityEvidence(overlaps=((int(2.0 * RATE), int(2.8 * RATE)),))

        model = LaughterFalseChange()
        guard = model.activity_guard = OverlapGuard()
        session = MeetingSpeakerSession(threshold=0.55, margin=0.08, keep_history=True)
        # Seed speaker 1 on a clean turn first (0 guard calls).
        clean_turns = SpeakerTurnDetector(model, context=session.turn_context, start_ms=1000)(voice(1, 4.0))
        assert guard.calls == 0 and clean_turns[0].learnable
        assert session.assign(clean_turns[0].embedding, sample_key=1, learnable=True) == 1

        # Next chunk has short-window laughter instability -> triggers Guard on demand!
        dubious_clip = np.concatenate([voice(1, 3.2), voice(2, 3.2), voice(1, 3.2)])
        detector = SpeakerTurnDetector(model, context=session.turn_context, start_ms=6000)
        turns = detector(dubious_clip)
        assert guard.calls == 1 and detector.activity_checks == 1
        # Not chopped into fragments, blocked from polluting profile, yet keeps CAM++ vector -> Speaker 1!
        assert [(t.start, t.stop) for t in turns] == [(0, len(dubious_clip))]
        assert not turns[0].learnable
        assert np.any(turns[0].embedding)
        assert session.assign(turns[0].embedding, sample_key=2, learnable=turns[0].learnable) == 1
        assert len(session.history) == 1

    def test_low_margin_session_conflict_triggers_guard_while_distinct_new_speaker_skips_guard(self):
        from sayink.speaker_turns import SpeakerTurnContext

        class BlendedEmbedder:
            threshold = 0.55
            sticky_threshold = 0.45

            def __call__(self, audio):
                tag = round(float(audio[0]), 2)
                if tag == 0.10:
                    return np.array([1.0, 0.0, 0.0], dtype=np.float32)
                if tag == 0.20:
                    return np.array([0.0, 1.0, 0.0], dtype=np.float32)
                if tag == 0.30:
                    return np.array([0.0, 0.0, 1.0], dtype=np.float32)
                vec = np.array([0.72, 0.69, 0.0], dtype=np.float32)
                return vec / np.linalg.norm(vec)

        class UnsafeGuard:
            def __init__(self):
                self.calls = 0

            def is_unsafe(self, audio, **kwargs):
                self.calls += 1
                return True

        model = BlendedEmbedder()
        guard = model.activity_guard = UnsafeGuard()
        ctx = SpeakerTurnContext()

        # Seed Speaker 1 and Speaker 2 cleanly: 0 guard calls.
        assert SpeakerTurnDetector(model, context=ctx, start_ms=1000)(voice(1, 3.5))[0].learnable
        assert SpeakerTurnDetector(model, context=ctx, start_ms=5000)(voice(2, 3.5))[0].learnable
        assert guard.calls == 0

        # Distinct new Speaker 3 (similarity 0.0 < 0.40) also skips guard and opens profile cleanly.
        t3 = SpeakerTurnDetector(model, context=ctx, start_ms=9000)(voice(3, 3.5))
        assert guard.calls == 0 and t3[0].learnable

        # Low-margin blended clip between Speaker 1 and Speaker 2 triggers guard on demand -> learnable=False!
        blended = np.full(int(3.5 * RATE), 0.15, dtype=np.float32)
        det = SpeakerTurnDetector(model, context=ctx, start_ms=13000)
        tb = det(blended)
        assert guard.calls == 1 and det.activity_checks == 1
        assert not tb[0].learnable and np.any(tb[0].embedding)

    def test_make_embedder_accepts_activity_path_alias_and_defaults_to_on_demand(self, monkeypatch, tmp_path):
        from pathlib import Path
        from sayink import speaker_embedding as se

        speaker_file = tmp_path / "campplus.onnx"
        speaker_file.write_bytes(b"onnx")
        activity_file = tmp_path / "activity.onnx"
        activity_file.write_bytes(b"onnx")

        class FakeModelEmbedder(se.SpeakerEmbedder):
            name = "campplus"
            model_available = True
            supports_turn_detection = True

            def __init__(self, _path, **_kw):
                pass

            def __call__(self, _audio):
                return np.array([1.0, 0.0], dtype=np.float32)

        seen_paths = []
        monkeypatch.setattr(se, "ModelEmbedder", FakeModelEmbedder)
        monkeypatch.setattr(
            "sayink.speaker_activity.SpeakerActivityGuard",
            lambda p: seen_paths.append(Path(p)) or "guard-instance",
        )
        emb = se.make_embedder(speaker_file, enabled=True, activity_enabled=True, activity_path=activity_file)
        assert emb.activity_guard == "guard-instance"
        assert emb.activity_mode == se.ACTIVITY_MODE_ON_DEMAND
        assert seen_paths == [activity_file]


class TestShortHandoffGuardrail:
    """1.6s-2.8s clips must block blended A+B profile pollution while keeping stable single speakers learnable."""

    @pytest.mark.parametrize(
        "clip",
        [
            np.concatenate([voice(1, 0.8), voice(2, 0.8)]),
            np.concatenate([voice(1, 1.1), voice(2, 1.1)]),
            np.concatenate([voice(1, 0.9), np.zeros(int(0.35 * RATE), dtype=np.float32), voice(2, 1.0)]),
            np.concatenate([voice(1, 0.9), voice(2, 1.7)]),
        ],
        ids=["1.6s-tight", "2.2s-even", "2.25s-with-gap", "2.6s-asymmetric"],
    )
    def test_short_two_speaker_handoff_marks_turn_unlearnable_and_protects_profiles(self, clip):
        from sayink.meeting_speakers import MeetingSpeakerSession

        model = Embedder()
        turns = SpeakerTurnDetector(model)(clip)
        assert [(t.start, t.stop) for t in turns] == [(0, len(clip))]
        assert not turns[0].learnable

        session = MeetingSpeakerSession(threshold=0.55, margin=0.08, keep_history=True)
        assert session.assign(model(voice(1, 3.2)), sample_key=1, learnable=True) == 1
        session.assign(turns[0].embedding, sample_key=2, learnable=turns[0].learnable)
        # Speaker 2 arriving cleanly next must open Speaker 2 rather than matching a polluted Speaker 1 profile.
        assert session.assign(model(voice(2, 3.2)), sample_key=3, learnable=True) == 2

    @pytest.mark.parametrize(
        "clip",
        [
            voice(1, 1.65),
            voice(1, 2.4),
            np.concatenate([voice(1, 1.4), np.zeros(int(0.8 * RATE), dtype=np.float32)]),
        ],
        ids=["1.65s-clean", "2.4s-clean", "2.2s-trailing-silence"],
    )
    def test_short_single_speaker_utterance_remains_learnable_without_guard_overhead(self, clip):
        class CountingGuard:
            def __init__(self):
                self.calls = 0

            def analyze(self, _audio, **_kwargs):
                self.calls += 1
                return ActivityEvidence()

        model = Embedder()
        guard = model.activity_guard = CountingGuard()
        det = SpeakerTurnDetector(model)
        turns = det(clip)
        assert [(t.start, t.stop) for t in turns] == [(0, len(clip))]
        assert turns[0].learnable
        assert guard.calls == 0 and det.activity_checks == 0

    def test_short_handoff_triggers_on_demand_guard_and_stays_unlearnable_even_if_guard_approves(self):
        class SafeGuard:
            def __init__(self):
                self.calls = 0

            def analyze(self, _audio, **_kwargs):
                self.calls += 1
                return ActivityEvidence()

        model = Embedder()
        guard = model.activity_guard = SafeGuard()
        clip = np.concatenate([voice(1, 1.0), voice(2, 1.2)])
        det = SpeakerTurnDetector(model)
        turns = det(clip)
        assert guard.calls == 1 and det.activity_checks == 1
        assert len(turns) == 1 and not turns[0].learnable


class TestBalancedLaneRouteAndSliceRoute:
    """Per-block post-balancer lane energy survives segmentation and resolves per-turn routes."""

    def test_segmenter_attaches_lane_energy_and_slice_dominant_route_resolves_subturns(self):
        from sayink.vad_segmenter import SpeechSegmenter, slice_dominant_route

        seg = SpeechSegmenter(
            speech_threshold=0.002,
            silence_hold_sec=0.4,
            min_speech_sec=0.2,
            pre_roll_sec=0.0,
            short_speech_sec=0.0,
            trailing_silence_keep_sec=0.2,
            adaptive=False,
        )
        block_len = 1600
        # 3.2s user on mic followed immediately by 3.2s remote party on system, then 0.5s silence.
        for _ in range(32):
            assert seg.feed(voice(1, 0.1), mic_energy=1.0, system_energy=0.05) is None
        for _ in range(32):
            assert seg.feed(voice(2, 0.1), mic_energy=0.05, system_energy=1.0) is None
        emitted = None
        for _ in range(5):
            piece = seg.feed(np.zeros(block_len, dtype=np.float32), mic_energy=0.0, system_energy=0.0)
            if piece is not None:
                emitted = piece
        assert emitted is not None
        # Overall 1:1 energy has no 3x winner, so segment-level route is empty.
        assert seg.last_route == ""
        lane_energy = getattr(emitted, "lane_energy", None)
        assert lane_energy is not None
        assert sum(c for c, _m, _s in lane_energy) == emitted.size

        turns = SpeakerTurnDetector(Embedder())(emitted)
        assert len(turns) == 2
        assert slice_dominant_route(emitted, turns[0].start, turns[0].stop) == "mic"
        assert slice_dominant_route(emitted, turns[1].start, turns[1].stop) == "system"

    def test_flush_also_attaches_trimmed_lane_energy_and_handles_edge_queries(self):
        from sayink.vad_segmenter import SpeechSegmenter, slice_dominant_route

        seg = SpeechSegmenter(
            speech_threshold=0.002,
            pre_roll_sec=0.0,
            trailing_silence_keep_sec=0.1,
            adaptive=False,
        )
        seg.feed(voice(1, 0.5), mic_energy=5.0, system_energy=0.0)
        seg.feed(voice(2, 0.5), mic_energy=0.0, system_energy=5.0)
        seg.feed(np.zeros(int(0.4 * RATE), dtype=np.float32), mic_energy=9.0, system_energy=9.0)
        flushed = seg.flush()
        assert flushed is not None
        assert sum(c for c, _m, _s in flushed.lane_energy) == flushed.size
        assert slice_dominant_route(flushed, 0, int(0.5 * RATE)) == "mic"
        assert slice_dominant_route(flushed, int(0.5 * RATE), int(1.0 * RATE)) == "system"
        # Invalid or unannotated queries return empty string safely.
        assert slice_dominant_route(flushed, 4000, 4000) == ""
        assert slice_dominant_route(flushed, 8000, 2000) == ""
        assert slice_dominant_route(np.zeros(8000, dtype=np.float32), 0, 8000) == ""

    def test_audio_recorder_uses_post_balancer_scaled_energy_for_route_attribution(self):
        from sayink.audio_devices import AudioDeviceInfo, StreamEndpoint
        from sayink.audio_recorder import AudioRecorder, _CaptureLane
        from sayink.vad_segmenter import slice_dominant_route

        def make_lane(role):
            dev = AudioDeviceInfo(0, f"Mock-{role}", "mock", RATE, 1, False, False)
            return _CaptureLane(StreamEndpoint(role, dev, False))

        rec = AudioRecorder()
        rec.configure(input_source="mixed")
        rec._segmenter._adaptive = False
        mic = make_lane("microphone")
        system = make_lane("system")
        rec._lanes = [mic, system]

        # Warm up LaneBalancer: loud local mic (0.15 -> gain ~0.333) and soft remote system (0.008 -> gain 4.0).
        for _ in range(45):
            mic.append_chunk(np.full(1600, 0.15, dtype=np.float32))
            system.append_chunk(np.full(1600, 0.008, dtype=np.float32))
            rec._drain_mixed_mono()
        rec._segmenter.reset()

        # Now remote party speaks softly (0.006 RMS; boosted x4 -> 0.024 in mix) while mic has
        # mild room/breath noise (0.007 RMS > 0.006 raw, but attenuated x0.333 -> 0.0023 in mix).
        emitted = None
        for _ in range(12):
            mic.append_chunk(np.full(1600, 0.007, dtype=np.float32))
            system.append_chunk(np.full(1600, 0.006, dtype=np.float32))
            mixed = rec._drain_mixed_mono()
            assert rec._block_system_energy > rec._block_mic_energy * 10.0
            rec._feed_segmenter(mixed)
        # Digital silence (< 1e-4) contributes 0.0 route energy while closing the utterance.
        for _ in range(18):
            mic.append_chunk(np.full(1600, 2e-5, dtype=np.float32))
            system.append_chunk(np.zeros(1600, dtype=np.float32))
            mixed = rec._drain_mixed_mono()
            assert rec._block_mic_energy == 0.0 and rec._block_system_energy == 0.0
            out = rec._feed_segmenter(mixed)
            if out is not None:
                emitted = out
        assert emitted is not None
        assert rec._segmenter.last_route == "system"
        assert slice_dominant_route(emitted, 0, emitted.size) == "system"
