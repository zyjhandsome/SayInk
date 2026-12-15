"""Conservative, session-only speaker matching for meetings and continuous dictation.

Unknown (0) is intentional: a short or ambiguous observation must not teach
the matcher a wrong voice. No audio or voice profiles are written to disk.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

import numpy as np

from sayink.audio_utils import TARGET_SAMPLE_RATE
from sayink.speaker_clustering import (
    CROSS_ROUTE_MIN_SIMILARITY,
    TurnObservation,
    _subsample_evenly,
)
from sayink.speaker_session import SpeakerSession

MAX_PROFILE_SAMPLES = 12
MAX_RECENT_OBSERVATIONS = 512
MAX_RETAINED_TURNS = 2048
MAX_PENDING_CROSS_ROUTE = 8
MATCH_MARGIN = 0.08


def voice_sample_is_clear(audio: np.ndarray) -> bool:
    """Gate profile learning by duration, finite samples, level and clipping.

    This does not detect overlapping speech or prove that a clip is one person.
    At least one second of non-quiet frames is needed to update a profile.
    """
    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    frame = TARGET_SAMPLE_RATE // 50
    if samples.size < TARGET_SAMPLE_RATE or not np.all(np.isfinite(samples)):
        return False
    if np.mean(np.abs(samples) >= 0.99) > 0.02:
        return False
    frames = samples[:samples.size // frame * frame].reshape(-1, frame)
    levels = np.sqrt(np.mean(frames * frames, axis=1))
    return int(np.count_nonzero(levels >= 0.005)) >= 50


def _unit(vector: np.ndarray) -> np.ndarray | None:
    vec = np.asarray(vector, dtype=np.float32).reshape(-1)
    if not vec.size or not np.all(np.isfinite(vec)):
        return None
    norm = float(np.linalg.norm(vec))
    return vec / norm if np.isfinite(norm) and norm >= 1e-6 else None


@dataclass
class _Observation:
    speaker_id: int
    vector: np.ndarray | None
    route: str
    learnable: bool


class _Profile:
    def __init__(self, speaker_id: int, route: str):
        self.speaker_id = speaker_id
        self.route = route
        self.samples: OrderedDict[int, np.ndarray] = OrderedDict()
        self.confirmed: set[int] = set()

    def score(self, vector: np.ndarray) -> float:
        # Retain different clear voice states instead of averaging all of them
        # into a centroid which may resemble none of the original states.
        return max((float(sample @ vector) for sample in self.samples.values()), default=-1.0)

    def confirmed_score(self, vector: np.ndarray) -> float:
        return max((float(self.samples[key] @ vector) for key in self.confirmed if key in self.samples), default=-1.0)

    def centroid(self) -> np.ndarray | None:
        if not self.samples:
            return None
        stacked = np.stack(list(self.samples.values()), axis=0)
        return _unit(np.mean(stacked, axis=0))

    def can_absorb(self, vector: np.ndarray, *, centroid_floor: float, anchor_floor: float) -> bool:
        """Prevent gradual single-linkage bridge drift once a profile has >=2 samples."""
        if len(self.samples) < 2:
            return True
        if self.confirmed and self.confirmed_score(vector) >= centroid_floor:
            return True
        center = self.centroid()
        if center is not None and float(center @ vector) < centroid_floor:
            return False
        anchor = next(iter(self.samples.values()), None)
        if anchor is not None and float(anchor @ vector) < anchor_floor:
            return False
        return True

    def add(self, key: int, vector: np.ndarray, *, confirmed: bool = False) -> None:
        self.samples[key] = vector.copy()
        if confirmed:
            self.confirmed.add(key)
        if len(self.samples) <= MAX_PROFILE_SAMPLES:
            return
        # Preserve the first anchor and diverse voice states. Evict the most
        # redundant older sample; the newest confirmed observation stays.
        keys = list(self.samples)
        removable = [k for k in keys[1:-1] if k not in self.confirmed] or keys[1:-1]
        redundant = max(removable, key=lambda k: max(
            float(self.samples[k] @ self.samples[other]) for other in keys if other != k
        ))
        del self.samples[redundant]
        self.confirmed.discard(redundant)


class MeetingSpeakerSession(SpeakerSession):
    """Match reliable evidence; keep ambiguous and very short turns unknown.

    Meetings and continuous dictation share this policy: bounded multiple
    samples per speaker, with no learning from continuity guesses.
    Manual corrections can relabel recent clear observations by their real
    transcript sequence, including sparse sequences and repeated corrections.
    """

    def __init__(
        self,
        *,
        margin: float = MATCH_MARGIN,
        cross_route_matching: bool = True,
        loopback: bool = False,
        max_turns: int | None = MAX_RETAINED_TURNS,
        **kwargs,
    ):
        super().__init__(**kwargs)
        from sayink.speaker_turns import SpeakerTurnContext

        self.turn_context = SpeakerTurnContext()
        self._margin = max(0.0, float(margin))
        self._cross_route_matching = bool(cross_route_matching)
        self.loopback = loopback
        self._max_turns: int | None = None if max_turns is None else max(1, int(max_turns))
        self._profiles: dict[int, _Profile] = {}
        self._observations: OrderedDict[int, _Observation] = OrderedDict()
        self._pending_cross_route: dict[str, list[tuple[int, np.ndarray]]] = {}
        self._turns: list[TurnObservation] = []
        self._turn_index: dict[int, int] = {}
        self._serial = 0
        self._dimension = 0
        self._peak_speaker_count = 0

    @classmethod
    def for_embedder(
        cls,
        embedder,
        *,
        keep_history: bool = True,
        loopback: bool = False,
        max_turns: int | None = MAX_RETAINED_TURNS,
    ) -> "MeetingSpeakerSession":
        """The session the app runs for ``embedder``: its thresholds, the
        shared continuity gap and cross-route matching only for CAM++.

        Meetings, continuous dictation and every benchmark tool build their
        session here, so a tool cannot quietly score a different policy than
        the one users get.
        """
        from sayink.speaker_embedding import STICKY_GAP_MS

        return cls(
            threshold=embedder.threshold,
            keep_history=keep_history,
            cross_route_matching=embedder.name == "campplus",
            loopback=loopback and embedder.name == "campplus",
            sticky_threshold=embedder.sticky_threshold,
            sticky_gap_ms=STICKY_GAP_MS,
            max_turns=max_turns,
        )

    @property
    def max_turns(self) -> int | None:
        return self._max_turns

    @property
    def speaker_count(self) -> int:
        with self._lock:
            return len(self._profiles)

    @property
    def peak_speaker_count(self) -> int:
        """Most simultaneous voice profiles this meeting has learned.

        A live merge can drop ``speaker_count`` back to 1. The end-of-meeting
        cap must still remember that two learnable voices were heard.
        """
        with self._lock:
            return max(self._peak_speaker_count, len(self._profiles))

    def _remember_peak_locked(self) -> None:
        count = len(self._profiles)
        if count > self._peak_speaker_count:
            self._peak_speaker_count = count

    @property
    def confirmed(self) -> dict[int, int]:
        with self._lock:
            return {
                int(key): int(p.speaker_id)
                for p in self._profiles.values()
                for key in p.confirmed
            }

    @property
    def history(self) -> list[tuple[int, np.ndarray]]:
        with self._lock:
            return [(p.speaker_id, vector.copy()) for p in self._profiles.values()
                    for vector in p.samples.values()] if self._keep_history else []

    @property
    def turns(self) -> list[TurnObservation]:
        """Every assigned turn with its key, current number, vector and duration.

        Unlike ``history`` this is not limited to profile samples: unknown and
        non-learnable turns are included so the end-of-session pass can place
        them. Empty unless ``keep_history`` is on.
        """
        with self._lock:
            return list(self._turns)

    def reset(self) -> None:
        with self._lock:
            super().reset()
            self.turn_context.reset()
            self._profiles.clear()
            self._observations.clear()
            self._pending_cross_route.clear()
            self._turns.clear()
            self._turn_index.clear()
            self._serial = 0
            self._dimension = 0
            self._peak_speaker_count = 0

    def _evict_observations(self) -> None:
        if len(self._observations) <= MAX_RECENT_OBSERVATIONS:
            return
        protected_keys: set[int] = set()
        for prof in self._profiles.values():
            protected_keys.update(prof.confirmed)
        excess = len(self._observations) - MAX_RECENT_OBSERVATIONS
        for obs_key in list(self._observations):
            if excess <= 0:
                break
            if obs_key in protected_keys:
                continue
            del self._observations[obs_key]
            excess -= 1
        while len(self._observations) > MAX_RECENT_OBSERVATIONS:
            self._observations.popitem(last=False)

    def _evict_turns(self) -> None:
        cap = self._max_turns
        if cap is None or len(self._turns) <= cap:
            return
        keep_target = max(1, int(cap * 0.85)) if cap >= 32 else cap
        # First drop unkeyed (key < 0) turns from oldest first since end-of-session
        # reclustering only operates on keyed transcript rows (key >= 0).
        if any(t.key < 0 for t in self._turns):
            keyed_only = [t for t in self._turns if t.key >= 0]
            if len(keyed_only) >= keep_target:
                self._turns = keyed_only
            else:
                unkeyed = [t for t in self._turns if t.key < 0]
                keep_unkeyed = unkeyed[-(keep_target - len(keyed_only)) :]
                keep_unkeyed_keys = {t.key for t in keep_unkeyed}
                self._turns = [t for t in self._turns if t.key >= 0 or t.key in keep_unkeyed_keys]
            if len(self._turns) <= cap:
                self._turn_index = {t.key: idx for idx, t in enumerate(self._turns)}
                return

        confirmed_keys: set[int] = set()
        for prof in self._profiles.values():
            confirmed_keys.update(prof.confirmed)
        seen_speakers: set[int] = set()
        protected_indices: set[int] = set()
        for idx, turn in enumerate(self._turns):
            if turn.speaker_id > 0 and turn.speaker_id not in seen_speakers:
                seen_speakers.add(turn.speaker_id)
                protected_indices.add(idx)
            elif turn.key in confirmed_keys:
                protected_indices.add(idx)

        n = len(self._turns)
        recent_count = min(max(1, keep_target // 2), n)
        recent_start = n - recent_count
        protected_indices.update(range(recent_start, n))

        if len(protected_indices) >= keep_target:
            chosen = sorted(_subsample_evenly(sorted(protected_indices), cap))
        else:
            older_pool = [i for i in range(recent_start) if i not in protected_indices]
            extra_budget = keep_target - len(protected_indices)
            chosen_set = set(protected_indices)
            chosen_set.update(_subsample_evenly(older_pool, extra_budget))
            chosen = sorted(chosen_set)[:cap]

        self._turns = [self._turns[i] for i in chosen]
        self._turn_index = {t.key: idx for idx, t in enumerate(self._turns)}

    def assign(self, embedding: np.ndarray, route: str = "", *, start_ms: int = 0,
               end_ms: int = 0, sample_key: int | None = None, learnable: bool = True) -> int:
        with self._lock:
            vector = _unit(embedding)
            if vector is not None and self._dimension and vector.size != self._dimension:
                vector = None  # Never compare a fallback feature with a model embedding.
            if vector is not None and not self._dimension:
                self._dimension = vector.size
            route = route if route in ("mic", "system") else ""
            self._serial += 1
            key = int(sample_key) if sample_key is not None else -self._serial
            duration = int(end_ms - start_ms) if end_ms and end_ms >= start_ms >= 0 else 0
            speaker_id, train = self._choose(vector, route, start_ms, learnable, key=key, duration_ms=duration)
            if train and vector is not None:
                profile = self._profiles.setdefault(speaker_id, _Profile(speaker_id, route))
                profile.add(key, vector)
            self._observations[key] = _Observation(speaker_id, vector, route, bool(learnable))
            self._evict_observations()
            if self._keep_history:
                existing_idx = self._turn_index.get(key)
                prior_origin = 0
                if existing_idx is not None and 0 <= existing_idx < len(self._turns):
                    prior = self._turns[existing_idx]
                    prior_origin = int(prior.origin_speaker_id or prior.speaker_id or 0)
                origin = prior_origin if prior_origin > 0 else (int(speaker_id) if int(speaker_id) > 0 else 0)
                obs_turn = TurnObservation(
                    key,
                    speaker_id,
                    None if vector is None else vector.copy(),
                    duration,
                    bool(learnable),
                    route,
                    origin,
                )
                if existing_idx is not None and 0 <= existing_idx < len(self._turns):
                    self._turns[existing_idx] = obs_turn
                else:
                    self._turn_index[key] = len(self._turns)
                    self._turns.append(obs_turn)
                    self._evict_turns()
            # Uncertain turns break the continuity chain.
            self._last_id = speaker_id
            self._last_end_ms = int(end_ms or start_ms or 0)
            self._remember_peak_locked()
            return speaker_id

    def _effective_score(self, raw_score: float, profile: _Profile, route: str) -> float:
        penalty = max(0.0, self._route_threshold(profile, route) - self._threshold)
        return raw_score - penalty

    def _can_train_profile(self, profile: _Profile, vector: np.ndarray, route: str, raw_score: float, learnable: bool) -> bool:
        if not learnable or self._cross_route(profile, route):
            return False
        if raw_score < self._threshold + self._margin / 2:
            return False
        centroid_floor = max(0.0, self._threshold - self._margin)
        anchor_floor = (
            self._sticky_threshold
            if self._sticky_threshold is not None
            else max(0.0, self._threshold - 2 * self._margin)
        )
        return profile.can_absorb(vector, centroid_floor=centroid_floor, anchor_floor=anchor_floor)

    def _promote_or_buffer_cross_route(self, key: int, vector: np.ndarray, route: str) -> tuple[int, bool]:
        """Single weak cross-route hit abstains; recurring consistent clear voice on that route founds its own identity."""
        if not route:
            return 0, False
        bucket = self._pending_cross_route.setdefault(route, [])
        cohesion_bar = max(0.72, min(0.92, self._threshold + 0.12))
        match_idx = next(
            (
                idx
                for idx in range(len(bucket) - 1, -1, -1)
                if bucket[idx][1].size == vector.size and float(bucket[idx][1] @ vector) >= cohesion_bar
            ),
            None,
        )
        if match_idx is not None:
            if len(self._profiles) >= self._max_speakers:
                return 0, False
            prev_key, prev_vec = bucket.pop(match_idx)
            new_sid = self.reserve_speaker_id()
            profile = self._profiles.setdefault(new_sid, _Profile(new_sid, route))
            profile.add(prev_key, prev_vec)
            prev_obs = self._observations.get(prev_key)
            if prev_obs is not None:
                prev_obs.speaker_id = new_sid
            prev_turn_idx = self._turn_index.get(prev_key)
            if prev_turn_idx is not None and 0 <= prev_turn_idx < len(self._turns):
                t = self._turns[prev_turn_idx]
                self._turns[prev_turn_idx] = TurnObservation(
                    t.key,
                    new_sid,
                    t.vector,
                    t.duration_ms,
                    t.learnable,
                    t.route,
                    int(t.origin_speaker_id or t.speaker_id or new_sid),
                )
            return new_sid, True
        bucket.append((key, vector.copy()))
        if len(bucket) > MAX_PENDING_CROSS_ROUTE:
            del bucket[:-MAX_PENDING_CROSS_ROUTE]
        return 0, False

    def _choose(self, vector, route, start_ms, learnable, *, key: int = -1, duration_ms: int = 0) -> tuple[int, bool]:
        if vector is None:
            return 0, False
        # A capture lane is evidence about the recording, not an identity.
        # Consider all profiles so switching inputs cannot force an identical
        # voice into a new group, and conflicting lanes still compete.
        candidates = [
            (p.score(vector), p)
            for p in self._profiles.values()
            if self._cross_route_matching or not self._cross_route(p, route)
        ]
        raw_best = max((s for s, _p in candidates), default=-1.0)
        confirmed = sorted(
            ((p.confirmed_score(vector), p) for _score, p in candidates),
            key=lambda item: item[0],
            reverse=True,
        )
        if confirmed:
            confirmed_best, confirmed_profile = confirmed[0]
            confirmed_next = confirmed[1][0] if len(confirmed) > 1 else -1.0
            required = max(
                self._threshold + self._margin,
                self._route_threshold(confirmed_profile, route),
            )
            if confirmed_best >= required:
                if len(confirmed) > 1:
                    next_req = max(
                        self._threshold + self._margin,
                        self._route_threshold(confirmed[1][1], route),
                    )
                    if confirmed_next >= next_req and confirmed_best - confirmed_next < self._margin:
                        return 0, False
                if confirmed_best - confirmed_next >= self._margin and confirmed_best >= raw_best - self._margin / 2:
                    # Clear manual evidence takes precedence over a duplicate
                    # automatic group. Conflicting manual samples still abstain.
                    return confirmed_profile.speaker_id, bool(
                        learnable and not self._cross_route(confirmed_profile, route)
                    )

        eff_ranked = sorted(
            ((self._effective_score(raw, p, route), raw, p) for raw, p in candidates),
            key=lambda item: (item[0], item[1]),
            reverse=True,
        )
        eff_best, best, profile = eff_ranked[0] if eff_ranked else (-1.0, -1.0, None)
        eff_runner_up = eff_ranked[1][0] if len(eff_ranked) > 1 else -1.0
        eff_margin = eff_best - eff_runner_up
        required = max(
            self._threshold + (0.0 if learnable else self._margin),
            self._route_threshold(profile, route),
        )
        if profile is not None and best >= required:
            if eff_margin < self._margin:
                return 0, False
            # Cross-lane recognition alone does not teach a new recording
            # condition. A saved manual correction can explicitly link it.
            return profile.speaker_id, self._can_train_profile(profile, vector, route, best, learnable)
        if not learnable:
            return 0, False

        # On loopback, every remote voice shares one lane. A full verification
        # window of clear speech should meet the normal match bar on its own.
        from sayink.speaker_turns import VERIFY_CONTEXT_SEC

        full_turn = self.loopback and route != "mic" and duration_ms >= VERIFY_CONTEXT_SEC * 1000
        last_prof = self._profiles.get(self._last_id)
        if (
            last_prof is not None
            and not full_turn
            and not self._cross_route(last_prof, route)
            and self._sticky_threshold is not None
            and start_ms
            and self._last_end_ms
            and 0 <= start_ms - self._last_end_ms <= self._sticky_gap_ms
            and len(last_prof.samples) >= 2
        ):
            last_score = last_prof.score(vector)
            other_eff = max((es for es, _rs, p in eff_ranked if p.speaker_id != self._last_id), default=-1.0)
            if last_score >= self._sticky_threshold and last_score - other_eff >= self._margin:
                return last_prof.speaker_id, False

        # Only abstain on a cross-route candidate when it actually clears the
        # single-lane match threshold (never down in the [sticky, threshold)
        # band where distinct headphone/VoIP speakers routinely land); promote
        # once that voice recurs consistently on its own route.
        best_cross_raw, best_cross_prof = max(
            ((raw, p) for raw, p in candidates if self._cross_route(p, route)),
            key=lambda item: item[0],
            default=(-1.0, None),
        )
        if (
            best_cross_prof is not None
            and self._threshold <= best_cross_raw < self._route_threshold(best_cross_prof, route)
        ):
            return self._promote_or_buffer_cross_route(key, vector, route)

        uncertain_floor = self._sticky_threshold if self._sticky_threshold is not None else self._threshold - self._margin
        if eff_runner_up >= uncertain_floor and eff_margin < self._margin:
            return 0, False
        if len(self._profiles) >= self._max_speakers:
            return 0, False
        return self.reserve_speaker_id(), True

    @staticmethod
    def _cross_route(profile, route) -> bool:
        return bool(profile is not None and route and profile.route and route != profile.route)

    def _route_threshold(self, profile, route) -> float:
        if self._cross_route(profile, route):
            return max(CROSS_ROUTE_MIN_SIMILARITY, self._threshold + 2 * self._margin)
        return self._threshold

    def confirm(self, sample_key: int, speaker_id: int, *, manual: bool = True) -> bool:
        """Teach a successfully saved manual correction when evidence permits.

        Rebuild the original profile without this sample, so an incorrect
        automatic assignment does not keep influencing subsequent turns.
        """
        with self._lock:
            key = int(sample_key)
            observation = self._observations.get(key)
            if observation is None or speaker_id <= 0:
                return False
            for bucket in self._pending_cross_route.values():
                bucket[:] = [(k, v) for k, v in bucket if k != key]
            for sid, profile in list(self._profiles.items()):
                profile.samples.pop(key, None)
                profile.confirmed.discard(key)
                if not profile.samples:
                    del self._profiles[sid]
            observation.speaker_id = speaker_id
            turn_idx = self._turn_index.get(key)
            if turn_idx is not None and 0 <= turn_idx < len(self._turns):
                t = self._turns[turn_idx]
                self._turns[turn_idx] = TurnObservation(
                    t.key,
                    speaker_id,
                    t.vector,
                    t.duration_ms,
                    t.learnable,
                    t.route,
                    int(t.origin_speaker_id or t.speaker_id or speaker_id),
                )
            elif self._turns:
                self._turns = [
                    TurnObservation(
                        t.key,
                        speaker_id,
                        t.vector,
                        t.duration_ms,
                        t.learnable,
                        t.route,
                        int(t.origin_speaker_id or t.speaker_id or speaker_id),
                    )
                    if t.key == key
                    else t
                    for t in self._turns
                ]
            if next(reversed(self._observations)) == key:
                self._last_id = speaker_id
            if not observation.learnable or observation.vector is None:
                self._evict_observations()
                return False
            profile = self._profiles.setdefault(speaker_id, _Profile(speaker_id, observation.route))
            if profile.route and observation.route and profile.route != observation.route:
                profile.route = ""  # An explicit correction can link capture lanes.
            profile.add(key, observation.vector, confirmed=manual)
            self._evict_observations()
            self._next_id = max(self._next_id, speaker_id + 1)
            self._remember_peak_locked()
            return True

    def release(self, sample_key: int) -> None:
        """Drop a manual confirmation and return that turn to an unknown voice."""
        with self._lock:
            key = int(sample_key)
            observation = self._observations.get(key)
            for bucket in self._pending_cross_route.values():
                bucket[:] = [(k, v) for k, v in bucket if k != key]
            for sid, profile in list(self._profiles.items()):
                profile.samples.pop(key, None)
                profile.confirmed.discard(key)
                if not profile.samples:
                    del self._profiles[sid]
            if observation is not None:
                observation.speaker_id = 0
            turn_idx = self._turn_index.get(key)
            if turn_idx is not None and 0 <= turn_idx < len(self._turns):
                turn = self._turns[turn_idx]
                origin = int(turn.origin_speaker_id or turn.speaker_id or 0)
                self._turns[turn_idx] = TurnObservation(
                    turn.key, 0, turn.vector, turn.duration_ms, turn.learnable, turn.route, origin,
                )
            self._remember_peak_locked()

    def apply_reassignments(
        self,
        assignments: dict[int, int],
        *,
        protected_ids: set[int] | None = None,
        locked_keys: set[int] | None = None,
    ) -> int:
        """Synchronize live turn/observation speaker IDs and rebuild purified profiles."""
        if not assignments:
            return 0
        protected = {int(x) for x in (protected_ids or ()) if int(x) > 0}
        locked = {int(k) for k in (locked_keys or ())}
        with self._lock:
            prev_confirmed = {
                int(k)
                for prof in self._profiles.values()
                for k in prof.confirmed
            }
            preserved_protected = {
                int(sid): prof
                for sid, prof in self._profiles.items()
                if int(sid) in protected
            }
            changed = 0
            max_sid = 0
            resolved_keys: set[int] = set()
            new_turns: list[TurnObservation] = []
            for turn in self._turns:
                key = int(turn.key)
                cur_sid = int(turn.speaker_id)
                if (
                    key >= 0
                    and key in assignments
                    and key not in locked
                    and cur_sid not in protected
                ):
                    new_sid = int(assignments[key])
                else:
                    new_sid = cur_sid
                if new_sid > max_sid:
                    max_sid = new_sid
                if new_sid > 0:
                    resolved_keys.add(key)
                if new_sid != cur_sid:
                    changed += 1
                    origin = int(turn.origin_speaker_id or cur_sid or 0)
                    turn = TurnObservation(
                        key,
                        new_sid,
                        turn.vector,
                        turn.duration_ms,
                        turn.learnable,
                        turn.route,
                        origin if origin > 0 else new_sid,
                    )
                elif int(turn.origin_speaker_id or 0) <= 0 and cur_sid > 0:
                    turn = TurnObservation(
                        key,
                        cur_sid,
                        turn.vector,
                        turn.duration_ms,
                        turn.learnable,
                        turn.route,
                        cur_sid,
                    )
                new_turns.append(turn)

            for raw_key, raw_sid in assignments.items():
                key = int(raw_key)
                if key < 0 or key in locked:
                    continue
                obs = self._observations.get(key)
                if obs is None or int(obs.speaker_id) in protected:
                    continue
                target_sid = int(raw_sid)
                if target_sid > max_sid:
                    max_sid = target_sid
                if target_sid > 0:
                    resolved_keys.add(key)
                if obs.speaker_id != target_sid:
                    if key not in self._turn_index:
                        changed += 1
                    obs.speaker_id = target_sid

            self._turns = new_turns
            self._turn_index = {int(t.key): idx for idx, t in enumerate(self._turns)}
            if self._turns and int(self._turns[-1].key) >= 0:
                self._last_id = int(self._turns[-1].speaker_id)
            if max_sid > 0:
                self._next_id = max(self._next_id, max_sid + 1)
            if resolved_keys:
                for bucket in self._pending_cross_route.values():
                    bucket[:] = [(k, v) for k, v in bucket if k not in resolved_keys]

            rebuilt: dict[int, _Profile] = {}
            cross_confirmed: set[int] = set()
            source_rows = (
                [
                    (int(t.key), int(t.speaker_id), t.vector, bool(t.learnable), str(t.route or ""))
                    for t in self._turns
                ]
                if self._turns
                else [
                    (int(k), int(obs.speaker_id), obs.vector, bool(obs.learnable), str(obs.route or ""))
                    for k, obs in self._observations.items()
                ]
            )
            for key, sid, vec, learnable, route in source_rows:
                is_conf = key in prev_confirmed
                if sid <= 0 or vec is None or not (learnable or is_conf):
                    continue
                prof = rebuilt.get(sid)
                if prof is None:
                    prof = _Profile(sid, route)
                    rebuilt[sid] = prof
                elif not prof.route and route and sid not in cross_confirmed:
                    prof.route = route
                elif prof.route and route and prof.route != route:
                    if is_conf:
                        prof.route = ""
                        cross_confirmed.add(sid)
                    else:
                        continue
                # Rebuilding after a live pass must not promote a weak
                # continuity guess into a training sample of its own.
                if self.loopback and not is_conf and prof.samples and route != "mic":
                    if not self._can_train_profile(prof, vec, route, prof.score(vec), learnable):
                        continue
                prof.add(key, vec, confirmed=is_conf)
            for sid, old_prof in preserved_protected.items():
                if sid not in rebuilt:
                    rebuilt[sid] = old_prof
            self._restore_merged_origin_profiles(rebuilt, prev_confirmed)
            self._profiles = rebuilt
            self._remember_peak_locked()
            return changed

    def _restore_merged_origin_profiles(
        self,
        rebuilt: dict[int, _Profile],
        prev_confirmed: set[int],
    ) -> None:
        """Keep a pure profile for a voice whose turns were relabelled onto someone else.

        The assigned id can change during a live merge, but the original
        observations stay addressable so a later turn and the final clustering
        can split that voice back out instead of matching one mixed centroid.
        """
        grouped: dict[int, list[TurnObservation]] = {}
        for turn in self._turns:
            origin = int(turn.origin_speaker_id or 0)
            if origin <= 0 or origin == int(turn.speaker_id):
                continue
            if turn.vector is None or not (turn.learnable or int(turn.key) in prev_confirmed):
                continue
            grouped.setdefault(origin, []).append(turn)
        for origin, turns in grouped.items():
            if origin in rebuilt:
                continue
            profile = _Profile(origin, turns[0].route)
            crossed = False
            for turn in turns:
                route = str(turn.route or "")
                if not profile.route and route and not crossed:
                    profile.route = route
                elif profile.route and route and profile.route != route:
                    if int(turn.key) in prev_confirmed:
                        profile.route = ""
                        crossed = True
                    else:
                        continue
                profile.add(int(turn.key), turn.vector, confirmed=int(turn.key) in prev_confirmed)
            if profile.samples:
                rebuilt[origin] = profile
