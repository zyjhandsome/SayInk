import functools
import gc
import hashlib
import logging
import re
import shutil
import sys
import threading
from pathlib import Path
from typing import Callable

import numpy as np
from PyQt6.QtCore import QObject, pyqtSignal, QThread

from sayink.asr_repetition import (
    FILLER_REPEAT_MIN as _FILLER_REPEAT_MIN,
    REPEATED_ASR_UNIT as _REPEATED_ASR_UNIT,
    compress_asr_filler_loops as compress_asr_filler_loops,
    compress_asr_repetition_loops,
    has_phrase_loop as _has_phrase_loop,
    max_filler_repeat as _max_filler_repeat,
)
from sayink.audio_utils import MAX_SEGMENT_SEC, TARGET_SAMPLE_RATE, to_mono
from sayink.runtime_status import ModelLoadPhase
from sayink.speaker_turns import RecognizedTurn, analyze_turns
from sayink.vad_segmenter import CUT_SEARCH_SEC, QUIET_FLOOR_HIGH, QUIET_FLOOR_LOW, _cosine_falloff

log = logging.getLogger("SayInk")

SAMPLE_RATE = TARGET_SAMPLE_RATE

# Default STT model for new installs, config fallback, and release EXE bundling.
DEFAULT_MODEL_ID = "funasr-nano"

# Former app-wide defaults; upgraded to DEFAULT_MODEL_ID once (see config.py migration).
LEGACY_DEFAULT_MODEL_IDS = frozenset({"qwen3-asr-0.6b", "fireredasr2-ctc"})

# Removed from the engine catalog. Saved ids fall back on load (see
# config.py:_migrate_stt_model); matching downloaded folders listed in
# RETIRED_MODEL_DIR_NAMES are removed during normal startup cleanup.
RETIRED_MODEL_FALLBACKS = {
    "zipformer-ctc-zh": "sensevoice",
    "qwen3-asr-1.7b": "qwen3-asr-0.6b",
}
# Directory names of those retired downloads. Cleanup deletes only these
# exact folder names under a models root, never a still-registered model.
RETIRED_MODEL_DIR_NAMES = frozenset({
    "sherpa-onnx-zipformer-ctc-zh-int8-2025-07-03",
    "sherpa-onnx-qwen3-asr-1.7B-int8-2026-03-25",
})

# Qwen3-ASR may emit XML-style delimiters; FireRedASR2 emits <sil>, <zh>, etc.
_ASR_TAG_PATTERNS = (
    re.compile(r"</?\s*asr_text\s*/?\s*>", re.IGNORECASE),
    re.compile(r"<\s*asr_text\b[^>]*>", re.IGNORECASE),
    re.compile(r"</\s*asr_text\b[^>]*>", re.IGNORECASE),
    re.compile(r"<\s*/\s*asr_text\b[^>]*>", re.IGNORECASE),
)
# FireRedASR2 / sherpa meta tokens in tokens.txt: <sil>, <zh>, <en>, <|zh|>,
# <zh-CN>, … Only known marker words and language / locale codes are removed;
# a spoken HTML tag ("请把 <div> 改成 <span>") or comparison ("a<b 并且 c>d")
# is speech and stays.
_ASR_META_TOKEN_PATTERN = re.compile(r"<\s*/?\s*(\|?)([A-Za-z_][A-Za-z0-9_\-]*)\|?\s*/?\s*>")
_ASR_MARKER_WORDS = frozenset({
    "sil", "unk", "blank", "pad", "eos", "sos", "bos", "nospeech", "speech",
    "noise", "music", "laughter", "event", "asr_text", "withitn", "woitn",
})
# Bare <tag> language markers actually emitted by FireRedASR2 / sherpa tokens.txt
# without pipes. Ambiguous HTML/XML tag names like <tr>, <th>, <s>, <id>, <ms>,
# <br>, <it>, <de> are intentionally excluded here so polished/dictated markup
# survives intact (pipe-wrapped <|tr|> / <|id|> and hyphenated <tr-TR> / <id-ID>
# locale tags are still stripped).
_ASR_BARE_LANG_CODES = frozenset({
    "zh", "en", "ja", "ko", "yue", "cmn", "wuu", "nan", "hak",
    "jpn", "kor", "eng", "zho", "chi",
})
_ASR_LANG_CODES = frozenset({
    "zh", "en", "ja", "ko", "yue", "de", "fr", "es", "it", "pt", "ru", "ar", "hi",
    "th", "vi", "id", "ms", "tr", "nl", "pl", "sv", "uk", "cs", "ro", "hu", "el",
    "he", "fa", "ur", "bn", "ta", "te", "kn", "ml", "tl", "sw", "cmn", "wuu",
    "nan", "hak", "jpn", "kor", "eng", "zho", "chi",
})
_ASR_LANG_TAG_RE = re.compile(r"^[a-z]{2,3}(?:[-_][A-Za-z]{2,4})?$")
# Qwen3-ASR prefixes every decode with "language Chinese<asr_text>". Only a
# known language name that sits right before <asr_text> or directly against
# CJK speech is the marker; "the language English is…" stays.
_QWEN_LANGUAGE_NAMES = (
    "None", "Chinese", "English", "Cantonese", "Arabic", "German", "French",
    "Spanish", "Portuguese", "Indonesian", "Italian", "Korean", "Russian",
    "Thai", "Vietnamese", "Japanese", "Turkish", "Hindi", "Malay", "Dutch",
    "Swedish", "Danish", "Finnish", "Polish", "Czech", "Filipino", "Persian",
    "Greek", "Romanian", "Hungarian", "Macedonian",
)
_QWEN_LANGUAGE_PREFIX_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])language\s*(?:" + "|".join(_QWEN_LANGUAGE_NAMES) + r")"
    r"(?:\s*(?=<\s*asr_text)|(?=[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af])|\s*$)",
    re.IGNORECASE,
)


def _is_asr_meta_token(match: re.Match) -> bool:
    piped, word = match.group(1), match.group(2)
    if piped:
        # <|zh|>, <|HAPPY|>, <|withitn|>: SenseVoice / sherpa always pipe-wrap.
        return True
    lowered = word.lower()
    if lowered in _ASR_MARKER_WORDS:
        return True
    if "-" in word or "_" in word:
        base = re.split(r"[-_]", word)[0].lower()
        return base in _ASR_LANG_CODES and bool(_ASR_LANG_TAG_RE.match(word))
    return lowered in _ASR_BARE_LANG_CODES


def _strip_meta_tokens(text: str) -> tuple[str, bool]:
    stripped = False

    def _replace(match: re.Match) -> str:
        nonlocal stripped
        if _is_asr_meta_token(match):
            stripped = True
            return ""
        return match.group(0)

    return _ASR_META_TOKEN_PATTERN.sub(_replace, text), stripped
# Some decoded silence markers lose their angle brackets ("/sil", "/sil>").
# ASCII word/path boundaries keep /silver, /sil.txt and URLs intact; Chinese
# speech can follow the marker directly without a space.
_ASR_SIL_FRAGMENT_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_./\\:-])/sil(?![A-Za-z0-9_./\\:-])(?:[ \t]*>)?",
    re.IGNORECASE,
)


def _is_speech_char(ch: str) -> bool:
    # Multilingual models also emit Arabic, Cyrillic, Indic scripts, etc.
    return ch.isalnum()


def normalize_asr_output(text: str) -> str:
    """Remove ASR model wrapper / meta tokens from recognition text."""
    if not text:
        return ""
    cleaned = text
    stripped_tags = False
    if _QWEN_LANGUAGE_PREFIX_PATTERN.search(cleaned):
        stripped_tags = True
        cleaned = _QWEN_LANGUAGE_PREFIX_PATTERN.sub("", cleaned)
    for pattern in _ASR_TAG_PATTERNS:
        if pattern.search(cleaned):
            stripped_tags = True
        cleaned = pattern.sub("", cleaned)
    cleaned, stripped_meta = _strip_meta_tokens(cleaned)
    stripped_tags = stripped_tags or stripped_meta
    if _ASR_SIL_FRAGMENT_PATTERN.search(cleaned):
        stripped_tags = True
        cleaned = _ASR_SIL_FRAGMENT_PATTERN.sub("", cleaned)
    # Text alone cannot distinguish decoder hallucinations from deliberate
    # repetition or code-switching. Preserve spoken content; remove only the
    # known engine markers above. This also keeps normalization idempotent.
    cleaned = cleaned.strip()
    if stripped_tags:
        log.debug("已剥离 ASR 标签，清洗后长度: %d", len(cleaned))
    if cleaned and not any(_is_speech_char(ch) for ch in cleaned):
        return ""
    return cleaned


# Fun-ASR-Nano and Qwen3-ASR keep only the start of an utterance once audio
# exceeds the exported KV window (about 20s). Every live mode (hold-to-talk
# included) is already segmented at MAX_SPEECH_SEC by vad_segmenter, so this
# is a safety net for audio handed in whole (queued clips, tools, tests).
CONTEXT_LIMITED_LOADERS = frozenset({"funasr_nano", "qwen3_asr"})
CONTEXT_SLICE_SEC = MAX_SEGMENT_SEC
CONTEXT_SLICE_OVERLAP_SEC = 0.4


def slice_window_for_loader(loader: str) -> tuple[float, float] | None:
    """Return (slice_sec, overlap_sec) for models that truncate long audio."""
    if loader in CONTEXT_LIMITED_LOADERS:
        return (CONTEXT_SLICE_SEC, CONTEXT_SLICE_OVERLAP_SEC)
    return None


# A slice boundary moves back to the quietest 100 ms frame inside this window
# (a breath or syllable gap) instead of landing mid-word at exactly slice_sec.
# Same window as the segmenter's quiet cut; that one works on its per-block
# energy log, this one on raw samples, so the search itself is not shared.
SLICE_CUT_SEARCH_SEC = CUT_SEARCH_SEC
SLICE_CUT_FRAME_SEC = 0.1


def _quiet_boundary(audio: np.ndarray, end: int, sample_rate: int) -> int:
    frame = max(1, int(sample_rate * SLICE_CUT_FRAME_SEC))
    search = int(sample_rate * SLICE_CUT_SEARCH_SEC)
    start = max(0, end - search)
    if end - start < frame * 2:
        return end
    best_end = end
    best_rms: float | None = None
    frame_end = start + frame
    while frame_end <= end:
        piece = audio[frame_end - frame:frame_end]
        rms = float(np.sqrt(np.mean(np.square(piece)))) if piece.size else 0.0
        if best_rms is None or rms <= best_rms:
            best_rms = rms
            best_end = frame_end
        frame_end += frame
    return best_end


