"""Behavioral regressions for uncertain turns and corrected voice evidence."""
from __future__ import annotations

import numpy as np
import pytest

from sayink.meeting_speakers import (
    MAX_PROFILE_SAMPLES, MAX_RECENT_OBSERVATIONS, MeetingSpeakerSession, voice_sample_is_clear,
)


def unit(*values):
    vector = np.asarray(values, dtype=np.float32)
    return vector / np.linalg.norm(vector)


def session(**kwargs):
    return MeetingSpeakerSession(threshold=0.8, keep_history=True, sticky_threshold=0.65,
                                 sticky_gap_ms=3000, **kwargs)


def test_zero_short_turn_does_not_inherit_previous_person_or_train_a_profile():
    s = session()
    assert s.assign(unit(1, 0), sample_key=2) == 1
    assert s.assign(np.zeros(1), sample_key=7, learnable=False) == 0
    assert len(s.history) == 1 and s.speaker_count == 1
    assert s.assign(np.zeros(1), sample_key=11) == 0
    assert not s.confirm(7, 1)


def test_clear_returning_voice_matches_after_a_long_gap_and_intervening_speakers():
    s = session()
    assert s.assign(unit(1, 0, 0), start_ms=1000, end_ms=3000) == 1
    assert s.assign(unit(0, 1, 0), start_ms=4000, end_ms=6000) == 2
    assert s.assign(unit(1, 0.1, 0), start_ms=1_800_000, end_ms=1_802_000) == 1


def test_similar_candidates_are_unknown_and_do_not_contaminate_either_person():
    s = session()
    assert s.assign(unit(1, 0), sample_key=0) == 1
    assert s.assign(unit(0, 1), sample_key=1) == 2
    before = s.history
    assert s.assign(unit(1, 1), sample_key=2) == 0
    assert s.speaker_count == 2
    assert all(np.array_equal(a[1], b[1]) for a, b in zip(before, s.history, strict=True))


def test_low_quality_evidence_can_match_strongly_but_never_open_or_update_profile():
    s = session()
    assert s.assign(unit(1, 0), learnable=False) == 0
    assert s.speaker_count == 0
    assert s.assign(unit(1, 0)) == 1
    assert s.assign(unit(1, 0.1), learnable=False) == 1
    assert s.speaker_count == 1 and len(s.history) == 1
    assert s.assign(unit(0, 1), learnable=False) == 0


def test_continuity_guess_is_not_learned_and_unknown_breaks_the_chain():
    s = session()
    a, shifted = unit(1, 0), unit(1, 0.85)
    s.assign(a, start_ms=1000, end_ms=2000)
    s.assign(unit(1, 0.01), start_ms=2100, end_ms=3000)
    assert s.assign(shifted, start_ms=3100, end_ms=4000) == 1
    assert len(s.history) == 2
    assert s.assign(np.zeros(1), start_ms=4100, end_ms=4200) == 0
    assert s.assign(shifted, start_ms=4300, end_ms=5000) == 2


@pytest.mark.parametrize("route", ["", "system"])
def test_loopback_long_turns_use_voice_not_the_previous_number(route):
    from sayink.speaker_embedding import ModelEmbedder

    s = MeetingSpeakerSession.for_embedder(ModelEmbedder, loopback=True)
    # Two pairs of voices, each pair at cosine 0.50: below the normal match bar,
    # but above the continuity bar. Each person speaks at length, then returns.
    voices = [unit(1, 0, 0, 0), unit(0.5, np.sqrt(0.75), 0, 0),
              unit(0, 0, 1, 0), unit(0, 0, 0.5, np.sqrt(0.75))]
    order = [0, 0, 1, 1, 2, 2, 3, 3, 0, 1, 2, 3]
    for key, index in enumerate(order):
        start = 1 + key * 12000
        assert s.assign(voices[index], route, sample_key=key, start_ms=start,
                        end_ms=start + 11000) == index + 1


