"""Hardware-free repro of the live-meeting speaker collapse (issue P0-1).

Feeds the four clips of ../media/manifest.json into MeetingSpeakerSession one
by one, the way a live meeting does, and runs the same incremental
re-clustering MeetingController.reconcile_live_speakers() triggers once three
keyed turns exist. Prints the speaker IDs after each step and the end-of-meeting
result, plus the CAM++ cosine similarity between the two voices.

Expected (correct): every line ends as A,B,A,B -> 1,2,1,2.
Observed on 3.0.15: after the third clip the live re-cluster folds B into A,
the session drops to one profile, and the final pass caps the meeting at one
speaker -> 1,1,1,1. Run from the repository root:

    py -3.10 docs/speaker-walkthrough-20261208/scripts/live_recluster_repro.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from sayink.audio_utils import resample_mono  # noqa: E402
from sayink.meeting_speakers import MeetingSpeakerSession, voice_sample_is_clear  # noqa: E402
from sayink.recognition_settings import aux_model_path  # noqa: E402
from sayink.speaker_clustering import bounded_final_assignments  # noqa: E402
from sayink.speaker_embedding import make_embedder  # noqa: E402
from sayink.speech_recognizer import AUX_MODEL_SPEAKER  # noqa: E402
from tools.asr_bench import load_wav  # noqa: E402
from tools.meeting_speaker_bench import load_manifest  # noqa: E402

LIVE_RECLUSTER_MIN_TURNS = 3  # mirrors sayink.meeting_session


def main() -> int:
    clips = load_manifest(Path(__file__).resolve().parents[1] / "media" / "manifest.json")
    embedder = make_embedder(aux_model_path(AUX_MODEL_SPEAKER), enabled=True)
    print("embedder", embedder.name, "cluster_threshold", embedder.cluster_threshold)
    session = MeetingSpeakerSession.for_embedder(embedder)
    vectors = []
    reclustered_at = -1
    for seq, clip in enumerate(clips):
        samples, rate = load_wav(clip["audio"])
        audio = resample_mono(samples, rate)
        vec = embedder(audio)
        vectors.append(vec)
        start = clip["start_ms"] + 1
        sid = session.assign(vec, clip["route"], start_ms=start,
                             end_ms=start + int(len(audio) / 16), sample_key=seq,
                             learnable=voice_sample_is_clear(audio))
        print(f"clip {seq} gold={clip['speaker']} online={sid} profiles={session.speaker_count}")
        keyed = [t for t in session.turns if t.key >= 0]
        if len(keyed) >= LIVE_RECLUSTER_MIN_TURNS and seq > reclustered_at:
            assignments = bounded_final_assignments(
                session, embedder.cluster_threshold, live=True,
            )
            session.apply_reassignments(assignments)
            reclustered_at = seq
            print(f"  live recluster -> {assignments} profiles={session.speaker_count}")
            if session.speaker_count < 2:
                print("RESULT FAIL (live recluster dropped a profile)")
                return 1
    final = bounded_final_assignments(session, embedder.cluster_threshold)
    print("final", final, "profiles", session.speaker_count)
    a = [v for v, c in zip(vectors, clips) if c["speaker"] == "A"]
    b = [v for v, c in zip(vectors, clips) if c["speaker"] == "B"]
    if a and b and a[0] is not None and b[0] is not None:
        na = np.mean([x / np.linalg.norm(x) for x in a], axis=0)
        nb = np.mean([x / np.linalg.norm(x) for x in b], axis=0)
        print("cosine(A centroid, B centroid) =", float(na @ nb / np.linalg.norm(na) / np.linalg.norm(nb)))
    expected = {0: 1, 1: 2, 2: 1, 3: 2}
    ok = final == expected and session.speaker_count >= 2
    print("RESULT", "PASS" if ok else "FAIL (speakers merged)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