def plan_audio_slices(
    audio: np.ndarray,
    sample_rate: int,
    slice_sec: float,
    overlap_sec: float,
    *,
    cut_at_quiet: bool = True,
) -> list[np.ndarray]:
    """Split audio into slices no longer than slice_sec, overlapping slightly.

    With ``cut_at_quiet`` each boundary is pulled back to the quietest frame of
    the last SLICE_CUT_SEARCH_SEC so the joins fall between words.
    """
    if not (isinstance(audio, np.ndarray) and audio.dtype == np.float32 and audio.ndim == 1):
        audio = np.asanyarray(audio, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return []
    slice_len = max(1, int(round(slice_sec * sample_rate)))
    overlap = max(0, int(round(overlap_sec * sample_rate)))
    if overlap >= slice_len:
        overlap = max(0, slice_len // 5)
    if audio.size <= slice_len:
        return [audio]

    slices: list[np.ndarray] = []
    start = 0
    total = audio.size
    while start < total:
        end = min(total, start + slice_len)
        if cut_at_quiet and end < total:
            quiet = _quiet_boundary(audio, end, sample_rate)
            if quiet - start > overlap:
                end = quiet
        slices.append(audio[start:end])
        if end >= total:
            break
        next_start = end - overlap
        if next_start <= start:
            next_start = end
        start = next_start
    return slices


FUZZY_OVERLAP_MIN_CHARS = 6
# Numerals, ordinals, directional/temporal contrasts and negations must match
# verbatim in fuzzy overlap so parallel phrases like "2026年一月…" + "2026年二月…"
# or "第一阶段任务" + "第二阶段任务" are never treated as duplicate overlap.
_NO_FUZZY_MISMATCH_CHARS = frozenset(
    "0123456789零一二两三四五六七八九十壹贰叁肆伍陆柒捌玖拾"
    "甲乙丙丁戊己庚辛壬癸前后上下左右早晚初末男女是否不没无非"
)


def merge_slice_texts(parts: list[str], max_overlap_chars: int = 12) -> str:
    """Join slice transcripts, dropping a duplicated boundary from the overlap."""
    merged = ""
    for part in parts:
        piece = (part or "").strip()
        if not piece:
            continue
        if not merged:
            merged = piece
            continue
        limit = min(len(merged), len(piece), max_overlap_chars)
        cut = 0
        for size in range(limit, 0, -1):
            head = piece[:size]
            tail = merged[-size:]
            if head == tail:
                cut = size
                break
            # The overlap is decoded twice and the two passes rarely agree
            # letter for letter (两百个 / 两白个). Tolerate one mismatch per
            # five characters, but never across contrasting numerals/ordinals.
            if size >= FUZZY_OVERLAP_MIN_CHARS:
                diffs = [(a, b) for a, b in zip(head, tail, strict=True) if a != b]
                if (
                    len(diffs) <= size // 5
                    and not any(a in _NO_FUZZY_MISMATCH_CHARS or b in _NO_FUZZY_MISMATCH_CHARS for a, b in diffs)
                ):
                    cut = size
                    break
        merged += piece[cut:]
    return merged


def join_segment_texts(parts: list[str]) -> str:
    """Join transcripts of separate utterances (no shared audio, so nothing to
    de-duplicate); keep a space between Latin words on either side."""
    joined = ""
    for part in parts:
        piece = (part or "").strip()
        if not piece:
            continue
        if joined and joined[-1].isascii() and joined[-1].isalnum() and piece[0].isascii() and piece[0].isalnum():
            joined += " "
        joined += piece
    return joined


HF_URL = "https://huggingface.co"
HF_MIRROR_URL = "https://hf-mirror.com"
DOWNLOAD_SOURCE_AUTO = "auto"
DOWNLOAD_SOURCES = {
    DOWNLOAD_SOURCE_AUTO: (HF_URL, HF_MIRROR_URL),
    "huggingface": (HF_URL,),
    "hf-mirror": (HF_MIRROR_URL,),
}
DOWNLOAD_SOURCE_LABELS = (
    (DOWNLOAD_SOURCE_AUTO, "自动（官方优先，连不上换镜像）"),
    ("huggingface", "Hugging Face 官方"),
    ("hf-mirror", "hf-mirror 国内镜像"),
)


def download_endpoints(source: str) -> tuple[str, ...]:
    return DOWNLOAD_SOURCES.get(source or DOWNLOAD_SOURCE_AUTO, DOWNLOAD_SOURCES[DOWNLOAD_SOURCE_AUTO])

# ── Model Registry ────────────────────────────────────────────────
#
# ``supports`` lists the per-model knobs the meeting mode can use
# (docs/meeting-notes-design.md §5.8): "hotwords" (glossary injected into the
# decoder prompt) and "language" (lock the transcription language).
#
# ``revision`` pins downloads to one commit of ``hf_repo`` and ``sha256`` is
# checked for every file, so a later push to a (third-party) repository or a
# mirror serving other bytes cannot change what users install. Moving to a new
# upload means updating both.

SUPPORTS_HOTWORDS = "hotwords"
SUPPORTS_LANGUAGE = "language"

MODEL_REGISTRY = [
    {
        "id": "funasr-nano",
        "name": "Fun-ASR-Nano",
        "description": "默认。中/英/日与方言，支持热词和识别语言",
        "choice_note": "日常默认",
        "accuracy": 5,
        "speed": 2,
        "languages": "中/英/日/方言",
        "size_mb": 950,
        "loader": "funasr_nano",
        "hf_repo": "csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
        "dir_name": "sherpa-onnx-funasr-nano-int8-2025-12-30",
        "revision": "6f16bd378457e13f36ccf3910df9017f96c346fb",
        "sha256": {
            "encoder_adaptor.int8.onnx": "f36dea2e30fbc33b5db1d7a7265cc976c5e5586c77b042d5adb1ad27c72db422",
            "llm.int8.onnx": "dfbf9aa3be41bccc257587f151e15c63fbe1b549f2b517f5ccd5bdce3bf4322a",
            "embedding.int8.onnx": "95e61cd0c9c3b9543339a4cf973c95c116815e745ccc1e0285cbd81f76d18644",
            "Qwen3-0.6B/vocab.json": "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910",
            "Qwen3-0.6B/merges.txt": "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5",
            "Qwen3-0.6B/tokenizer.json": "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4",
        },
        "files": [
            "encoder_adaptor.int8.onnx",
            "llm.int8.onnx",
            "embedding.int8.onnx",
            "Qwen3-0.6B/vocab.json",
            "Qwen3-0.6B/merges.txt",
            "Qwen3-0.6B/tokenizer.json",
        ],
        "supports": (SUPPORTS_HOTWORDS, SUPPORTS_LANGUAGE),
    },
    {
        "id": "sensevoice",
        "name": "SenseVoice",
        "description": "更快。中/英/日/韩/粤，支持识别语言",
        "accuracy": 3,
        "speed": 5,
        "languages": "中/英/日/韩/粤",
        "size_mb": 230,
        "loader": "sense_voice",
        "hf_repo": "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        "dir_name": "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        "revision": "2365baeacb507f821a0c8120fcee3d484dba7a07",
        "sha256": {
            "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
            "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
        },
        "files": ["model.int8.onnx", "tokens.txt"],
        "supports": (SUPPORTS_LANGUAGE,),
    },
    {
        "id": "qwen3-asr-0.6b",
        "name": "Qwen3-ASR 0.6B",
        "description": "多语种，支持热词。0.6B 是参数规模，下载约 983 MB",
        "choice_note": "多语种",
        "accuracy": 4,
        "speed": 2,
        "languages": "中/英/多语种",
        "size_mb": 983,
        "loader": "qwen3_asr",
        "hf_repo": "csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        "dir_name": "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        "revision": "68818b2313fe77bd06f6a7c5068ff3ef59d02b8a",
        "sha256": {
            "conv_frontend.onnx": "d22dc4423e0940e49884e903d2ea2f7e5567c14fc1aed97e4e26d6b8f208ef9e",
            "encoder.int8.onnx": "60748d3e6744a57c9c91e1b17424a6c2990567e8adceb0783940c03ed98fa9d9",
            "decoder.int8.onnx": "4f6885be5959ae26af3089d38ee7972c5fafbeeb1cf8d5e76eab6d8b61ca5771",
            "tokenizer/vocab.json": "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910",
            "tokenizer/merges.txt": "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5",
            "tokenizer/tokenizer_config.json": "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c",
        },
        "files": [
            "conv_frontend.onnx",
            "encoder.int8.onnx",
            "decoder.int8.onnx",
            "tokenizer/vocab.json",
            "tokenizer/merges.txt",
            "tokenizer/tokenizer_config.json",
        ],
        "supports": (SUPPORTS_HOTWORDS,),
    },
    {
        "id": "fireredasr2-ctc",
        "name": "FireRedASR2",
        "description": "均衡速度的中文和方言候选（CTC）。适合和默认模型对比",
        "choice_note": "均衡 CTC",
        "accuracy": 4,
        "speed": 3,
        "languages": "中/英/方言",
        "size_mb": 740,
        "loader": "fire_red_asr_ctc",
        "hf_repo": "csukuangfj2/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25",
        "dir_name": "sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25",
        "revision": "423be1acfdc5d8aaa5a485fb6263fe4ea8570b06",
        "sha256": {
            "model.int8.onnx": "ca3dbabd82170110cc0b343c2890866d449984bc9cd92b9a18371ff80a81bb99",
            "tokens.txt": "1bc613de2112d257e61a349c3e72d1b1a9cf19c33d3ca954197ad2171e5ea07b",
        },
        "files": ["model.int8.onnx", "tokens.txt"],
    },
    {
        "id": "fireredasr2-aed",
        "name": "FireRedASR2 AED",
        "description": "较慢、更准的中文和方言候选（AED）。体积更大，确认需要更高精度再下载",
        "choice_note": "更准更慢",
        "accuracy": 4,
        "speed": 2,
        "languages": "中/英/方言",
        "size_mb": 1234,
        "loader": "fire_red_asr",
        "hf_repo": "csukuangfj2/sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26",
        "dir_name": "sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26",
        "revision": "374cff185e952c40fcf2f6da972a3b6cf340608d",
        "sha256": {
            "encoder.int8.onnx": "54048d66b6e8f3c80ea7ce95efe794587b0fd81d7271651d0decd3803852ae82",
            "decoder.int8.onnx": "b840ce7196ae4a14d05ae84bbf56082b6b61ccec5610fda907dddbcea37354ff",
            "tokens.txt": "1bc613de2112d257e61a349c3e72d1b1a9cf19c33d3ca954197ad2171e5ea07b",
        },
        "files": ["encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"],
    },
    {
        "id": "paraformer-zh",
        "name": "Paraformer 中文",
        "description": "小体积中英识别",
        "accuracy": 4,
        "speed": 4,
        "languages": "中/英",
        "size_mb": 240,
        "loader": "paraformer",
        "hf_repo": "csukuangfj/sherpa-onnx-paraformer-zh-2024-03-09",
        "dir_name": "sherpa-onnx-paraformer-zh-2024-03-09",
        "revision": "906992d326ebf0c5171cde675aa0902be9e5bc6c",
        "sha256": {
            "model.int8.onnx": "90bc03034ae1bef9575f8cc798cd1519c8be8aa9e8b458a033e32017ff4d584c",
            "tokens.txt": "6c0e3b35cece259829e6cb5b8d90d13db88f61ea3a2953d11898e4b2bfd7a2e2",
        },
        "files": ["model.int8.onnx", "tokens.txt"],
    },
    {
        "id": "paraformer-trilingual",
        "name": "Paraformer 三语",
        "description": "中英粤；需要粤语时再选",
        "accuracy": 4,
        "speed": 4,
        "languages": "中/英/粤",
        "size_mb": 240,
        "loader": "paraformer",
        "hf_repo": "csukuangfj/sherpa-onnx-paraformer-trilingual-zh-cantonese-en",
        "dir_name": "sherpa-onnx-paraformer-trilingual-zh-cantonese-en",
        "revision": "8d90151338178bb433354c9fb677bd3acb8023cd",
        "sha256": {
            "model.int8.onnx": "eb3cdd288f535cf73258f491cdd7d68ad5a00aee135c0bba4c0884ea8d926144",
            "tokens.txt": "8e4593d7a2eb2404ff82976b5494265e9a06283ca4d5e8605bf7b4fed557a492",
        },
        "files": ["model.int8.onnx", "tokens.txt"],
    },
]

# Auxiliary models used by the meeting mode (not speech recognizers; never
# offered as the STT model). They share the download / storage machinery.
AUX_MODEL_SPEAKER = "speaker-campplus"
AUX_MODEL_SILERO_VAD = "silero-vad"
AUX_MODEL_SPEAKER_ACTIVITY = "speaker-activity"
AUX_MODEL_REGISTRY = [
    {
        "id": AUX_MODEL_SPEAKER,
        "name": "说话人嵌入 CAM++",
        "description": "3D-Speaker CAM++ 中英声纹模型，持续转写与会议共用的说话人增强",
        "languages": "中/英",
        "size_mb": 28,
        "loader": "speaker_embedding",
        "hf_repo": "csukuangfj/speaker-embedding-models",
        "dir_name": "3dspeaker-campplus-zh-en",
        "revision": "0743f301363dec56491a490f6d6cbc9d67f9a3bf",
        "sha256": {
            "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx": "aa3cfc16963a10586a9393f5035d6d6b57e98d358b347f80c2a30bf4f00ceba2",
        },
        "files": ["3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"],
        "aux": True,
    },
    {
        "id": AUX_MODEL_SILERO_VAD,
        "name": "Silero VAD",
        "description": "神经网络语音活动检测，单次转写、持续转写与会议共用的断句能力",
        "languages": "通用",
        "size_mb": 2,
        "loader": "silero_vad",
        "hf_repo": "csukuangfj/vad",
        "dir_name": "silero-vad",
        "revision": "fba88cd2e921609e7675c3aaf51e0b9b295da4bc",
        "sha256": {
            "silero_vad.onnx": "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28",
        },
        "files": ["silero_vad.onnx"],
        "aux": True,
    },
    {
        "id": AUX_MODEL_SPEAKER_ACTIVITY,
        "name": "多人发言检测（实验性）",
        "description": "检测疑似重叠与未分开的多人发言，阻止这些片段训练单人声音档案；不分离声音",
        "languages": "通用",
        "size_mb": 2,
        "loader": "speaker_activity",
        "hf_repo": "csukuangfj/sherpa-onnx-pyannote-segmentation-3-0",
        "dir_name": "pyannote-segmentation-3-0",
        "revision": "340b52f1f5cd12d45a30fa284691417eaad2ff92",
        "sha256": {
            "model.int8.onnx": "10a438c2e0d90ed5f5da545cec2244d887315f6dbbbf1d3d564d00745b01952e",
            "LICENSE": "14d7016ad68e7394d6e6b78d96cc2ae431c905287b89674cfdf021e79e62b8ba",
        },
        "files": ["model.int8.onnx", "LICENSE"],
        "aux": True,
        # Shipped in both installers and enabled automatically where useful.
        # A missing copy degrades gracefully and can be downloaded later.
        "bundle": True,
    },
]


def get_model_info(model_id: str) -> dict | None:
    for m in MODEL_REGISTRY:
        if m["id"] == model_id:
            return m
    for m in AUX_MODEL_REGISTRY:
        if m["id"] == model_id:
            return m
    return None


def is_aux_model(model_id: str) -> bool:
    info = get_model_info(model_id)
    return bool(info and info.get("aux"))


def is_asr_model(model_id: str) -> bool:
    info = get_model_info(model_id)
    return bool(info and not info.get("aux"))


def model_supports(model_id: str, feature: str) -> bool:
    info = get_model_info(model_id)
    return bool(info and feature in info.get("supports", ()))


# Fun-ASR-Nano takes a language *name* that is spliced into its prompt
# (「语音转写：中文」); SenseVoice takes an ISO-ish code.
_FUNASR_NANO_LANGUAGE_NAMES = {"zh": "中文", "en": "英文", "ja": "日文", "yue": "粤语"}
_SENSE_VOICE_LANGUAGE_CODES = {"zh": "zh", "en": "en", "ja": "ja", "ko": "ko", "yue": "yue"}


def language_argument(model_id: str, language: str) -> str:
    """Translate a config language ('auto'/'zh'/'en'/…) to the loader's value;
    empty string when the model takes none or the language is 'auto'."""
    code = (language or "").strip().lower()
    if code in ("", "auto"):
        return ""
    info = get_model_info(model_id)
    if not info:
        return ""
    loader = info.get("loader", "")
    if loader == "funasr_nano":
        return _FUNASR_NANO_LANGUAGE_NAMES.get(code, "")
    if loader == "sense_voice":
        return _SENSE_VOICE_LANGUAGE_CODES.get(code, "")
    return ""


def effective_language(language: str) -> str:
    """The config language with 「auto」 resolved: Chinese first, for dictation
    and meetings alike (both must agree or a meeting start reloads the model)."""
    code = (language or "").strip().lower()
    return "zh" if code in ("", "auto") else code


MAX_HOTWORDS = 30
MAX_HOTWORD_CHARS = 20


def format_hotwords(glossary) -> str:
    """Glossary entries (``{"term": ..., "variants": [...]}`` or plain strings)
    → the comma-separated hotword string Fun-ASR-Nano / Qwen3-ASR expect.

    Only up to ``MAX_HOTWORDS`` (30) canonical terms go into the decoder so
    large personal glossaries (up to 500 entries) never overload hotword biasing
    or degrade CER; all entries still run through post-ASR variant replacement
    and English case restoration."""
    seen: list[str] = []
    for entry in glossary or ():
        term = entry.get("term", "") if isinstance(entry, dict) else entry
        # Commas separate hotwords; any other whitespace, including a newline
        # pasted into the file, would split one term across decoder lines.
        term = str(term or "").replace(",", " ").replace("，", " ")
        term = " ".join(term.split())
        if not term or len(term) > MAX_HOTWORD_CHARS or term in seen:
            continue
        seen.append(term)
        if len(seen) >= MAX_HOTWORDS:
            break
    return ",".join(seen)


@functools.lru_cache(maxsize=16)
def _compiled_glossary_case_rules(
    terms_tuple: tuple[str, ...],
) -> tuple[re.Pattern[str], dict[str, str]]:
    spelling: dict[str, str] = {}
    for term in terms_tuple:
        spelling.setdefault(term.lower(), term)
    alternatives = "|".join(re.escape(t) for t in sorted(spelling.values(), key=len, reverse=True))
    pattern = re.compile(
        rf"(?<![A-Za-z0-9])(?<![A-Za-z0-9][._-])(?:{alternatives})(?![A-Za-z0-9])(?![._-][A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern, spelling


def restore_glossary_case(text: str, glossary) -> str:
    """Spell glossary terms the way the glossary does.

    Some models only know one case for English (FireRedASR2 says ``GITHUB``),
    and models without hotword support never see the glossary at all. A whole
    word that matches a term case-insensitively takes the term's spelling;
    longer terms win, so ``code`` does not re-case ``Visual Studio Code``.
    """
    if not text:
        return text
    latin_terms: list[str] = []
    for entry in glossary or ():
        term = entry.get("term", "") if isinstance(entry, dict) else entry
        term = str(term or "").strip()
        if re.search(r"[A-Za-z]", term):
            latin_terms.append(term)
    if not latin_terms:
        return text
    pattern, spelling = _compiled_glossary_case_rules(tuple(latin_terms))
    return pattern.sub(lambda m: spelling.get(m.group(0).lower(), m.group(0)), text)


_custom_models_dir: Path | None = None


def set_models_dir(path: Path | str | None) -> bool:
    """Use ``path`` for models; ``None`` restores the default location.

    A configured folder that cannot be created (removed drive, revoked
    permission) must not take the whole app down at startup: the default
    directory is used instead and False is returned so the caller can tell
    the user. A plain string is accepted because settings store the folder
    as text.
    """
    global _custom_models_dir
    if not path:
        _custom_models_dir = None
        return True
    folder = Path(path)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("模型目录 %s 不可用，改用默认目录: %s", folder, exc)
        _custom_models_dir = None
        return False
    _custom_models_dir = folder
    return True


def model_dir_names() -> list[str]:
    """Folder names SayInk itself creates under the models directory."""
    return [info["dir_name"] for info in (*MODEL_REGISTRY, *AUX_MODEL_REGISTRY)]


def is_dir_writable(path: Path) -> bool:
    """Probe by writing a file: os.access ignores ACLs on Windows."""
    import tempfile

    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=str(path)):
            pass
        return True
    except OSError:
        return False


def user_models_dir() -> Path:
    from sayink.user_data import user_data_dir

    return user_data_dir() / "models"


def default_models_dir() -> Path:
    """Where downloads go when the user has not picked a folder.

    The installer puts the bundled model under Program Files, which a normal
    user cannot write; that copy is still found by _get_portable_model_dir.
    """
    if hasattr(sys, '_MEIPASS'):
        install_models = Path(sys._MEIPASS).parent / "models"
        if is_dir_writable(install_models):
            return install_models
    return user_models_dir()


def _get_models_dir() -> Path:
    if _custom_models_dir:
        return _custom_models_dir
    return default_models_dir()


def _portable_model_roots() -> list[Path]:
    """Directories that may hold a model shipped beside the program."""
    roots = []
    if hasattr(sys, "_MEIPASS"):
        roots.append(Path(sys._MEIPASS).parent / "models")
    roots.append(Path(__file__).resolve().parent.parent / "models")
    return roots


def _get_portable_model_dir(model_id: str) -> Path | None:
    """Look for a usable model next to the exe or the project root.

    ``exists()`` is not enough: a git-lfs pointer is a tiny text file with
    the right name, and treating it as downloaded skips the real download.
    """
    info = get_model_info(model_id)
    if not info:
        return None

    for root in _portable_model_roots():
        folder = root / info["dir_name"]
        if folder.is_dir() and all(_is_usable_model_file(folder / name) for name in info["files"]):
            return folder
    return None


def _model_location(model_id: str, info: dict) -> tuple[Path, bool]:
    """Return the active model directory and whether it is bundled."""
    # A folder the user chose is the only place to look, even when it is
    # empty. The copy beside the program is a fallback for the default location.
    if not _custom_models_dir:
        if model_id == AUX_MODEL_SILERO_VAD:
            # A repair writes a verified copy to the user directory. Use it
            # before an installation copy which may still be damaged.
            local = user_models_dir() / info["dir_name"]
            try:
                if local.is_dir() and not mismatched_model_files(info, local):
                    return local, False
            except OSError:
                pass  # A concurrent removal must not mask the bundled copy.
        portable = _get_portable_model_dir(model_id)
        if portable is not None:
            return portable, True
    return _get_models_dir() / info["dir_name"], False


def get_model_dir(model_id: str) -> Path:
    info = get_model_info(model_id)
    if not info:
        raise ValueError(f"未知模型: {model_id}")
    return _model_location(model_id, info)[0]


def model_file_url(endpoint: str, info: dict, filename: str) -> str:
    return f"{endpoint}/{info['hf_repo']}/resolve/{info['revision']}/{filename}"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mismatched_model_files(info: dict, folder: Path) -> list[str]:
    """Files of ``info`` under ``folder`` that are missing or differ from the pins."""
    return [
        name for name in info["files"]
        if not (folder / name).is_file() or file_sha256(folder / name) != info["sha256"][name]
    ]


_LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/"
_LFS_POINTER_MAX_BYTES = 1024


def _is_usable_model_file(path: Path) -> bool:
    """A real weight / token file, not a git-lfs pointer or an empty stub.

    A checkout without ``git lfs pull`` leaves ~130-byte pointer files where
    the models should be; treating those as 「已下载」 made CI pass on nothing.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size == 0:
        return False
    if size <= _LFS_POINTER_MAX_BYTES:
        try:
            with path.open("rb") as handle:
                head = handle.read(len(_LFS_POINTER_PREFIX))
        except OSError:
            return False
        if head == _LFS_POINTER_PREFIX:
            return False
    return True


def is_model_downloaded(model_id: str) -> bool:
    info = get_model_info(model_id)
    if not info:
        return False
    folder, bundled = _model_location(model_id, info)
    return bundled or all(_is_usable_model_file(folder / name) for name in info["files"])


def is_asr_model_downloaded(model_id: str) -> bool:
    return bool(model_id and not is_aux_model(model_id) and is_model_downloaded(model_id))


def get_downloaded_models() -> list[str]:
    return [m["id"] for m in MODEL_REGISTRY if is_asr_model_downloaded(m["id"])]


def resolve_startup_model_id(configured_id: str | None) -> str:
    """Choose which STT model to load at startup.

    Uses the saved config when that ASR model is on disk; otherwise prefers
    DEFAULT_MODEL_ID, then any other downloaded ASR model. Auxiliary or unknown
    model IDs fall back to DEFAULT_MODEL_ID when nothing is downloaded.
    """
    configured = (configured_id or "").strip() or DEFAULT_MODEL_ID

    if is_asr_model_downloaded(configured):
        return configured

    if configured != DEFAULT_MODEL_ID and is_asr_model_downloaded(DEFAULT_MODEL_ID):
        log.info("配置的模型 %s 不可用作语音识别或未下载，改用默认模型 %s", configured, DEFAULT_MODEL_ID)
        return DEFAULT_MODEL_ID

    downloaded = [mid for mid in get_downloaded_models() if not is_aux_model(mid)]
    if downloaded:
        fallback = downloaded[0]
        log.warning(
            "配置的模型 %s 未下载，暂时使用已下载模型 %s（请在设置中下载 %s）",
            configured,
            fallback,
            DEFAULT_MODEL_ID,
        )
        return fallback

    if is_aux_model(configured) or get_model_info(configured) is None:
        return DEFAULT_MODEL_ID
    return configured


def is_bundled_model(model_id: str) -> bool:
    """Whether the active copy is supplied beside the application."""
    info = get_model_info(model_id)
    return bool(info and _model_location(model_id, info)[1])


def delete_model(model_id: str) -> bool:
    # The bundled copy is not the user's download. An explicit models folder
    # is, so a portable copy elsewhere must not block deleting that folder.
    info = get_model_info(model_id)
    if not info:
        return False
    d, bundled = _model_location(model_id, info)
    if bundled or not d.exists():
        return False
    shutil.rmtree(d, ignore_errors=True)
    if d.exists():
        log.warning("模型目录未能完全删除（可能被占用或无权限）: %s", d)
        return False
    return True


def _iter_model_search_roots(extra_roots: list[Path] | None = None) -> list[Path]:
    roots: list[Path] = [user_models_dir(), _get_models_dir(), *_portable_model_roots()]
    if extra_roots:
        roots.extend(extra_roots)
    unique: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            resolved_root = root.resolve()
        except OSError:
            continue
        if resolved_root in seen or not resolved_root.is_dir():
            continue
        seen.add(resolved_root)
        unique.append(resolved_root)
    return unique


def has_retired_model_downloads(extra_roots: list[Path] | None = None) -> bool:
    """True when at least one retired model directory is still present under model roots."""
    for resolved_root in _iter_model_search_roots(extra_roots):
        for name in RETIRED_MODEL_DIR_NAMES:
            folder = resolved_root / name
            try:
                resolved = folder.resolve()
            except OSError:
                continue
            if resolved.parent == resolved_root and resolved.is_dir():
                return True
    return False


def has_active_asr_model_dirs(extra_roots: list[Path] | None = None) -> bool:
    """Require a complete, verified ASR replacement before destructive cleanup."""
    # During startup the configured custom root may not have been installed yet.
    roots = extra_roots or ([_custom_models_dir] if _custom_models_dir else _iter_model_search_roots())
    for root in roots:
        for info in MODEL_REGISTRY:
            folder = root / info["dir_name"]
            try:
                if not folder.is_dir() or folder.resolve().parent != root.resolve():
                    continue
                if info["files"] and not mismatched_model_files(info, folder):
                    return True
            except OSError:
                continue
    return False


def delete_retired_model_downloads(extra_roots: list[Path] | None = None) -> int:
    """Remove downloaded folders for models that left the catalog.

    Only a direct child whose name is in ``RETIRED_MODEL_DIR_NAMES`` is
    removed. Other downloads, including ones still in ``MODEL_REGISTRY``,
    stay. A missing folder is a no-op.
    """
    removed = 0
    for resolved_root in _iter_model_search_roots(extra_roots):
        for name in RETIRED_MODEL_DIR_NAMES:
            folder = resolved_root / name
            try:
                resolved = folder.resolve()
            except OSError:
                continue
            if resolved != folder or not resolved.is_dir():
                continue
            shutil.rmtree(resolved, ignore_errors=True)
            if resolved.exists():
                log.warning("下线模型目录未能完全删除（可能被占用或无权限）: %s", resolved)
                continue
            log.info("已删除下线模型目录: %s", resolved)
            removed += 1
    return removed


# ── Workers ───────────────────────────────────────────────────────

class _DownloadCancelled(Exception):
    pass


class IncompleteDownloadError(IOError):
    pass


class ChecksumMismatchError(IOError):
    pass


DOWNLOAD_FREE_MARGIN_BYTES = 64 * 1024 * 1024
_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)


def _format_download_error(exc: Exception) -> str:
    """Format network/filesystem exceptions into concise user-facing Chinese."""
    raw = str(exc or "").strip()
    raw = re.sub(r"^\s*下载失败\s*[:：]\s*", "", raw)
    if isinstance(exc, (IncompleteDownloadError, ChecksumMismatchError)) and raw:
        return raw
    import httpx

    if isinstance(exc, httpx.TimeoutException):
        return "网络连接超时，请检查网络后重试（已下载进度会自动保留）"
    if isinstance(exc, httpx.ConnectError):
        return "无法连接模型服务器，请检查网络连接或代理设置"
    if isinstance(exc, httpx.HTTPStatusError):
        code = getattr(exc.response, "status_code", 0)
        return f"服务器返回异常状态（HTTP {code}）"
    if isinstance(exc, httpx.HTTPError):
        return f"网络传输中断（{raw or '连接异常'}），重试可继续断点续传"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
        return "磁盘剩余空间不足，请清理空间或更换模型存储目录"
    return raw or "网络异常，请稍后重试"


class ModelDownloadWorker(QThread):
    """Downloads model files from HuggingFace (or a mirror) with HTTP Range resume."""
    progress = pyqtSignal(int)
    finished_ok = pyqtSignal(str)  # model_id
    error = pyqtSignal(str)

    def __init__(
        self,
        model_id: str,
        source: str = DOWNLOAD_SOURCE_AUTO,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._model_id = model_id
        self._endpoints = download_endpoints(source)
        self._cancelled = False
        self._last_emit_pct = -1
        self._expected_bytes = 0
        self._done_bytes = 0

    def cancel(self):
        """Set cancellation flag to stop download."""
        self._cancelled = True

    def _emit_pct(self, pct: int) -> None:
        if pct > self._last_emit_pct:
            self._last_emit_pct = pct
            self.progress.emit(pct)

    def _emit_progress(self, index: int, total_files: int, file_fraction: float, file_bytes: int) -> None:
        # One large decoder dominates the byte count, so equal per-file weights
        # would stall the bar for most of the download. size_mb is approximate:
        # cap below 100 until every file is in place.
        if self._expected_bytes > 0:
            pct = int((self._done_bytes + file_bytes) / self._expected_bytes * 100)
            self._emit_pct(min(pct, 99))
        else:
            self._emit_pct(int((index + file_fraction) / total_files * 100))

    @staticmethod
    def _hash_existing_file(path: Path):
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
                total += len(chunk)
        return digest, total

    def _download_file(
        self, url: str, target: Path, index: int, total_files: int, expected_sha256: str
    ) -> None:
        import httpx

        tmp_path = target.with_name(target.name + ".tmp")
        for attempt in range(2):
            existing_bytes = 0
            if tmp_path.is_file():
                try:
                    existing_bytes = tmp_path.stat().st_size
                except OSError:
                    existing_bytes = 0

            stream_kwargs: dict = {"timeout": 60.0, "follow_redirects": True}
            if existing_bytes > 0:
                stream_kwargs["headers"] = {"Range": f"bytes={existing_bytes}-"}

            try:
                with httpx.stream("GET", url, **stream_kwargs) as resp:
                    status_code = int(getattr(resp, "status_code", 200) or 200)
                    if status_code == 416 and existing_bytes > 0 and attempt == 0:
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                        continue
                    resp.raise_for_status()

                    resuming = status_code == 206 and existing_bytes > 0
                    if resuming:
                        digest, downloaded = self._hash_existing_file(tmp_path)
                        cr_match = _CONTENT_RANGE_TOTAL_RE.search(
                            str(resp.headers.get("content-range", "") or "")
                        )
                        if cr_match:
                            total = int(cr_match.group(1))
                        else:
                            part_len = int(resp.headers.get("content-length", 0) or 0)
                            total = (downloaded + part_len) if part_len > 0 else 0
                        mode = "ab"
                    else:
                        digest = hashlib.sha256()
                        downloaded = 0
                        total = int(resp.headers.get("content-length", 0) or 0)
                        mode = "wb"

                    with open(tmp_path, mode) as f:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                            if self._cancelled:
                                raise _DownloadCancelled()
                            if not chunk:
                                continue
                            f.write(chunk)
                            digest.update(chunk)
                            downloaded += len(chunk)
                            fraction = downloaded / total if total > 0 else 0.0
                            self._emit_progress(index, total_files, fraction, downloaded)

                if total > 0 and downloaded != total:
                    raise IncompleteDownloadError(
                        f"{target.name} 不完整（{downloaded} / {total} 字节）"
                    )
                if downloaded == 0:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    raise IncompleteDownloadError(f"{target.name} 为空文件")
                if digest.hexdigest() != expected_sha256:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    if resuming and attempt == 0:
                        log.warning("断点续传文件 %s 校验不一致，清理后重新完整下载", target.name)
                        continue
                    raise ChecksumMismatchError(f"{target.name} 校验失败：内容与固定版本不一致")
                tmp_path.replace(target)
                return
            except _DownloadCancelled:
                raise

    def _check_free_space(self, model_dir: Path, info: dict) -> str | None:
        if self._expected_bytes <= 0:
            return None
        already_on_disk = 0
        for filename in info.get("files", ()):
            target = model_dir / filename
            tmp_path = target.with_name(target.name + ".tmp")
            try:
                if target.is_file() and _is_usable_model_file(target):
                    already_on_disk += target.stat().st_size
                elif tmp_path.is_file():
                    already_on_disk += tmp_path.stat().st_size
            except OSError:
                pass
        needed = max(0, self._expected_bytes - already_on_disk) + DOWNLOAD_FREE_MARGIN_BYTES
        try:
            free = int(shutil.disk_usage(model_dir).free)
        except OSError:
            return None
        if free < needed:
            need_mb = max(1, (needed + 1024 * 1024 - 1) // (1024 * 1024))
            free_mb = free // (1024 * 1024)
            return f"磁盘剩余空间不足（至少需要约 {need_mb} MB，当前可用 {free_mb} MB）"
        return None

    def run(self):
        try:
            info = get_model_info(self._model_id)
            if not info:
                self.error.emit(f"未知模型：{self._model_id}")
                return

            # Silero's download action is also its repair action. With the
            # default location, install the replacement in user storage.
            if self._model_id == AUX_MODEL_SILERO_VAD and not _custom_models_dir:
                model_dir = user_models_dir() / info["dir_name"]
            else:
                model_dir = _get_models_dir() / info["dir_name"]
            model_dir.mkdir(parents=True, exist_ok=True)

            files = info["files"]
            total_files = len(files)
            self._expected_bytes = int(info.get("size_mb") or 0) * 1024 * 1024

            space_err = self._check_free_space(model_dir, info)
            if space_err:
                log.error("模型下载前空间检查未通过: %s", space_err)
                self.error.emit(space_err)
                return

            for i, filename in enumerate(files):
                if self._cancelled:
                    raise _DownloadCancelled()

                target = model_dir / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    # Keep a leftover only when it is byte-for-byte the pinned
                    # file. An empty stub, git-lfs pointer or truncated earlier
                    # download used to be "kept", so every retry re-failed with
                    # 「模型文件不完整」 without a single network call.
                    if (
                        _is_usable_model_file(target)
                        and file_sha256(target) == info["sha256"][filename]
                    ):
                        self._done_bytes += target.stat().st_size
                        self._emit_progress(i, total_files, 1.0, 0)
                        continue
                    log.warning("模型文件 %s 已存在但校验不通过，重新下载", target.name)
                    # Keep the old file until the verified download replaces it.

                last_err: Exception | None = None
                for endpoint in self._endpoints:
                    url = model_file_url(endpoint, info, filename)
                    log.info("下载: %s", url)
                    try:
                        self._download_file(url, target, i, total_files, info["sha256"][filename])
                        self._done_bytes += target.stat().st_size
                        last_err = None
                        break
                    except _DownloadCancelled:
                        raise
                    except Exception as e:
                        last_err = e
                        log.warning("从 %s 下载失败: %s", endpoint, e)
                if last_err is not None:
                    raise last_err

            if self._cancelled:
                raise _DownloadCancelled()

            if is_model_downloaded(self._model_id):
                log.info("模型下载完成: %s", info["name"])
                self._emit_pct(100)
                self.finished_ok.emit(self._model_id)
            else:
                self.error.emit("模型文件不完整，请重试")

        except _DownloadCancelled:
            log.info("模型下载已取消")
            self.error.emit("下载已取消")
        except Exception as e:
            log.error("模型下载失败: %s", e)
            detail = _format_download_error(e)
            hint = "" if len(self._endpoints) > 1 else "；可在「下载源」改用其他来源"
            self.error.emit(f"下载失败：{detail}{hint}")


def _create_recognizer(model_id: str, num_threads: int, *, hotwords: str = "", language: str = ""):
    """Create a sherpa_onnx.OfflineRecognizer for the given model.

    ``hotwords`` / ``language`` are applied only to loaders that take them
    (see ``supports`` in the registry); ``language`` is already the loader's
    own value (see :func:`language_argument`).
    """
    import sherpa_onnx

    info = get_model_info(model_id)
    if not info or info.get("aux"):
        raise ValueError(f"未知模型: {model_id}")

    model_dir = get_model_dir(model_id)
    loader = info["loader"]

    if loader == "sense_voice":
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_dir / "model.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            num_threads=num_threads,
            language=language,
            use_itn=True,
            debug=False,
        )
    elif loader == "paraformer":
        return sherpa_onnx.OfflineRecognizer.from_paraformer(
            paraformer=str(model_dir / "model.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            num_threads=num_threads,
            debug=False,
        )
    elif loader == "fire_red_asr_ctc":
        return sherpa_onnx.OfflineRecognizer.from_fire_red_asr_ctc(
            model=str(model_dir / "model.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            num_threads=num_threads,
            debug=False,
        )
    elif loader == "fire_red_asr":
        return sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            num_threads=num_threads,
            debug=False,
        )
    elif loader == "qwen3_asr":
        return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
            conv_frontend=str(model_dir / "conv_frontend.onnx"),
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            tokenizer=str(model_dir / "tokenizer"),
            num_threads=num_threads,
            hotwords=hotwords,
            debug=False,
        )
    elif loader == "funasr_nano":
        return sherpa_onnx.OfflineRecognizer.from_funasr_nano(
            encoder_adaptor=str(model_dir / "encoder_adaptor.int8.onnx"),
            llm=str(model_dir / "llm.int8.onnx"),
            embedding=str(model_dir / "embedding.int8.onnx"),
            tokenizer=str(model_dir / "Qwen3-0.6B"),
            num_threads=num_threads,
            language=language,
            hotwords=hotwords,
            debug=False,
        )
    else:
        raise ValueError(f"不支持的 loader: {loader}")


# (model_id, num_threads, hotwords, language): what a loaded recognizer was built from.
LoadTarget = tuple[str, int, str, str]


def _corrupt_model_hint(model_id: str) -> str:
    """Zero-startup-cost integrity check run ONLY after a model load fails."""
    try:
        info = get_model_info(model_id)
        if not info or "sha256" not in info:
            return ""
        folder = get_model_dir(model_id)
        if not folder.is_dir() or not any((folder / name).exists() for name in info.get("files", ())):
            return ""
        bad = mismatched_model_files(info, folder)
        if not bad:
            return ""
        preview = "、".join(bad[:3])
        if len(bad) > 3:
            preview += f" 等 {len(bad)} 个文件"
        return f"检测到模型文件损坏或不完整：{preview}；请在「设置 → 引擎」重新下载该模型"
    except Exception:
        return ""


class ModelLoadWorker(QThread):
    """Loads an ASR model in a background thread."""
    loaded = pyqtSignal(object)
    error = pyqtSignal(str)

    def __init__(
        self,
        model_id: str,
        num_threads: int = 4,
        *,
        hotwords: str = "",
        language: str = "",
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._model_id = model_id
        self._num_threads = num_threads
        self._hotwords = hotwords
        self._language = language
        self._wait_lock: threading.Lock | None = None

    def run(self):
        try:
            if self._wait_lock is not None:
                with self._wait_lock:
                    gc.collect()
            info = get_model_info(self._model_id)
            name = info["name"] if info else self._model_id
            log.info("正在加载语音识别模型 (%s)...", name)
            recognizer = _create_recognizer(
                self._model_id, self._num_threads,
                hotwords=self._hotwords, language=self._language,
            )
            log.info("语音识别模型加载完成: %s", name)
            self.loaded.emit(recognizer)
        except Exception as e:
            hint = _corrupt_model_hint(self._model_id)
            detail = f"{e}（{hint}）" if hint else str(e)
            log.error("模型加载失败: %s", detail)
            self.error.emit(f"模型加载失败: {detail}")


def short_retry_audio(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> np.ndarray | None:
    """Prepare one bounded retry for an empty short utterance.

    Remove long quiet edges while retaining 120 ms of context and add quiet
    padding for tiny clips. Never amplify noise, retry silence or loop retries.
    """
    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    frame = max(1, int(sample_rate * 0.02))
    if not frame <= samples.size <= sample_rate * 8 or not np.all(np.isfinite(samples)):
        return None
    blocks = samples[:samples.size // frame * frame].reshape(-1, frame)
    levels = np.sqrt(np.mean(blocks * blocks, axis=1))
    threshold = max(0.005, min(0.015, float(levels.max()) * 0.1))
    voiced = np.flatnonzero(levels >= threshold)
    if voiced.size < 5:
        return None
    margin = int(sample_rate * 0.12)
    start = max(0, int(voiced[0]) * frame - margin)
    stop = min(samples.size, (int(voiced[-1]) + 1) * frame + margin)
    clip = samples[start:stop]
    padding = max(int(sample_rate * 0.2), (sample_rate - clip.size + 1) // 2)
    return np.pad(clip, (padding, padding))


ASR_SILENCE_TRIM_MIN_CLIP_SEC = 2.0
ASR_SILENCE_TRIM_TRIGGER_SEC = 0.8
ASR_LEADING_KEEP_SEC = 0.3
ASR_TRAILING_KEEP_SEC = 0.5
_NORMAL_SPEECH_RMS = 0.008
_MIN_NORMAL_SPEECH_FRAMES = 5  # 100 ms in 20 ms frames


def finish_slice_texts(parts: list[str]) -> str:
    """Join slice transcripts, then collapse any stuck loop that crosses the join."""
    if not parts:
        return ""
    merged = parts[0] if len(parts) == 1 else merge_slice_texts(parts)
    return compress_asr_repetition_loops(merged)


def _repetition_overflow(text: str, samples: int, sample_rate: int) -> bool:
    """Retry when text is longer than the audio can carry and a phrase loops.

    Ordinary emphasis and repeated instructions fit under this budget. Intra-clause
    phrase and filler loops below the length budget are caught by :func:`_has_phrase_loop`.
    """
    core = "".join(ch for ch in text if ch.isalnum())
    if len(core) <= 15 * samples / sample_rate + 20:
        return False
    return any(not match.group(1).isdigit() for match in _REPEATED_ASR_UNIT.finditer(core))


def _should_retry_repetition(text: str, samples: int, sample_rate: int) -> bool:
    if _repetition_overflow(text, samples, sample_rate):
        return True
    return _has_phrase_loop(text)


def _accept_repetition_retry(
    original: str,
    candidate: str,
    samples: int,
    sample_rate: int,
    *,
    raw_candidate: str | None = None,
) -> bool:
    """Keep a second pass only when it fits the audio and improves on the loop."""
    if not candidate:
        return False
    budget = 15 * samples / sample_rate + 20
    size = sum(ch.isalnum() for ch in candidate)
    if size > budget:
        return False
    original_run = _max_filler_repeat(original)
    if original_run >= _FILLER_REPEAT_MIN and _max_filler_repeat(candidate) >= original_run:
        return False
    if _has_phrase_loop(candidate):
        return False
    if _repetition_overflow(original, samples, sample_rate):
        core_cand = "".join(ch for ch in candidate if ch.isalnum())
        if any(not m.group(1).isdigit() for m in _REPEATED_ASR_UNIT.finditer(core_cand)):
            return False
    if raw_candidate is not None and _has_phrase_loop(raw_candidate):
        raw_cand_size = sum(ch.isalnum() for ch in raw_candidate)
        if raw_cand_size > budget:
            collapsed_orig_size = sum(ch.isalnum() for ch in compress_asr_repetition_loops(original))
            if size <= collapsed_orig_size:
                return False
    return True


def trim_asr_excess_silence(
    audio: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    *,
    noise_floor: float | None = None,
) -> np.ndarray:
    """Trim multi-second leading/trailing dead air or isolated click tails for ASR only.

    Headset pauses with faint breath or comfort noise can keep neural VAD open
    for seconds after the last syllable, inviting autoregressive decoders
    (Fun-ASR-Nano / Qwen3-ASR) to loop on the tail. Short clips (<= 2 s),
    normal <= 0.8 s pauses, and soft trailing syllables (>= 40 ms) stay intact.
    """
    samples = np.asarray(audio, dtype=np.float32)
    if samples.ndim != 1:
        samples = samples.reshape(-1)
    min_clip = int(sample_rate * ASR_SILENCE_TRIM_MIN_CLIP_SEC)
    frame = max(1, sample_rate // 50)
    if samples.size <= min_clip or samples.size < frame * 20 or not np.all(np.isfinite(samples)):
        return audio
    n_frames = samples.size // frame
    levels = np.sqrt(np.mean(samples[:n_frames * frame].reshape(n_frames, frame) ** 2, axis=1))
    p15, p95 = (float(v) for v in np.percentile(levels, [15, 95]))
    if p95 < 0.0004:
        return audio
    seg_floor = noise_floor if noise_floor is not None else getattr(audio, "noise_floor", None)
    base_floor = max(p15, float(seg_floor)) if seg_floor is not None else p15
    if p95 < base_floor * 1.8:
        return audio
    threshold = min(
        p95 * 0.5,
        max(0.00035, base_floor * 2.2, min(0.002, p95 * 0.05)),
    )
    active = levels >= threshold
    sustained = active[:-1] & active[1:]
    voiced_pairs = np.flatnonzero(sustained)
    if voiced_pairs.size == 0:
        return audio
    first_frame = int(voiced_pairs[0])
    last_frame = int(voiced_pairs[-1]) + 1
    lead_samples = first_frame * frame
    voiced_stop = (last_frame + 1) * frame
    trail_samples = samples.size - voiced_stop
    trigger = int(sample_rate * ASR_SILENCE_TRIM_TRIGGER_SEC)
    start = max(0, lead_samples - int(sample_rate * ASR_LEADING_KEEP_SEC)) if lead_samples > trigger else 0
    stop = (
        min(samples.size, voiced_stop + int(sample_rate * ASR_TRAILING_KEEP_SEC))
        if trail_samples > trigger
        else samples.size
    )
    if start == 0 and stop == samples.size:
        return audio
    if stop - start < int(sample_rate * 0.5):
        return audio
    return samples[start:stop]


def prepare_quiet_asr_audio(
    audio: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    *,
    assume_speech: bool | None = False,
    noise_floor: float | None = None,
) -> np.ndarray:
    """Raise clearly modulated, quiet speech without another native decode.

    This only affects ASR input; raw recording and speaker embeddings stay
    unchanged. Near silence, steady hum and normal-volume clips are untouched.
    When ``assume_speech is None`` (dynamic adaptive mode), maximum gain and
    modulation floor scale smoothly with the real-time ambient noise floor.
    """
    samples = np.asarray(audio, dtype=np.float32)
    frame = max(1, sample_rate // 50)
    if samples.size < frame * 10 or not np.all(np.isfinite(samples)):
        return samples
    levels = np.sqrt(np.mean(samples[:samples.size // frame * frame].reshape(-1, frame) ** 2, axis=1))
    # A short normal-volume utterance followed by a long quiet breath/headset
    # tail can pull the 90th percentile below 0.008; never whisper-boost a clip
    # that already carries >= 100 ms of normal-loudness speech.
    if int(np.count_nonzero(levels >= _NORMAL_SPEECH_RMS)) >= _MIN_NORMAL_SPEECH_FRAMES:
        return samples
    low, high = (float(v) for v in np.percentile(levels, [20, 90]))
    if assume_speech is True:
        if not 0.00005 <= high < 0.008:
            return samples
        max_gain = 32.0
        noise_cap = 32.0
    elif assume_speech is False:
        if not 0.0005 <= high < 0.008:
            return samples
        if high < max(low * 4.0, 0.0005):
            return samples
        max_gain = 8.0
        noise_cap = 8.0
    else:
        seg_floor = noise_floor if noise_floor is not None else getattr(audio, "noise_floor", None)
        eff_floor = max(low, float(seg_floor)) if seg_floor is not None else low
        q = _cosine_falloff(eff_floor, QUIET_FLOOR_LOW, QUIET_FLOOR_HIGH)
        min_high = 0.0005 - (0.0005 - 0.00008) * q
        if not min_high <= high < 0.008:
            return samples
        min_ratio = 4.0 - (4.0 - 2.2) * q
        if high < max(low * min_ratio, eff_floor * 2.0, min_high):
            return samples
        max_gain = 8.0 + (32.0 - 8.0) * q
        noise_cap = 0.012 / max(eff_floor, 1e-6)
    gain = min(
        max_gain,
        noise_cap,
        0.02 / high,
        0.9 / max(float(np.max(np.abs(samples))), 1e-8),
    )
    return samples * np.float32(gain) if gain > 1.2 else samples


def decode_asr_slice(
    recognizer,
    audio: np.ndarray,
    *,
    sample_rate: int = SAMPLE_RATE,
    retry_empty: bool = False,
    cancelled=None,
    quiet_speech: bool | None = False,
    noise_floor: float | None = None,
) -> str:
    """The same normalized, bounded decode policy for the app and benchmark."""
    seg_floor = noise_floor if noise_floor is not None else getattr(audio, "noise_floor", None)
    working_audio = trim_asr_excess_silence(audio, sample_rate, noise_floor=seg_floor)
    prepared_audio = prepare_quiet_asr_audio(
        working_audio, sample_rate, assume_speech=quiet_speech, noise_floor=seg_floor
    )

    def decode_prepared(waveform):
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, waveform)
        recognizer.decode_stream(stream)
        return normalize_asr_output(stream.result.text)

    text = decode_prepared(prepared_audio)
    if _should_retry_repetition(text, len(working_audio), sample_rate) and not (cancelled and cancelled()):
        # Ask the acoustics again, with bounded shorter context, instead of
        # assuming a repeated phrase was not actually spoken. Both halves
        # cover the entire working clip, sharing only a small seam, and reuse
        # the whole-clip gain decision so a quiet tail half is never boosted 32x.
        middle = len(prepared_audio) // 2
        margin = min(int(sample_rate * 0.2), middle // 2)
        pieces = [prepared_audio[:middle + margin], prepared_audio[middle - margin:]]
        try:
            parts = []
            aborted = False
            for piece in pieces:
                if cancelled and cancelled():
                    aborted = True
                    break
                parts.append(decode_prepared(piece))
            if not aborted and len(parts) == len(pieces):
                raw_merged = merge_slice_texts(parts)
                candidate = compress_asr_repetition_loops(raw_merged)
                if _accept_repetition_retry(
                    text,
                    candidate,
                    len(working_audio),
                    sample_rate,
                    raw_candidate=raw_merged,
                ):
                    text = candidate
                    log.info("异常重复片段已用完整音频分两片重新识别")
        except Exception as exc:
            log.warning("异常重复重识别失败，保留首次文字: %s", exc)
    elif not text and retry_empty and not (cancelled is not None and cancelled()):
        already_boosted = quiet_speech is True or quiet_speech is None
        retry_source = prepared_audio if already_boosted else working_audio
        retry = short_retry_audio(retry_source, sample_rate)
        if retry is not None:
            try:
                log.info("短句识别为空，使用保留上下文的音频重试一次")
                retry_wav = (
                    retry
                    if already_boosted
                    else prepare_quiet_asr_audio(
                        retry, sample_rate, assume_speech=quiet_speech, noise_floor=seg_floor
                    )
                )
                text = decode_prepared(retry_wav)
            except Exception as exc:
                log.warning("短句重试失败，保留首次识别结果: %s", exc)
    collapsed = compress_asr_repetition_loops(text)
    if collapsed != text:
        log.info("已收起识别结果里过长的异常重复")
    return collapsed


class TranscribeWorker(QThread):
    """Runs transcription in a background thread."""
    result_ready = pyqtSignal(str)
    partial_ready = pyqtSignal(str)
    error = pyqtSignal(str)
    meeting_ready = pyqtSignal(object)

    def __init__(
        self,
        recognizer,
        audio_data: np.ndarray,
        *,
        max_slice_sec: float | None = None,
        overlap_sec: float = CONTEXT_SLICE_OVERLAP_SEC,
        retry_empty: bool = False,
        turn_analyzer=None,
        on_audio_progress: Callable[[int, int], None] | None = None,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._recognizer = recognizer
        self._audio_data = audio_data
        self._cancelled = False
        self._max_slice_sec = max_slice_sec
        self._overlap_sec = overlap_sec
        self._retry_empty = retry_empty
        self._turn_analyzer = turn_analyzer
        self._on_audio_progress = on_audio_progress
        self.native_lock = None
        self.quiet_speech: bool | None = None
        self._segment_noise_floor: float | None = getattr(audio_data, "noise_floor", None)
        self._external_cancelled = None
        self._blocking_active = False
        self._blocking_done = threading.Event()
        self._blocking_done.set()

    def _is_cancelled(self) -> bool:
        if self._cancelled:
            return True
        ext = self._external_cancelled
        return bool(ext is not None and ext())

    def cancel(self):
        """Set cancellation flag."""
        self._cancelled = True

    def isRunning(self) -> bool:
        return self._blocking_active or super().isRunning()

    def wait(self, msecs: int = -1) -> bool:
        if self._blocking_active:
            timeout = None if msecs is None or msecs < 0 else msecs / 1000.0
            return self._blocking_done.wait(timeout)
        return super().wait(msecs) if msecs is not None and msecs >= 0 else super().wait()

    def _decode_slice(self, audio: np.ndarray) -> str:
        from sayink.asr_context import decode_owned_context
        if not self._is_cancelled() and (len(getattr(audio, "prefix", ())) or len(getattr(audio, "suffix", ()))):
            try:
                text = decode_owned_context(
                    self._recognizer,
                    audio,
                    normalize_asr_output,
                    prepare=lambda window: prepare_quiet_asr_audio(
                        window,
                        assume_speech=self.quiet_speech,
                        noise_floor=self._segment_noise_floor,
                    ),
                )
                if text is not None:
                    return text
            except Exception as exc:
                log.warning("跨段时间对齐不可用，识别原始片段: %s", exc)
        if self._is_cancelled():
            return ""
        return decode_asr_slice(
            self._recognizer,
            audio,
            retry_empty=self._retry_empty,
            cancelled=self._is_cancelled,
            quiet_speech=self.quiet_speech,
            noise_floor=self._segment_noise_floor,
        )

    def run(self):
        try:
            if self.native_lock is None:
                self._run_locked()
                return
            while not self._is_cancelled():
                if self.native_lock.acquire(timeout=0.1):
                    try:
                        self._run_locked()
                    finally:
                        self._recognizer = None
                        self._audio_data = np.zeros(0, dtype=np.float32)
                        self.native_lock.release()
                    return
        finally:
            self._recognizer = None
            self._audio_data = np.zeros(0, dtype=np.float32)

    def _run_locked(self):
        if self._is_cancelled():
            return

        try:
            from sayink.asr_context import with_context
            self._segment_noise_floor = getattr(self._audio_data, "noise_floor", self._segment_noise_floor)
            raw_audio = self._audio_data
            prefix = getattr(raw_audio, "prefix", None)
            suffix = getattr(raw_audio, "suffix", None)
            mono = to_mono(raw_audio) if raw_audio.ndim > 1 else raw_audio
            audio = with_context(mono, prefix, suffix)

            # 验证音频数据有效性
            if audio.size == 0 or not np.all(np.isfinite(audio)):
                self.error.emit("音频数据无效")
                return

            log.info("开始识别 (%.1f 秒音频)...", len(audio) / SAMPLE_RATE)
            if self._turn_analyzer is not None:
                self._run_meeting(audio)
                return
            if self._max_slice_sec and audio.size > int(self._max_slice_sec * SAMPLE_RATE):
                pieces = plan_audio_slices(
                    audio, SAMPLE_RATE, self._max_slice_sec, self._overlap_sec
                )
            else:
                pieces = [audio]

            texts: list[str] = []
            for index, piece in enumerate(pieces, start=1):
                if self._is_cancelled():
                    return
                if len(pieces) > 1:
                    log.info(
                        "识别分段 %d/%d (%.1f 秒)",
                        index,
                        len(pieces),
                        len(piece) / SAMPLE_RATE,
                    )
                texts.append(self._decode_slice(piece))
                merged = finish_slice_texts(texts)
                if merged:
                    self.partial_ready.emit(merged)

            if self._is_cancelled():
                return

            text = finish_slice_texts(texts)
            log.debug("识别结果长度: %d 字符", len(text))
            self.result_ready.emit(text)

        except Exception as e:
            log.error("识别失败: %s", e)
            self.error.emit(f"识别失败：{e}")

    def _report_audio_progress(self, done: int, total: int) -> None:
        callback = self._on_audio_progress
        if callback is None or total <= 0:
            return
        callback(max(0, min(int(total), int(done))), int(total))

    def _run_meeting(self, audio: np.ndarray) -> None:
        self._report_audio_progress(0, len(audio))
        turns = analyze_turns(audio, self._turn_analyzer, cancelled=self._is_cancelled)
        if self._is_cancelled():
            return
        results = []
        for turn in turns:
            if self._is_cancelled():
                return
            part = audio[turn.start:turn.stop]
            from sayink.asr_context import with_context
            part = with_context(part, audio.prefix if turn.start == 0 else None,
                                 audio.suffix if turn.stop == len(audio) else None)
            pieces = (plan_audio_slices(part, SAMPLE_RATE, self._max_slice_sec, self._overlap_sec)
                      if self._max_slice_sec and len(part) > int(self._max_slice_sec * SAMPLE_RATE) else [part])
            texts = []
            covered = int(turn.start)
            for piece in pieces:
                if self._is_cancelled():
                    return
                texts.append(self._decode_slice(piece))
                covered = min(int(turn.stop), covered + int(len(piece)))
                self._report_audio_progress(covered, len(audio))
            text = finish_slice_texts(texts)
            results.append(RecognizedTurn(turn.start, turn.stop, text, turn.embedding, turn.learnable, turn.review))
            self._report_audio_progress(int(turn.stop), len(audio))
            preview = join_segment_texts([t.text for t in results])
            if preview:
                self.partial_ready.emit(preview)
        if not self._is_cancelled():
            self.meeting_ready.emit(results)


# ── Main Recognizer ──────────────────────────────────────────────

WARM_SWAP_RAM_MULTIPLIER = 2.2


def available_physical_ram_bytes() -> int | None:
    """Return available physical RAM in bytes on Windows, or ``None`` if unknown."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_uint32),
                ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        fn = ctypes.windll.kernel32.GlobalMemoryStatusEx
        if hasattr(fn, "argtypes"):
            fn.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
            fn.restype = ctypes.c_int
        if not fn(ctypes.byref(stat)):
            return None
        return int(stat.ullAvailPhys)
    except Exception:
        return None


def has_ram_for_warm_swap(model_id: str) -> bool:
    """True when physical RAM can hold both the resident and replacement decoders."""
    avail = available_physical_ram_bytes()
    if avail is None:
        return True
    info = get_model_info(model_id)
    size_mb = int(info.get("size_mb", 0) or 0) if info else 0
    if size_mb <= 0:
        return True
    required = int(WARM_SWAP_RAM_MULTIPLIER * size_mb * 1024 * 1024)
    return avail >= required


class SpeechRecognizer(QObject):
    """Offline speech recognizer supporting multiple sherpa-onnx models."""
    supports_prefetch = True
    final_result = pyqtSignal(str)
    meeting_result = pyqtSignal(object)
    partial_result = pyqtSignal(str)
    error = pyqtSignal(str)
    ready = pyqtSignal()
    # (ModelLoadPhase, human-readable message)
    model_load_progress = pyqtSignal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._recognizer = None
        self._current_worker = None
        self._load_worker = None
        self._reload_after_current = False
        self._loaded_target: LoadTarget | None = None
        self._silent_reload = False
        self._last_ready_silent = False
        self._is_ready = False
        self._model_id = ""
        self._num_threads = 4
        self._hotwords = ""
        self._language = ""
        # Monotonic request id: results from superseded/cancelled workers are
        # ignored instead of force-terminating C++/ONNX threads (see SD-05).
        self._request_seq = 0
        self._active_seq = 0
        self._workers: list[TranscribeWorker] = []
        self._blocking_workers: list[TranscribeWorker] = []
        self._blocking_lock = threading.Lock()
        self._decode_lock = threading.Lock()
        self.quiet_speech: bool | None = None

    def _target(self) -> LoadTarget:
        return (self._model_id, self._num_threads, self._hotwords, self._language)

    @staticmethod
    def _non_hotword_target(target: LoadTarget) -> tuple[str, int, str]:
        return (target[0], target[1], target[3])

    def _load_worker_running(self) -> bool:
        return self._load_worker is not None and self._load_worker.isRunning()

    def _effective_loaded_target(self) -> LoadTarget | None:
        if not self._is_ready or self._recognizer is None:
            return None
        if self._loaded_target is not None:
            return self._loaded_target
        return self._target()

    def _is_hotword_only_change(self, wanted: LoadTarget) -> bool:
        loaded = self._effective_loaded_target()
        if loaded is None or wanted == loaded:
            return False
        return self._non_hotword_target(wanted) == self._non_hotword_target(loaded)

    def _can_warm_swap_hotwords(self, wanted: LoadTarget) -> bool:
        if not self._is_hotword_only_change(wanted):
            return False
        return has_ram_for_warm_swap(wanted[0])

    def configure(
        self,
        model_id: str,
        num_threads: int = 4,
        *,
        hotwords: str = "",
        language: str = "",
    ):
        """Load ``model_id``; ``hotwords`` / ``language`` are silently dropped
        for models that do not take them (so the same call works for all)."""
        if not model_id:
            log.warning("未选择语音模型")
            return

        if not model_supports(model_id, SUPPORTS_HOTWORDS):
            hotwords = ""
        if not model_supports(model_id, SUPPORTS_LANGUAGE):
            language = ""
        language = language_argument(model_id, language) if language else ""
        if not model_id or is_aux_model(model_id):
            log.warning("拒绝将非语音识别模型配置为识别引擎: %s", model_id)
            return
        wanted: LoadTarget = (model_id, num_threads, hotwords or "", language)

        loaded = self._effective_loaded_target()
        if self._loaded_target is None and loaded is not None:
            self._loaded_target = loaded

        if wanted == loaded:
            # Matches the resident recognizer (including reverting hotwords back
            # to the currently loaded target while a warm hot-swap is running).
            self._model_id, self._num_threads, self._hotwords, self._language = wanted
            self._reload_after_current = False
            log.debug("语音模型已驻留内存，跳过重复加载: %s", model_id)
            return

        if wanted == self._target() and self._load_worker_running():
            log.debug("语音模型正在加载中，跳过重复请求: %s", model_id)
            return

        self._model_id, self._num_threads, self._hotwords, self._language = wanted

        if is_asr_model_downloaded(model_id):
            self._load_model()
        else:
            log.warning("语音模型 %s 未下载", model_id)

    def _load_model(self):
        wanted = self._target()
        silent = self._can_warm_swap_hotwords(wanted)
        if self._load_worker_running():
            # A load thread cannot be interrupted; load the newer choice after it.
            self._reload_after_current = True
            if not silent and (self._silent_reload or self._is_ready):
                # Non-hotword fields changed (or RAM is too low for warm-swap)
                # mid warm-swap: degrade immediately to a visible blocking load
                # and release the resident decoder so peak RAM stays bounded.
                info = get_model_info(self._model_id)
                name = info["name"] if info else self._model_id
                self._silent_reload = False
                self._last_ready_silent = False
                self._is_ready = False
                self.cancel_current()
                old_rec = self._recognizer
                self._recognizer = None
                self._loaded_target = None
                del old_rec
                gc.collect()
                self.model_load_progress.emit(ModelLoadPhase.LOADING, f"正在加载 {name}…")
            return

        info = get_model_info(self._model_id)
        name = info["name"] if info else self._model_id
        self._reload_after_current = False
        if silent:
            self._silent_reload = True
            log.info("正在后台静默刷新语音模型热词 (%s)...", name)
        else:
            if self._is_hotword_only_change(wanted):
                log.info("可用物理内存不足，先释放当前语音模型再重新加载热词 (%s)...", name)
            self._silent_reload = False
            self._last_ready_silent = False
            self._is_ready = False
            self.cancel_current()
            old_rec = self._recognizer
            self._recognizer = None
            self._loaded_target = None
            del old_rec
            gc.collect()
            self.model_load_progress.emit(ModelLoadPhase.LOADING, f"正在加载 {name}…")
        worker = ModelLoadWorker(
            self._model_id, self._num_threads,
            hotwords=self._hotwords, language=self._language,
        )
        if not silent:
            worker._wait_lock = self._decode_lock
        target = self._target()
        worker.loaded.connect(lambda rec, t=target: self._on_model_loaded(rec, t))
        worker.error.connect(lambda msg, t=target: self._on_model_load_error(msg, t))
        worker.finished.connect(self._on_load_worker_finished)
        self._load_worker = worker
        worker.start()

    def _is_current_target(self, target: LoadTarget | None) -> bool:
        return target is None or target == self._target()

    def _on_model_loaded(self, recognizer, target: LoadTarget | None = None):
        if not self._is_current_target(target):
            log.info("丢弃已过时的模型加载结果: %s", target[0])
            del recognizer
            gc.collect()
            return
        was_silent = self._silent_reload
        self._silent_reload = False
        self._last_ready_silent = was_silent
        resolved_target = target if target is not None else self._target()
        with self._decode_lock:
            old_rec = self._recognizer
            self._recognizer = recognizer
            self._loaded_target = resolved_target
            self._is_ready = True
        if old_rec is not None and old_rec is not recognizer:
            del old_rec
            gc.collect()
        if not was_silent:
            self.model_load_progress.emit(ModelLoadPhase.READY, "模型已就绪")
        self.ready.emit()

    def _on_model_load_error(self, msg: str, target: LoadTarget | None = None):
        if not self._is_current_target(target):
            log.info("忽略已过时的模型加载错误: %s", msg)
            return
        if self._silent_reload and self._recognizer is not None and self._is_ready:
            log.warning("后台刷新热词失败，保留当前已就绪的语音模型: %s", msg)
            self._silent_reload = False
            if not self._reload_after_current and self._loaded_target is not None:
                self._model_id, self._num_threads, self._hotwords, self._language = self._loaded_target
            return
        self._silent_reload = False
        self._is_ready = False
        # The App handles a failed load from this one signal; no separate error.
        self.model_load_progress.emit(ModelLoadPhase.FAILED, msg)

    def _on_load_worker_finished(self) -> None:
        worker = self._load_worker
        if worker is not None:
            worker.wait(2000)
            self._load_worker = None
        if not self._reload_after_current:
            self._silent_reload = False
            return
        self._reload_after_current = False
        if self._is_ready and self._effective_loaded_target() == self._target():
            self._silent_reload = False
            return
        if is_model_downloaded(self._model_id):
            self._load_model()
        else:
            self._silent_reload = False

    def prefetch_final(self, audio: np.ndarray, *, on_text, on_turns, on_error, turn_analyzer=None):
        """Decode the next queued segment without publishing it as current output.

        Uses the same single worker slot and cancellation sequence as normal
        recognition; no second native decoder runs concurrently.
        """
        self.transcribe_final(audio, retry_empty=True, turn_analyzer=turn_analyzer,
                              _callbacks=(on_text, on_turns, on_error))

    def transcribe_final(self, full_audio: np.ndarray, *, retry_empty: bool = False,
                         turn_analyzer=None, _callbacks=None):
        if not self._is_ready or self._recognizer is None:
            message = "语音模型未就绪，请等待模型加载完成"
            if _callbacks is None:
                self.error.emit(message)
            else:
                _callbacks[2](message)
            return

        # Supersede any in-flight worker without force-terminating it: mark it
        # cancelled and bump the active sequence so its (late) result is ignored.
        # This avoids QThread.terminate() corrupting the shared sherpa-onnx /
        # ONNX Runtime state (SD-05).
        if self._current_worker is not None and self._current_worker.isRunning():
            log.warning("上一次转写仍在进行中，标记取消并忽略其过时结果...")
            self._current_worker.cancel()

        self._request_seq += 1
        seq = self._request_seq
        self._active_seq = seq

        loaded_model_id = (
            self._loaded_target[0]
            if self._loaded_target is not None
            else self._model_id
        )
        info = get_model_info(loaded_model_id)
        loader = info.get("loader", "") if info else ""
        window = slice_window_for_loader(loader)
        if window is None:
            worker = TranscribeWorker(self._recognizer, full_audio, retry_empty=retry_empty, turn_analyzer=turn_analyzer)
        else:
            slice_sec, overlap_sec = window
            worker = TranscribeWorker(
                self._recognizer,
                full_audio,
                max_slice_sec=slice_sec,
                overlap_sec=overlap_sec,
                retry_empty=retry_empty,
                turn_analyzer=turn_analyzer,
            )
        worker.native_lock = self._decode_lock
        worker.quiet_speech = self.quiet_speech
        if _callbacks is None:
            worker.result_ready.connect(lambda text, s=seq: self._on_final_result(text, s))
            worker.partial_ready.connect(lambda text, s=seq: self._on_partial_result(text, s))
            worker.meeting_ready.connect(lambda turns, s=seq: self._on_meeting_result(turns, s))
            worker.error.connect(lambda e, s=seq: self._on_worker_error(e, s))
        else:
            on_text, on_turns, on_error = _callbacks
            worker.result_ready.connect(lambda text, s=seq: on_text(text) if s == self._active_seq else None)
            worker.meeting_ready.connect(lambda turns, s=seq: on_turns(turns) if s == self._active_seq else None)
            worker.error.connect(lambda e, s=seq: on_error(e) if s == self._active_seq else None)
        worker.finished.connect(lambda w=worker: self._reap_worker(w))
        self._current_worker = worker
        self._workers.append(worker)
        worker.start()

    def decode_meeting_blocking(
        self,
        audio: np.ndarray,
        *,
        turn_analyzer,
        cancelled,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list, str]:
        """Decode one meeting slice on the caller thread.

        Uses the resident decoder lock so a file import cannot start a second
        native recognizer beside dictation, and registers in ``running_workers``.
        """
        if cancelled():
            return [], ""
        if not self._is_ready or self._recognizer is None:
            return [], "语音模型未就绪，请等待模型加载完成"
        current = self._current_worker
        with self._blocking_lock:
            busy_blocking = any(w.isRunning() for w in self._blocking_workers)
        if (current is not None and current.isRunning()) or busy_blocking:
            return [], "正在识别其它音频"
        loaded = self._loaded_target[0] if self._loaded_target is not None else self._model_id
        info = get_model_info(loaded) if loaded else None
        window = slice_window_for_loader(info.get("loader", "") if info else "")
        slice_args = {} if window is None else {"max_slice_sec": window[0], "overlap_sec": window[1]}
        worker = TranscribeWorker(
            self._recognizer,
            audio,
            retry_empty=True,
            turn_analyzer=turn_analyzer,
            on_audio_progress=on_progress,
            **slice_args,
        )
        worker.native_lock = self._decode_lock
        worker.quiet_speech = self.quiet_speech
        worker._external_cancelled = cancelled
        turns: list = []
        errors: list[str] = []
        worker.meeting_ready.connect(turns.extend)
        worker.error.connect(errors.append)
        worker._blocking_done.clear()
        worker._blocking_active = True
        with self._blocking_lock:
            self._blocking_workers.append(worker)
        try:
            worker.run()
        finally:
            worker._blocking_active = False
            worker._blocking_done.set()
            with self._blocking_lock:
                try:
                    self._blocking_workers.remove(worker)
                except ValueError:
                    pass
        return turns, "" if (cancelled() or worker._cancelled) else "; ".join(errors)

    def cancel_current(self) -> bool:
        """Discard the in-flight transcription (the user pressed Esc).

        The worker is asked to stop cooperatively and its sequence is retired,
        so a result or error that is already on its way is ignored. Returns
        True when a worker was actually running.
        """
        worker = self._current_worker
        running = worker is not None and worker.isRunning()
        if running:
            worker.cancel()
        # Import and recovery use blocking workers. Cancelling dictation must
        # not abort those jobs.
        self._active_seq = -1
        return running

    def _reap_worker(self, worker: "TranscribeWorker") -> None:
        try:
            self._workers.remove(worker)
        except ValueError:
            pass
        if worker is self._current_worker and not worker.isRunning():
            self._current_worker = None

    def _on_partial_result(self, text: str, seq: int):
        if seq != self._active_seq:
            return
        self.partial_result.emit(text)

    def _on_final_result(self, text: str, seq: int):
        if seq != self._active_seq:
            log.debug("忽略过时识别结果 (seq=%d, active=%d)", seq, self._active_seq)
            return
        self.final_result.emit(text)

    def _on_meeting_result(self, turns, seq: int):
        if seq == self._active_seq:
            self.meeting_result.emit(turns)

    def _on_worker_error(self, error_msg: str, seq: int):
        if seq != self._active_seq:
            log.debug("忽略过时识别错误 (seq=%d, active=%d)", seq, self._active_seq)
            return
        self.error.emit(error_msg)

    @property
    def running_workers(self):
        with self._blocking_lock:
            blocking = list(self._blocking_workers)
        return tuple(worker for worker in [self._load_worker, *self._workers, *blocking]
                     if worker is not None and worker.isRunning())

    @property
    def running_transcribe_workers(self):
        with self._blocking_lock:
            blocking = list(self._blocking_workers)
        return tuple(worker for worker in [*self._workers, *blocking]
                     if worker is not None and worker.isRunning())

    def shutdown(self, *, wait_ms: int = 1000):
        """Stop all running workers for clean app exit."""
        self._reload_after_current = False
        self._silent_reload = False
        self._last_ready_silent = False
        if self._load_worker:
            try:
                self._load_worker.disconnect()
            except TypeError:
                pass
            if wait_ms and self._load_worker.isRunning():
                self._load_worker.wait(wait_ms)

        # Ignore any pending results and let running workers finish cooperatively.
        self._active_seq = -1
        with self._blocking_lock:
            blocking = list(self._blocking_workers)
        for worker in [*list(self._workers), *blocking]:
            if worker.isRunning():
                worker.cancel()
                if wait_ms:
                    worker.wait(wait_ms)

    @property
    def is_ready(self) -> bool:
        return self._is_ready

    @property
    def is_loading(self) -> bool:
        return self._load_worker_running() and not self._silent_reload

    @property
    def is_silent_loading(self) -> bool:
        return self._load_worker_running() and self._silent_reload

    @property
    def last_ready_silent(self) -> bool:
        return self._last_ready_silent

    @property
    def loaded_target(self) -> LoadTarget | None:
        return self._effective_loaded_target()

    @property
    def current_model_id(self) -> str:
        return self._model_id

    @property
    def current_hotwords(self) -> str:
        return self._hotwords