def test_live_rebuild_does_not_learn_a_weak_continuation():
    from sayink.speaker_embedding import ModelEmbedder

    s = MeetingSpeakerSession.for_embedder(ModelEmbedder, loopback=True)
    first, second = unit(1, 0), unit(0.5, np.sqrt(0.75))
    for key in range(2):
        assert s.assign(first, sample_key=key, start_ms=1 + 6000 * key, end_ms=5000 + 6000 * key) == 1
    # A brief ambiguous continuation may keep its label, but cannot teach
    # the first profile a different voice when the live timer fires.
    assert s.assign(second, start_ms=11500, end_ms=13000, sample_key=2) == 1
    s.apply_reassignments({0: 1, 1: 1, 2: 1})
    assert len(s.history) == 2
    assert s.assign(second, sample_key=3, start_ms=14000, end_ms=25000) == 2


def test_multiple_voice_states_remain_matchable_after_the_profile_moves():
    s = session()
    first, second, third = unit(1, 0), unit(1, 0.5), unit(1, 1)
    assert s.assign(first) == 1
    assert s.assign(second) == 1
    assert s.assign(third) == 1
    for _ in range(30):
        assert s.assign(third) == 1
    assert s.assign(first, start_ms=1_800_000) == 1
    assert len(s.history) <= MAX_PROFILE_SAMPLES


def test_capacity_does_not_force_a_new_voice_into_an_existing_person():
    s = session(max_speakers=2)
    assert s.assign(unit(1, 0, 0)) == 1
    assert s.assign(unit(0, 1, 0)) == 2
    assert s.assign(unit(0, 0, 1)) == 0
    assert len(s.history) == 2


@pytest.mark.parametrize("bad", [[], [0, 0], [np.nan, 0], [np.inf, 1]])
def test_invalid_evidence_does_not_crash_or_get_a_person(bad):
    s = session()
    s.assign(unit(1, 0))
    assert s.assign(np.asarray(bad, dtype=np.float32)) == 0
    assert len(s.history) == 1


def test_feature_dimensions_cannot_mix_after_model_failure():
    s = session()
    s.assign(unit(1, 0, 0))
    assert s.assign(unit(1, 0)) == 0
    assert s.assign(unit(1, 0, 0)) == 1


def test_manual_correction_teaches_future_turns_and_removes_old_voice_evidence():
    s = session()
    a, b = unit(1, 0, 0), unit(0, 1, 0)
    assert s.assign(a, sample_key=2) == 1
    assert s.assign(b, sample_key=7) == 2
    manual = s.reserve_speaker_id()
    assert s.confirm(7, manual)
    assert s.assign(b, sample_key=11) == manual
    assert s.assign(a, sample_key=15) == 1
    assert {sid for sid, _vec in s.history} == {1, manual}
    # Editing the same paragraph again removes the earlier teaching sample.
    assert s.confirm(7, 1)
    assert sum(np.array_equal(vec, b) and sid == 1 for sid, vec in s.history) == 1
    assert not any(np.array_equal(vec, b) and sid == 2 for sid, vec in s.history)


def test_manual_confirmation_can_teach_an_ambiguous_but_clear_sample():
    s = session()
    s.assign(unit(1, 0), sample_key=2)
    s.assign(unit(0, 1), sample_key=7)
    middle = unit(1, 1)
    assert s.assign(middle, sample_key=11) == 0
    assert s.confirm(11, 2)
    assert s.assign(middle, sample_key=15) == 2


def test_manual_evidence_wins_over_duplicate_automatic_samples_but_conflicts_abstain():
    s = session()
    a = unit(1, 0)
    s.assign(a, sample_key=2)
    s.assign(a, sample_key=7)
    manual = s.reserve_speaker_id()
    assert s.confirm(7, manual)
    assert s.assign(a, sample_key=11) == manual
    # Two manually confirmed identities with identical evidence cannot be
    # disambiguated acoustically. They must not collapse to one identity.
    assert s.confirm(2, 1)
    assert s.assign(a, sample_key=15) == 0


