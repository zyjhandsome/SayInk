"""End-of-session re-assignment: every turn clustered, numbers stable for manual identities."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from sayink.meeting_speakers import MeetingSpeakerSession
from sayink.speaker_clustering import TurnObservation, average_linkage_labels, final_assignments, reassign_turns


def _unit(*values):
    vector = np.array(values, dtype=np.float32)
    return vector / np.linalg.norm(vector)


A = _unit(1, 0, 0, 0)
A2 = _unit(1, 0.25, 0, 0)       # cos(A, A2) ≈ 0.97
B = _unit(0, 1, 0, 0)
B2 = _unit(0, 1, 0.25, 0)
C = _unit(0, 0, 1, 0)


def _turn(key, speaker_id, vector, seconds=4.0):
    return TurnObservation(key, speaker_id, vector, int(seconds * 1000))


class TestAverageLinkage:
    def test_trivial_sizes(self):
        assert average_linkage_labels(np.zeros((0, 3)), 0.5).size == 0
        assert average_linkage_labels(np.array([[1.0, 0.0]]), 0.5).tolist() == [0]

    def test_groups_by_cosine_distance_in_order_of_first_appearance(self):
        labels = average_linkage_labels(np.stack([B, A, B2, A2, C]), 0.4)
        assert labels.tolist() == [0, 1, 0, 1, 2]

    def test_average_linkage_does_not_let_a_bridge_merge_distant_voices(self):
        # x and z are far apart; y sits between them. Average linkage keeps
        # the pair whose *mean* distance exceeds the cut separate.
        x, y, z = _unit(1, 0, 0), _unit(1, 1, 0), _unit(0, 1, 0)
        labels = average_linkage_labels(np.stack([x, y, z]), 0.35)
        assert len(set(labels.tolist())) == 2

    def test_everything_merges_under_a_loose_cut(self):
        labels = average_linkage_labels(np.stack([A, B, C]), 1.5)
        assert labels.tolist() == [0, 0, 0]


class TestReassignTurns:
    def test_a_person_split_across_numbers_is_folded_back_and_every_turn_moves(self):
        turns = [_turn(0, 1, A), _turn(1, 2, B), _turn(2, 3, A2), _turn(3, 1, A), _turn(4, 3, A2),
                 _turn(5, 2, B2), _turn(6, 2, B)]
        result = reassign_turns(turns, threshold=0.6)
        assert result == {0: 1, 1: 2, 2: 1, 3: 1, 4: 1, 5: 2, 6: 2}

    def test_a_turn_stuck_in_the_wrong_group_moves_to_its_voice(self):
        turns = [_turn(k, 1, A) for k in range(3)] + [_turn(k, 2, B) for k in range(3, 6)] + [_turn(6, 1, B2)]
        result = reassign_turns(turns, threshold=0.6)
        assert result[6] == 2 and {result[k] for k in range(3)} == {1}

    def test_tiny_clusters_fold_into_the_nearest_substantial_voice(self):
        odd = _unit(1, 0.9, 0, 0)  # closer to A than to B, too distinct to cluster with either
        turns = [_turn(k, 1, A) for k in range(4)] + [_turn(k, 2, B) for k in range(4, 8)] + [_turn(8, 3, odd, 2.0)]
        result = reassign_turns(turns, threshold=0.6)
        assert result[8] == 1 and len(set(result.values())) == 2

    def test_a_voice_with_enough_turns_keeps_its_own_number(self):
        turns = ([_turn(k, 1, A) for k in range(4)] + [_turn(k, 2, B) for k in range(4, 8)]
                 + [_turn(k, 3, C, 3.0) for k in range(8, 11)])
        result = reassign_turns(turns, threshold=0.6)
        assert len(set(result.values())) == 3

    def test_turns_without_a_vector_are_left_unknown(self):
        turns = [_turn(0, 1, A), _turn(1, 0, None), _turn(2, 0, np.zeros(4, dtype=np.float32)), _turn(3, 1, A2)]
        assert reassign_turns(turns, threshold=0.6) == {0: 1, 3: 1}

    def test_mismatched_dimensions_abstain(self):
        assert reassign_turns([_turn(0, 1, A), _turn(1, 2, _unit(1, 0))], threshold=0.6) == {}
        assert reassign_turns([], threshold=0.6) == {}

    def test_a_lone_short_remark_joins_a_voice_instead_of_inventing_a_participant(self):
        turns = [_turn(k, 1, A) for k in range(4)] + [_turn(k, 2, B) for k in range(4, 8)] + [_turn(8, 3, C, 2.0)]
        result = reassign_turns(turns, threshold=0.6)
        assert result[8] in (result[0], result[4]) and len(set(result.values())) == 2

    def test_a_sound_unlike_every_voice_stays_with_the_speaker_around_it(self):
        # Laughter inside B's answer: barely like B, a little more like A.
        laugh = _unit(0.3, 0.1, 0, 1)
        turns = ([_turn(k, 1, A) for k in range(4)] + [_turn(4, 2, B), _turn(5, 3, laugh, 2.5)]
                 + [_turn(k, 2, B2) for k in range(6, 9)])
        result = reassign_turns(turns, threshold=0.6)
        assert result[5] == result[4] == result[6] != result[0]
        # Between two different people it falls back to the nearer voice.
        turns = [_turn(k, 1, A) for k in range(4)] + [_turn(4, 3, laugh, 2.5)] + [_turn(k, 2, B) for k in range(5, 9)]
        assert reassign_turns(turns, threshold=0.6)[4] == 1

    def test_a_long_distinct_voice_keeps_its_number_and_collects_its_short_remarks(self):
        remark = _unit(0.7, 0.2, 1, 0)  # its own cluster, but closer to A than to B
        turns = ([_turn(0, 1, A, 14.2), _turn(1, 1, A2, 11.1)] + [_turn(k, 2, B) for k in range(2, 9)]
                 + [_turn(9, 3, remark, 1.5)])
        result = reassign_turns(turns, threshold=0.6)
        assert result[9] == result[0] == result[1] != result[2]
        assert len(set(result.values())) == 2

    def test_two_long_interview_turns_are_not_merged_for_having_too_few_slices(self):
        turns = [_turn(0, 1, A, 14.2), _turn(1, 1, A2, 11.12)] + [_turn(k, 2, B) for k in range(2, 9)]
        result = reassign_turns(turns, threshold=0.6)
        assert result[0] == result[1] != result[2]
        assert len(set(result.values())) == 2

    def test_enough_short_turns_are_independent_of_total_duration(self):
        turns = [_turn(k, 1, A) for k in range(3)] + [_turn(k, 2, B, 1.2) for k in range(3, 6)]
        result = reassign_turns(turns, threshold=0.6)
        assert {result[k] for k in range(3)} == {1}
        assert {result[k] for k in range(3, 6)} == {2}

    def test_uncertain_evidence_joins_a_similar_voice_and_stays_unknown_when_unlike_all(self):
        odd = _unit(0.7, 0, 1, 0)  # its own cluster, cos ≈ 0.57 to A
        other = _unit(0, 0, 0, 1)
        turns = ([_turn(k, 1, A) for k in range(4)] + [_turn(k, 2, B) for k in range(4, 8)]
                 + [TurnObservation(8, 0, odd, 2000, False), TurnObservation(9, 0, other, 5000, False),
                    TurnObservation(10, 0, other, 5000, False)])
        result = reassign_turns(turns, threshold=0.6)
        assert result[8] == result[0]
        assert result[9] == result[10] == 0

    def test_uncertain_turns_can_match_a_later_single_voice_but_cannot_seed_people(self):
        turns = [TurnObservation(0, 0, A2, 1500, False), _turn(1, 1, A),
                 TurnObservation(2, 0, B, 12000, False)]
        assert reassign_turns(turns, threshold=0.6) == {0: 1, 1: 1, 2: 0}
        assert reassign_turns([turns[0], turns[2]], threshold=0.6) == {0: 0, 2: 0}

    def test_repeated_uncertain_evidence_alone_cannot_form_a_substantial_identity(self):
        turns = [_turn(0, 1, A)] + [TurnObservation(k, 0, B, 4000, False) for k in range(1, 6)]
        assert reassign_turns(turns, threshold=0.6) == {0: 1, 1: 0, 2: 0, 3: 0, 4: 0, 5: 0}

    def test_a_manual_correction_on_uncertain_audio_lends_its_number_to_that_voice(self):
        turns = ([_turn(k, 1, A) for k in range(3)] + [TurnObservation(3, 7, B, 4000, False),
                                                        TurnObservation(4, 0, B2, 4000, False)])
        result = reassign_turns(turns, threshold=0.6, protected_ids={7}, locked_keys={3})
        assert result[3] == result[4] == 7
        assert {result[k] for k in range(3)} == {1}

    def test_protected_speaker_keeps_its_number_and_lends_it_to_its_cluster(self):
        # Number 3 was named by the user while 1 is an earlier automatic split of the same voice.
        turns = ([_turn(0, 1, A), _turn(1, 2, B), _turn(2, 3, A2), _turn(3, 3, A), _turn(4, 1, A2)]
                 + [_turn(k, 2, B2) for k in range(5, 8)])
        result = reassign_turns(turns, threshold=0.6, protected_ids={3})
        assert result == {0: 3, 1: 1, 2: 3, 3: 3, 4: 3, 5: 1, 6: 1, 7: 1}

    def test_two_named_people_never_collapse_even_when_their_voices_cluster(self):
        turns = [_turn(0, 1, A), _turn(1, 2, A2), _turn(2, 1, A), _turn(3, 2, A2)]
        result = reassign_turns(turns, threshold=0.6, protected_ids={1, 2})
        assert result == {0: 1, 1: 2, 2: 1, 3: 2}

    def test_locked_turn_never_moves_and_anchors_its_number(self):
        turns = ([_turn(0, 1, A), _turn(1, 1, A2), _turn(2, 5, A)]
                 + [_turn(k, 2, B if k % 2 else B2) for k in range(3, 7)])
        result = reassign_turns(turns, threshold=0.6, protected_ids={5}, locked_keys={2})
        assert result[2] == 5
        assert result[0] == result[1] == 5  # the voice around the correction adopts the user's number
        assert {result[k] for k in range(3, 7)} == {1}

    def test_automatic_numbers_skip_those_taken_by_manual_identities(self):
        turns = [_turn(k, 4, A if k % 2 else A2) for k in range(0, 6, 2)] + [_turn(k, 1, B if k % 2 else B2) for k in range(1, 7, 2)]
        result = reassign_turns(turns, threshold=0.6, protected_ids={1})
        assert {result[k] for k in (1, 3, 5)} == {1}
        assert {result[k] for k in (0, 2, 4)} == {2}

    def test_speaker_cap_does_not_merge_acoustically_unrelated_groups(self):
        basis = np.eye(6, dtype=np.float32)
        turns = []
        key = 0
        for voice in range(6):
            for _ in range(3):
                turns.append(_turn(key, voice + 1, basis[voice], 4.0))
                key += 1
        assert len(set(reassign_turns(turns, threshold=0.6).values())) == 6
        result = reassign_turns(turns, threshold=0.6, max_speakers=3)
        assert len(set(result.values()) - {0}) == 3
        assert len([sid for sid in result.values() if sid == 0]) == 9
        for voice in range(6):
            assert len({result[k] for k in range(3 * voice, 3 * voice + 3)}) == 1

    def test_speaker_cap_folds_a_similar_voice_into_its_neighbour(self):
        near = _unit(1, 1.6, 0, 0)  # cos(A, near) ≈ 0.53: separate clusters, plausibly one person
        turns = [_turn(k, 1, A) for k in range(3)] + [_turn(k, 2, near, 3.0) for k in range(3, 6)]
        assert len(set(reassign_turns(turns, threshold=0.6).values())) == 2
        assert set(reassign_turns(turns, threshold=0.6, max_speakers=1).values()) == {1}

    def test_cap_cannot_remove_protected_identities(self):
        turns = [_turn(0, 5, A), _turn(1, 7, B), _turn(2, 8, C)]
        assert reassign_turns(turns, threshold=0.6, max_speakers=1, protected_ids={5, 7, 8}) == {0: 5, 1: 7, 2: 8}

    def test_live_recluster_keeps_a_short_second_voice_unless_they_match_at_threshold(self):
        # A has two turns (~16s) and B has one (~6.3s). Cosine is ~0.31, just
        # above DISTINCT_VOICE_SIMILARITY, so a non-live fold absorbs B.
        # A live meeting must keep the online split unless the voices reach
        # the cluster threshold (0.6). The same person split across numbers
        # at cosine >= 0.6 still folds.
        b_voice = _unit(0.31, (1.0 - 0.31 ** 2) ** 0.5, 0, 0)
        short = [
            _turn(0, 1, A, 8.0),
            _turn(1, 2, b_voice, 6.3),
            _turn(2, 1, A, 7.8),
        ]
        assert float(A @ b_voice) == pytest.approx(0.31, abs=1e-4)
        folded = reassign_turns(short, threshold=0.6)
        assert folded[0] == folded[1] == folded[2]
        kept = reassign_turns(short, threshold=0.6, live=True)
        assert kept[0] == kept[2] != kept[1]

        same_person = _unit(0.8, 0.6, 0, 0)
        assert float(A @ same_person) >= 0.6
        split = [
            _turn(0, 1, A, 8.0),
            _turn(1, 2, same_person, 6.0),
            _turn(2, 1, A2, 8.0),
        ]
        merged = reassign_turns(split, threshold=0.6, live=True)
        assert len(set(merged.values())) == 1


class TestFinalAssignments:
    @pytest.mark.parametrize("n", [2, 4])
    def test_loopback_recovers_repeated_long_voices_inside_a_single_number(self, n):
        # Within each voice cosine is nearly 1, across voices about 0.70,
        # as in the WASAPI playback of two long, clearly separated answers.
        vectors = [_unit(np.sqrt(0.7), *(np.sqrt(0.3) * row)) for row in np.eye(n)]
        turns = [
            TurnObservation(i, 1, v, 11000, i % 3 != 1)
            for i, v in enumerate(np.repeat(vectors, repeats=3, axis=0))
        ]
        session = SimpleNamespace(turns=turns, speaker_count=1, loopback=True)
        labels = final_assignments(session, 0.6, live=True)
        assert list(labels.values()) == [i + 1 for i in range(n) for _ in range(3)]
        assert set(final_assignments(session, 0.6).values()) == {1}
        session.loopback = False
        assert set(final_assignments(session, 0.6, live=True).values()) == {1}

    @pytest.mark.parametrize("similarity,seconds,clear", [(0.90, 11, True), (0.70, 2, True), (0.70, 11, False)])
    def test_loopback_does_not_split_a_voice_without_strong_independent_evidence(self, similarity, seconds, clear):
        other = _unit(similarity, np.sqrt(1 - similarity ** 2), 0, 0)
        turns = [_turn(k, 1, A, 10) for k in range(3)]
        turns += [TurnObservation(k, 1, other, seconds * 1000, clear) for k in (3, 4)]
        session = SimpleNamespace(turns=turns, speaker_count=1, loopback=True)
        assert set(final_assignments(session, 0.6, live=True).values()) == {1}

    @pytest.mark.parametrize("clear,expected", [(True, 2), (False, 1)])
    def test_two_unlearnable_long_turns_can_only_support_a_clear_returning_voice(self, clear, expected):
        other = _unit(0.7, np.sqrt(0.51), 0, 0)
        turns = [_turn(k, 1, A, 12) for k in range(3)]
        turns += [TurnObservation(k, 1, other, 11000, False) for k in (3, 4)]
        session = SimpleNamespace(turns=turns, speaker_count=1, loopback=True)
        assert set(final_assignments(session, 0.6, live=True).values()) == {1}
        turns.append(TurnObservation(5, 1, other, 12000, clear))
        assert list(final_assignments(session, 0.6, live=True).values()) == [1, 1, 1] + [expected] * 3

    def _session(self, speaker_count):
        turns = ([_turn(k, 1, A) for k in range(3)] + [_turn(k, 1, C, 3.0) for k in range(3, 6)]
                 + [TurnObservation(6, 0, A2, 2000, False), TurnObservation(-7, 1, A, 4000)])
        return SimpleNamespace(turns=turns, speaker_count=speaker_count)

    def test_a_single_voice_session_fills_unknowns_but_gains_no_new_people(self):
        result = final_assignments(self._session(1), 0.6)
        assert result == {0: 1, 1: 1, 2: 1, 3: 0, 4: 0, 5: 0, 6: 1}

    def test_sessions_with_several_voices_can_separate_them(self):
        result = final_assignments(self._session(2), 0.6)
        assert {result[k] for k in (0, 1, 2, 6)} == {1} and {result[k] for k in (3, 4, 5)} == {2}

    def test_nothing_keyed_means_nothing_to_do(self):
        assert final_assignments(SimpleNamespace(turns=[TurnObservation(-1, 1, A)], speaker_count=1), 0.6) == {}
        assert final_assignments(SimpleNamespace(speaker_count=2), 0.6) == {}

    def test_a_collapsed_profile_count_does_not_cap_a_meeting_that_heard_two_voices(self):
        b_voice = _unit(0.31, (1.0 - 0.31 ** 2) ** 0.5, 0, 0)
        turns = [
            _turn(0, 1, A, 8.0),
            _turn(1, 1, b_voice, 6.3),
            _turn(2, 1, A, 7.8),
            _turn(3, 1, b_voice, 6.3),
        ]
        collapsed = final_assignments(SimpleNamespace(turns=turns, speaker_count=1), 0.6)
        assert set(collapsed.values()) == {1}
        # A loopback meeting can miss the second voice online. Two recurring
        # acoustic groups must still survive the end-of-meeting pass.
        live = final_assignments(SimpleNamespace(turns=turns, speaker_count=1), 0.6, live=True)
        assert live[0] == live[2] != live[1] == live[3]
        recovered = final_assignments(
            SimpleNamespace(turns=turns, speaker_count=1, peak_speaker_count=2),
            0.6,
        )
        assert recovered[0] == recovered[2] != recovered[1] == recovered[3]


class TestSessionTurns:
    def test_manual_correction_preserves_original_acoustic_quality(self):
        session = MeetingSpeakerSession(threshold=0.55, keep_history=True)
        session.assign(A, sample_key=0, learnable=False)
        session.assign(A, sample_key=1)
        assert not session.turns[0].learnable and session.turns[1].learnable
        assert not session.confirm(0, 1)
        assert session.turns[0].speaker_id == 1 and not session.turns[0].learnable

    def test_session_records_every_keyed_turn_with_duration_and_manual_updates(self):
        session = MeetingSpeakerSession(threshold=0.55, keep_history=True)
        assert session.assign(A, "", start_ms=1000, end_ms=4000, sample_key=0) == 1
        assert session.assign(np.zeros(1, dtype=np.float32), "", start_ms=4000, end_ms=5000, sample_key=1) == 0
        assert session.assign(B, "", start_ms=5000, end_ms=9000, sample_key=2) == 2
        turns = session.turns
        assert [(t.key, t.speaker_id, t.duration_ms) for t in turns] == [(0, 1, 3000), (1, 0, 1000), (2, 2, 4000)]
        assert turns[1].vector is None and np.allclose(turns[0].vector, A)
        assert session.confirm(2, 7)
        assert [t.speaker_id for t in session.turns] == [1, 0, 7]
        session.reset()
        assert session.turns == []

    def test_turns_are_not_kept_without_history(self):
        session = MeetingSpeakerSession(threshold=0.55)
        session.assign(A, "", sample_key=0)
        assert session.turns == []


@pytest.mark.parametrize("n", [2, 7, 40])
def test_linkage_matches_brute_force_on_random_points(n):
    rng = np.random.default_rng(n)
    vectors = rng.normal(size=(n, 5)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    cut = 0.7
    labels = average_linkage_labels(vectors, cut)
    # Reference: naive average-linkage agglomeration.
    clusters = [[i] for i in range(n)]
    distance = 1.0 - vectors @ vectors.T
    while len(clusters) > 1:
        best = None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                d = float(np.mean([distance[a, b] for a in clusters[i] for b in clusters[j]]))
                if best is None or d < best[0]:
                    best = (d, i, j)
        if best[0] > cut:
            break
        _, i, j = best
        clusters[i].extend(clusters.pop(j))
    expected = np.zeros(n, dtype=int)
    for rank, members in enumerate(sorted(clusters, key=min)):
        expected[members] = rank
    assert labels.tolist() == expected.tolist()