def test_recent_observations_and_profiles_are_bounded_and_reset_for_next_meeting():
    s = session()
    for i in range(MAX_RECENT_OBSERVATIONS + 10):
        s.assign(unit(1, 0), sample_key=i)
    assert not s.confirm(0, 2)
    assert len(s._observations) == MAX_RECENT_OBSERVATIONS
    assert len(s.history) <= MAX_PROFILE_SAMPLES
    s.reset()
    assert s.history == [] and s.speaker_count == 0
    assert not s.confirm(10, 1)
    assert s.assign(unit(0, 1)) == 1


def test_identical_voice_can_switch_capture_routes_without_a_duplicate_or_learning():
    s = session()
    a = unit(1, 0)
    assert s.assign(a, "mic", sample_key=2) == 1
    assert s.assign(a, "system", sample_key=7) == 1
    assert s.speaker_count == 1 and len(s.history) == 1
    assert s.assign(a, "mic", sample_key=11) == 1


def test_a_weak_cross_route_match_abstains_without_creating_a_duplicate():
    s = session()
    assert s.assign(unit(1, 0), "mic") == 1
    # Cosine 0.9 is sufficient on the original lane, not for a lane change.
    shifted = unit(0.9, np.sqrt(1 - 0.9 ** 2))
    assert s.assign(shifted, "system") == 0
    assert s.speaker_count == 1 and len(s.history) == 1
    assert s.assign(shifted, "mic") == 1


def test_unrelated_people_on_different_routes_still_get_distinct_groups():
    s = session()
    assert s.assign(unit(1, 0), "mic") == 1
    assert s.assign(unit(0, 1), "system") == 2
    assert s.assign(unit(1, 0), "system") == 1
    assert s.assign(unit(0, 1), "mic") == 2
    assert len(s.history) == 2


def test_spectral_fallback_can_keep_lanes_separate_without_claiming_cross_route_identity():
    s = session(cross_route_matching=False)
    assert s.assign(unit(1, 0), "mic") == 1
    assert s.assign(unit(1, 0), "system") == 2


def test_manual_correction_can_explicitly_link_recording_conditions():
    s = session()
    assert s.assign(unit(1, 0), "mic", sample_key=2) == 1
    assert s.assign(unit(0, 1), "system", sample_key=7) == 2
    assert s.confirm(7, 1)
    assert s.assign(unit(0, 1), "system", sample_key=11) == 1


def test_conflicting_manual_identities_on_different_routes_stay_ambiguous():
    s = session()
    voice = unit(1, 0)
    s.assign(voice, "mic", sample_key=2)
    s.assign(voice, "system", sample_key=7)
    assert s.confirm(2, 1)
    assert s.confirm(7, 2)
    assert s.assign(voice, "mic", sample_key=11) == 0
    assert s.assign(voice, "system", sample_key=15) == 0


def test_profile_quality_gate_rejects_short_quiet_nonfinite_and_clipped_audio():
    t = np.arange(16000, dtype=np.float32) / 16000
    voice = 0.2 * np.sin(2 * np.pi * 180 * t)
    assert voice_sample_is_clear(voice)
    assert not voice_sample_is_clear(voice[:8000])
    assert not voice_sample_is_clear(voice * 0.001)
    assert not voice_sample_is_clear(np.ones(16000, dtype=np.float32))
    voice[0] = np.nan
    assert not voice_sample_is_clear(voice)


def test_cross_route_sub_threshold_voice_opens_distinct_speaker_immediately():
    """Headphone user on mic (1) + remote colleague on system with cos=0.50 in [0.45, 0.55) must open speaker 2."""
    s = MeetingSpeakerSession(threshold=0.55, keep_history=True, sticky_threshold=0.45, sticky_gap_ms=3000)
    mic_user = unit(1.0, 0.0, 0.0)
    remote_colleague = unit(0.50, np.sqrt(1.0 - 0.50 ** 2), 0.0)
    assert s.assign(mic_user, "mic", sample_key=0) == 1
    assert s.assign(remote_colleague, "system", sample_key=1) == 2
    assert s.speaker_count == 2


def test_recurring_consistent_cross_route_voice_promotes_after_initial_abstention():
    """Single [0.55, 0.80) cross-route turn abstains against stray bleed; consistent 2nd turn founds its own speaker."""
    s = MeetingSpeakerSession(threshold=0.55, keep_history=True, sticky_threshold=0.45, sticky_gap_ms=3000)
    mic_user = unit(1.0, 0.0, 0.0)
    remote_1 = unit(0.62, np.sqrt(1.0 - 0.62 ** 2), 0.0)
    remote_2 = unit(0.60, np.sqrt(1.0 - 0.60 ** 2), 0.05)
    assert s.assign(mic_user, "mic", sample_key=0) == 1
    # First turn in [0.55, 0.80) abstains conservatively
    assert s.assign(remote_1, "system", sample_key=1) == 0
    # Second consistent turn on system promotes and heals turn 1 in memory
    assert s.assign(remote_2, "system", sample_key=2) == 2
    assert [t.speaker_id for t in s.turns] == [1, 2, 2]


def test_unconfirmed_cross_route_runner_up_does_not_veto_same_route_match():
    """A 0.54 score against a mic profile (which needs 0.80 cross-route) must not kill a 0.60 system match."""
    s = MeetingSpeakerSession(threshold=0.55, keep_history=True, sticky_threshold=0.45, sticky_gap_ms=3000)
    assert s.assign(unit(1.0, 0.0, 0.0), "mic", sample_key=0) == 1
    assert s.assign(unit(0.0, 1.0, 0.0), "system", sample_key=1) == 2
    probe = unit(0.54, 0.60, np.sqrt(max(0.0, 1.0 - 0.54 ** 2 - 0.60 ** 2)))
    assert s.assign(probe, "system", sample_key=2) == 2


def test_anchor_and_centroid_guard_blocks_bridge_snowball_into_second_speaker():
    """A drifted bridge vector may match speaker 1 once, but cannot be absorbed to pull speaker 2 into speaker 1."""
    s = MeetingSpeakerSession(threshold=0.55, keep_history=True, sticky_threshold=0.45, sticky_gap_ms=3000)
    a1 = unit(1.0, 0.0, 0.0)
    a2 = unit(0.96, 0.28, 0.0)
    # Bridge sits at cos(a2, bridge) ≈ 0.62 >= 0.59, but cos(a1, bridge) = 0.40 < sticky(0.45)
    bridge = unit(0.40, np.sqrt(1.0 - 0.40 ** 2), 0.0)
    b_pure = unit(0.0, 1.0, 0.0)
    assert s.assign(a1, "system", sample_key=0) == 1
    assert s.assign(a2, "system", sample_key=1) == 1
    assert s.assign(bridge, "system", sample_key=2) == 1
    assert len(s.history) == 2  # Bridge was NOT absorbed into speaker 1's profile
    assert s.assign(b_pure, "system", sample_key=3) == 2


def test_apply_reassignments_heals_turns_purifies_profiles_and_respects_locks():
    s = MeetingSpeakerSession(threshold=0.55, keep_history=True, sticky_threshold=0.45, sticky_gap_ms=3000)
    v1 = unit(1.0, 0.0, 0.0)
    v2 = unit(0.0, 1.0, 0.0)
    v3 = unit(0.0, 0.0, 1.0)
    assert s.assign(v1, "mic", sample_key=0) == 1
    assert s.assign(v2, "system", sample_key=1, learnable=False) == 0
    assert s.assign(v2, "system", sample_key=2) == 2
    assert s.assign(v3, "system", sample_key=3) == 3

    changed = s.apply_reassignments(
        {0: 5, 1: 2, 2: 2, 3: 4},
        protected_ids={1},
        locked_keys={3},
    )
    assert changed == 1
    assert [(t.key, t.speaker_id) for t in s.turns] == [(0, 1), (1, 2), (2, 2), (3, 3)]
    # Next auto-reserved ID must stay above any active speaker ID
    assert s.reserve_speaker_id() >= 4
